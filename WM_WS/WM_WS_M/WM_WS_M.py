"""Monitor de estación: Registry HTTPS, sesión TLS y enlace privado al Engine."""
import argparse
import base64
import json
import os
import socket
import sys
import threading
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPSHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from wm_common import LineReader, field, send_line
from wm_security import (CipherWriter, NoRedirect, SecurityError, engine_proof, https_url,
                         matches, new_token, open_envelope, private_json, read_private,
                         secret_file, station_id, tls_client, ws_key_file)
from wm_state import state_dir

MENU = "a=alta, b=baja, n=renovar token, t=autenticar, e=estado, s=salir"

# Códigos del protocolo -> texto para la persona que maneja la WS. El código se
# conserva en el contrato (Central/tests); aquí solo cambia lo que se muestra.
DENIALS = {
    "NO_REGISTRADA": "WM_Central deniega la autenticación: la WS no está dada de alta en "
                     "WM_Registry (opción a).",
    "TOKEN_INVALIDO": "WM_Central rechaza el token: renuévalo en WM_Registry (opción n).",
    "TOKEN_CADUCADO": "WM_Central rechaza el token porque ha caducado.",
    "REAUTENTICACION_REQUERIDA": "Clave revocada por WM_Central: pulsa t para autenticarte de nuevo.",
    "SESION_DUPLICADA": "WM_Central ya tiene una sesión abierta para esta WS.",
    "REGISTRO_O_CLAVE_INVALIDADO": "WM_Central ha revocado la clave o la WS se ha dado de baja.",
    "TOKEN_CAMBIADO_O_CADUCADO": "El token ha caducado o se ha renovado: reconectando con WM_Central.",
    "MENSAJES_NO_COMPRENSIBLES": "Mensajes con WM_Central no comprensibles (clave o cifrado incorrectos).",
}


class RegistryError(ValueError):
    """Fallo de WM_Registry. code es el estado HTTP o None si no responde."""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


class Monitor:
    def __init__(self, args):
        self.args = args
        self.lock = threading.RLock()
        self.stopped = threading.Event()
        self.wake = threading.Event()
        self.explicit = threading.Event()
        self.engine = self.central = None
        self.key = None
        self.version = 0
        self.permit = ""
        self.weather_hold = self.blocked = self.disabled = False
        self.engine_state = "KO"
        self.last_ok = 0.0
        # Momento en que empezó el último ping local completado: sirve para
        # saber si ese ping ya se firmó con la clave vigente (ver central_session).
        self.engine_checked_from = 0.0
        self.token_file = state_dir() / f"monitor_{args.ws_id}.json"
        self.key_file = ws_key_file(args.ws_id, args.keys_dir)
        self.context = tls_client(args.ca_file)
        self.opener = build_opener(HTTPSHandler(context=self.context), NoRedirect())
        self.online = False
        self.accepting_orders = False
        self.last_failure = None
        self.next_renewal = 0.0

    def token_state(self, margin=0):
        """vigente/caducado/ausente según el token guardado tras el alta."""
        try:
            expires = read_private(self.token_file)["token_expires_at"]
            return "vigente" if expires > time.time() + margin else "caducado"
        except (OSError, ValueError, KeyError, TypeError):
            return "ausente"

    def status(self):
        token = self.token_state()
        with self.lock:
            print(f"[ESTADO] {self.args.ws_id}: token {token}, Central "
                  f"{'conectada' if self.online else 'desconectada'}, "
                  f"clave v{self.version}, Engine {self.engine_state}", flush=True)

    def registry(self, action):
        identity = self.args.ws_id
        endpoint = self.args.registry_url + "/stations"
        method, payload = "POST", {"id": identity, "location": self.args.location}
        if action == "renew":
            endpoint, payload = f"{endpoint}/{identity}/token", None
        elif action == "remove":
            endpoint, method, payload = f"{endpoint}/{identity}", "DELETE", None
        secret = secret_file(self.args.enrollment_file)
        if not secret:
            raise ValueError("Configura el archivo privado de instalación de esta WS")
        req = Request(endpoint, method=method, data=json.dumps(payload).encode() if payload else None,
                      headers={"Authorization": f"Bearer {secret}", "Content-Type": "application/json"})
        try:
            with self.opener.open(req, timeout=4) as response:
                if action == "remove":
                    self.token_file.unlink(missing_ok=True)
                    self.disable()
                else:
                    body = json.load(response)
                    if body.get("id") != identity or not isinstance(body.get("token"), str):
                        raise SecurityError("Registry devolvió otra identidad")
                    private_json(self.token_file, body)
        except HTTPError as error:
            codes = {401: "credencial de instalación rechazada", 404: "estación sin alta",
                     409: "alta duplicada: usa la renovación"}
            raise RegistryError(f"Registry: {codes.get(error.code, f'HTTP {error.code}')}",
                                error.code) from error
        except (URLError, OSError) as error:
            raise RegistryError("WM_Registry no responde o su certificado no es válido") from error
        self.reconnect()
        print(f"[REGISTRY] {action}: completada", flush=True)

    def startup_registration(self):
        """Alta al arrancar (--register) sin dejar la WS bloqueada por un token viejo.

        Al reiniciar un contenedor la WS ya está dada de alta: Registry responde
        409. Si el token guardado sigue vigente se reutiliza; si caducó (TTL) o
        se perdió, se renueva con el secreto de instalación por HTTPS.
        """
        try:
            self.registry("register")
        except RegistryError as error:
            if error.code != 409:
                print(f"[REGISTRY] {error}", flush=True)
                return
            if self.token_state(margin=300) == "vigente":
                print("[REGISTRY] La WS ya estaba dada de alta; se reutiliza su token vigente.", flush=True)
                return
            print("[REGISTRY] La WS ya estaba dada de alta y su token no es válido: se renueva.", flush=True)
            try:
                self.registry("renew")
            except ValueError as renew_error:
                print(f"[REGISTRY] {renew_error}", flush=True)
        except (OSError, ValueError) as error:
            print(f"[REGISTRY] {error}", flush=True)

    def renew_expired_token(self):
        """Renovación automática cuando Central informa TOKEN_CADUCADO.

        El token es caducable a propósito (guía de corrección). El Monitor posee
        el secreto de instalación, así que puede pedir otro a WM_Registry por
        HTTPS. Si Registry no responde, se avisa y se reintenta cada 30 s.
        """
        if time.monotonic() < self.next_renewal:
            return
        self.next_renewal = time.monotonic() + 30
        print("[REGISTRY] Token caducado: solicitando uno nuevo a WM_Registry...", flush=True)
        try:
            self.registry("renew")
        except ValueError as error:
            print(f"[REGISTRY] {error}", flush=True)

    def reconnect(self):
        with self.lock:
            if self.central:
                try:
                    self.central.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        self.wake.set()

    def disable(self):
        # Un fichero vacío o ausente deshabilita órdenes en el Engine.
        with self.lock:
            self.disabled = True
            self.permit = ""
            self.key = None
            self.key_file.unlink(missing_ok=True)

    def engine_session(self, sock):
        reader = LineReader(sock)
        try:
            if reader.read() != "IDENTIFY":
                return
            with self.lock:
                if self.engine is not None or self.key is None:
                    send_line(sock, "STATUS#ERROR#ENGINE_NO_DISPONIBLE")
                    return
                self.engine = sock
            send_line(sock, f"IDENTITY#{self.args.ws_id}")
            seq = 0
            while not self.stopped.is_set():
                started = time.monotonic()
                seq += 1
                with self.lock:
                    key = self.key
                    nonce = new_token()
                    mode = "DISABLED" if self.disabled else "ONLINE" if self.accepting_orders else "WAIT"
                    fields = [self.args.ws_id, seq, nonce, self.version, mode, self.permit,
                              self.weather_hold, self.blocked]
                proof = engine_proof(key, "ping", fields) if key else ""
                send_line(sock, json.dumps({"type": "PING", "fields": fields, "proof": proof}))
                packet = json.loads(reader.read(timeout=2))
                state, challenge = packet.get("state"), packet.get("nonce")
                if challenge != nonce:
                    raise SecurityError("Respuesta de Engine fuera de secuencia")
                if key and state != "KEY_ERROR" and not matches(
                    packet.get("proof"), engine_proof(key, "pong", fields + [state])
                ):
                    state = "KEY_ERROR"
                if state not in ("OK", "KO", "KEY_ERROR"):
                    state = "KO"
                with self.lock:
                    self.last_ok = time.monotonic()
                    self.engine_checked_from = started
                    if self.engine_state != state:
                        # Sin clave (revocada, caducada o baja) el Engine no puede
                        # verificar el ping y responde KEY_ERROR: es lo esperado,
                        # no una clave distinta, y así se explica en la consola.
                        print("[ENGINE] Engine deshabilitado: el Monitor no tiene una clave vigente"
                              if key is None and state == "KEY_ERROR" else f"[ENGINE] Salud {state}",
                              flush=True)
                    self.engine_state = state
                self.stopped.wait(max(0, 1 - (time.monotonic() - started)))
        except (OSError, ValueError, AttributeError):
            print("[ENGINE] Conexión local cerrada o latido inválido", flush=True)
        finally:
            with self.lock:
                if self.engine is sock:
                    self.engine = None
                    self.engine_state = "KO"
                    self.last_ok = 0
            sock.close()

    def engine_server(self):
        with socket.socket() as server:
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            server.bind((self.args.monitor_bind, self.args.monitor_port))
            server.listen()
            while not self.stopped.is_set():
                sock, _ = server.accept()
                threading.Thread(target=self.engine_session, args=(sock,), daemon=True).start()

    def central_session(self, sock, token, explicit):
        station = self.args.ws_id
        reader, writer = LineReader(sock), CipherWriter()
        send_line(sock, json.dumps(dict(type="AUTH", ws=station, token=token, reauth=explicit)))
        auth = json.loads(reader.read())
        if auth["type"] != "AUTH_OK":
            error = auth.get("error")
            if explicit and error != "SESION_DUPLICADA":
                self.explicit.clear()
            if error in ("NO_REGISTRADA", "TOKEN_INVALIDO", "TOKEN_CADUCADO", "REAUTENTICACION_REQUERIDA"):
                self.disable()
            raise SecurityError(error if isinstance(error, str) else "AUTENTICACION_RECHAZADA")
        key, version, context = base64.b64decode(auth["key"], validate=True), auth["version"], auth["channel"]
        if len(key) != 32 or type(version) is not int or version < 1:
            raise SecurityError("Credencial de cifrado inválida")
        with self.lock:
            if self.key != key or self.version != version or not self.key_file.exists():
                private_json(self.key_file, {"version": version, "key": auth["key"]})
            self.key, self.version = key, version
            self.disabled = False
        if explicit:
            self.explicit.clear()
        self.last_failure = None
        # El último estado del Engine puede venir de pings sin clave (Monitor
        # deshabilitado tras revocar o caducar el token), a los que el Engine
        # responde KEY_ERROR. Enviarlo ahora haría que Central anotara un falso
        # «CLAVE_ENGINE_INCORRECTA». Se espera, como mucho 1,5 s, a un ping
        # local iniciado después de instalar la clave (Central admite 5 s hasta
        # el primer latido). Si el Engine no está conectado, se informará KO.
        installed = time.monotonic()
        while time.monotonic() < installed + 1.5 and not self.stopped.is_set():
            with self.lock:
                if self.engine_checked_from > installed:
                    break
            time.sleep(0.1)
        seq = 0
        print(f"[CENTRAL] Monitor autenticado, clave v{version}", flush=True)
        while not self.stopped.is_set():
            started = time.monotonic()
            seq += 1
            with self.lock:
                state = self.engine_state if started - self.last_ok < 3 else "KO"
            packet = writer.seal(station, version, key, f"health:{context}",
                                 dict(type="HEALTH", seq=seq, state=state))
            send_line(sock, json.dumps(packet))
            try:
                reply = open_envelope(json.loads(reader.read(timeout=4)), station, version,
                                      key, f"health-reply:{context}")
            except SecurityError:
                # AES-GCM no autentica la respuesta: otra clave o mensaje alterado.
                raise SecurityError("MENSAJES_NO_COMPRENSIBLES") from None
            if reply.get("seq") != seq:
                raise SecurityError("Confirmación de salud fuera de secuencia")
            if reply.get("type") == "DISABLED":
                self.disable()
                raise SecurityError(reply.get("error", "SESION_INVALIDADA"))
            if reply.get("type") != "HEALTH_OK":
                raise SecurityError("Respuesta de salud inválida")
            with self.lock:
                self.online = True
                self.accepting_orders = reply.get("accepting_orders", True)
                self.permit = reply["permit"]
                self.weather_hold = reply["weather_hold"]
                self.blocked = reply["blocked"]
            self.stopped.wait(max(0, 1 - (time.monotonic() - started)))

    def central_loop(self):
        while not self.stopped.is_set():
            try:
                try:
                    token = read_private(self.token_file)["token"]
                except (OSError, KeyError, ValueError):
                    raise SecurityError("Sin token local. Da de alta la estación desde el menú.") from None
                with socket.create_connection((self.args.central_host, self.args.central_port), timeout=4) as raw:
                    with self.context.wrap_socket(raw, server_hostname=self.args.central_tls_name
                                                  or self.args.central_host) as sock:
                        with self.lock:
                            self.central = sock
                        self.central_session(sock, token, self.explicit.is_set())
            except (OSError, ValueError, TypeError, KeyError) as error:
                code = str(error) if isinstance(error, SecurityError) else None
                message = DENIALS.get(code, code) if code else (
                    "Imposible conectar con WM_Central o verificar su certificado")
                if self.last_failure != message:
                    print(f"[CENTRAL] {message}", flush=True)
                    self.last_failure = message
                if code == "TOKEN_CADUCADO":
                    self.renew_expired_token()
            finally:
                # Si se pierde Central, se conserva el enlace local y el riego
                # en curso. El Engine deja de recibir permisos de arranque.
                with self.lock:
                    self.online = False
                    self.accepting_orders = False
                    self.permit = ""
                    self.central = None
            self.wake.wait(2)
            self.wake.clear()

    def menu(self):
        print(MENU, flush=True)
        while not self.stopped.is_set():
            try:
                option = input().strip().lower()
                if option in ("a", "b", "n"):
                    self.registry({"a": "register", "b": "remove", "n": "renew"}[option])
                elif option == "t":
                    print("[CENTRAL] Solicitando autenticación explícita y nuevas claves...", flush=True)
                    self.last_failure = None
                    self.explicit.set()
                    self.reconnect()
                elif option == "e":
                    self.status()
                elif option == "s":
                    self.stopped.set()
                    self.reconnect()
                elif option:
                    print(MENU, flush=True)
            except EOFError:
                return
            except (OSError, ValueError) as error:
                print(f"[MENÚ] {error}", flush=True)

    def run(self):
        threading.Thread(target=self.engine_server, daemon=True).start()
        if self.args.register:
            self.startup_registration()
        if not self.args.no_menu:
            threading.Thread(target=self.menu, daemon=True).start()
        self.central_loop()


def main():
    parser = argparse.ArgumentParser(description="Monitor de estación Release 2")
    parser.add_argument("--central-host", required=True)
    parser.add_argument("--central-port", type=int, default=6000)
    parser.add_argument("--central-tls-name", default=os.getenv("WM_CENTRAL_TLS_NAME"))
    parser.add_argument("--monitor-port", type=int, required=True)
    parser.add_argument("--monitor-bind", default=os.getenv("WM_MONITOR_BIND", "127.0.0.1"))
    parser.add_argument("--ws-id", required=True)
    parser.add_argument("--location", required=True)
    parser.add_argument("--registry-url", default=os.getenv("WM_REGISTRY_URL"))
    parser.add_argument("--enrollment-file", default=os.getenv("WM_ENROLLMENT_FILE"))
    parser.add_argument("--ca-file", default=os.getenv("WM_CA_FILE"))
    parser.add_argument("--keys-dir", default=os.getenv("WM_WS_KEYS_DIR"))
    parser.add_argument("--register", action="store_true", help="Solicita el alta al arrancar")
    parser.add_argument("--no-menu", action="store_true")
    args = parser.parse_args()
    try:
        if not station_id(args.ws_id) or not field(args.location):
            raise ValueError("ID o ubicación inválidos")
        args.registry_url = https_url(args.registry_url or "")
        Monitor(args).run()
    except ValueError as error:
        parser.error(str(error))
    except KeyboardInterrupt:
        print("Monitor detenido", flush=True)


if __name__ == "__main__":
    main()
