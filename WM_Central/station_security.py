"""Autenticación y salud de las estaciones dentro del proceso Central."""
import base64
import json
import secrets
import socket
import ssl
import threading
import time
from datetime import datetime, timezone

from WM_Central.database import connection
from wm_common import LineReader, send_line
from wm_messages import auth_denied, station_unreachable
from wm_security import (CipherWriter, SecurityError, new_token, open_envelope,
                         station_id, valid_token)


class StationSecurity:
    def registration(self, identity):
        with connection() as conn:
            row = conn.execute("SELECT * FROM station_registrations WHERE ws_id=?",
                               (identity,)).fetchone()
        return dict(row) if row else {}

    def station_metadata(self):
        """Lee cambios de Registry aunque su proceso no esté disponible."""
        with connection() as conn:
            rows = conn.execute("SELECT * FROM watering_stations").fetchall()
        for row in rows:
            station = self.stations.get(row["id"])
            if station is None:
                self.stations[row["id"]] = dict(row) | dict(live=False, health=None, seen=0)
            else:
                station["location"] = row["location"]

    @staticmethod
    def valid_registration(reg):
        return bool(reg.get("registered") and (reg.get("token_expires_at") or 0) > time.time())

    def revoke(self, station, actor, origin):
        with connection() as conn:
            changed = conn.execute("""
                UPDATE station_registrations SET revoked=1,session_key=NULL
                WHERE ws_id=? AND registered=1
            """, (station,)).rowcount
        if not changed:
            return {"error": "NO_REGISTRADA"}, 409
        self.finish(station, "CLAVE_REVOCADA_ULTIMA_MEDIDA")
        self.save(self.stations[station])
        self.log(f"{station}: clave revocada. Se requiere autenticación desde el Monitor.",
                 actor=actor, origin=origin, action="REVOCACION")
        return {"status": "OK"}, 200

    def authenticate(self, body, sock, origin):
        identity = body.get("ws")
        actor = identity if station_id(identity) else "desconocido"
        token = body.get("token")
        explicit = body.get("reauth") is True
        with self.lock, connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            reg = self.registration(identity) if station_id(identity) else {}
            error = None
            if body.get("type") != "AUTH" or not reg.get("registered"):
                error = "NO_REGISTRADA"
            elif not valid_token(token, reg.get("token_hash")):
                error = "TOKEN_INVALIDO"
            elif not self.valid_registration(reg):
                error = "TOKEN_CADUCADO"
            elif reg["revoked"] and not explicit:
                error = "REAUTENTICACION_REQUERIDA"
            elif identity in self.monitors:
                error = "SESION_DUPLICADA"
            if error:
                # El Monitor recibe el código; la auditoría y la terminal, el texto.
                self.log(auth_denied(actor, error), "WARNING", actor=actor, origin=origin,
                         action="AUTH", result="DENEGADA")
                return {"type": "DENIED", "error": error}, None

            key, version = reg["session_key"], reg["key_version"]
            if key is None:
                key, version = secrets.token_bytes(32), version + 1
                conn.execute("""
                    UPDATE station_registrations SET session_key=?,key_version=?,revoked=0 WHERE ws_id=?
                """, (key, version, identity))
                self.log(f"Clave de estación emitida. Versión {version}.", actor=actor, origin=origin,
                         action="CLAVE")
            self.station_metadata()
            ws = self.stations[identity]
            ws.update(live=True, health=None, seen=time.monotonic(), origin=origin,
                      session_token_hash=reg["token_hash"], session_version=version)
            self.save(ws)
            self.log(f"Monitor de {actor} autenticado. Clave de cifrado v{version} entregada.",
                     actor=actor, origin=origin, action="AUTH")
            # La respuesta viaja dentro de TLS. Los latidos posteriores
            # autentican además su vinculación a esta sesión concreta.
            response = dict(type="AUTH_OK", version=version,
                            key=base64.b64encode(key).decode(), channel=new_token())
            session = (identity, key, version, reg["token_hash"])
        return response, session

    def client(self, raw_socket, context):
        identity = None
        sock = raw_socket
        origin = raw_socket.getpeername()[0]
        try:
            raw_socket.settimeout(5)
            sock = context.wrap_socket(raw_socket, server_side=True)
            reader = LineReader(sock)
            body = json.loads(reader.read())
            if not isinstance(body, dict):
                raise SecurityError("Autenticación inválida")
            # Reservar el socket solo después de confirmar la transacción.
            with self.lock:
                response, session = self.authenticate(body, sock, origin)
                if session:
                    identity, key, version, token_hash = session
                    self.monitors[identity] = sock
            send_line(sock, json.dumps(response))
            if not session:
                return

            channel = response["channel"]
            writer, last_seq = CipherWriter(), 0
            while True:
                envelope = json.loads(reader.read(timeout=5))
                health = open_envelope(envelope, identity, version, key, f"health:{channel}")
                seq, state = health.get("seq"), health.get("state")
                if (health.get("type") != "HEALTH" or type(seq) is not int or seq != last_seq + 1
                        or state not in ("OK", "KO", "KEY_ERROR")):
                    raise SecurityError("Latido inválido")
                last_seq = seq
                payload = self.health_response(identity, version, token_hash, state, seq)
                answer = writer.seal(identity, version, key, f"health-reply:{channel}", payload)
                send_line(sock, json.dumps(answer))
                if payload["type"] == "DISABLED":
                    break
        except ssl.SSLError:
            self.log("Conexión TLS rechazada o interrumpida", "WARNING", actor=identity or "desconocido",
                     origin=origin, action="TLS", result="ERROR")
        except (ValueError, KeyError, TypeError):
            # Un latido que no se descifra con la clave de la sesión es el caso
            # «Imposible conectar con WS X. Mensajes no comprensibles» de la guía.
            text = (station_unreachable(identity, "MENSAJE_WS_NO_AUTENTICADO") if identity
                    else "Mensaje de autenticación de un Monitor no válido.")
            self.log(text, "WARNING", actor=identity or "desconocido",
                     origin=origin, action="AUTH_CANAL", result="ERROR")
        except OSError:
            pass
        finally:
            with self.lock, connection():
                if identity and self.monitors.get(identity) is sock:
                    self.monitors.pop(identity)
                    ws = self.stations[identity]
                    ws["live"] = False
                    self.stop_order(identity, "DESCONECTADA")
                    self.finish(identity, "DESCONECTADA_ULTIMA_MEDIDA")
                    self.save(ws)
            sock.close()

    def health_response(self, identity, version, token_hash, state, seq):
        with self.lock, connection():
            ws = self.stations[identity]
            reg = self.registration(identity)
            if not reg.get("registered") or reg.get("revoked") or reg.get("key_version") != version:
                return dict(type="DISABLED", seq=seq, error="REGISTRO_O_CLAVE_INVALIDADO")
            if not self.valid_registration(reg) or reg.get("token_hash") != token_hash:
                return dict(type="DISABLED", seq=seq, error="TOKEN_CAMBIADO_O_CADUCADO")

            previous = ws["health"]
            ws["monitor_health"] = state
            if state == "KO":
                ws.pop("leak_pending_until", None)
            elif state == "OK" and time.monotonic() < ws.get("leak_pending_until", 0):
                state = "KO"
            ws.update(health=state, seen=time.monotonic(),
                      last_health_check=datetime.now(timezone.utc).isoformat())
            if state == "KEY_ERROR" and previous != state:
                self.log(station_unreachable(identity, "CLAVE_ENGINE_INCORRECTA"), "WARNING",
                         actor=identity, origin=ws["origin"], action="CIFRADO_ENGINE", result="ERROR")
            if previous == "KEY_ERROR" and state == "OK":
                ws.pop("security_error", None)
                self.log(f"Comunicación con {identity} restablecida. Engine recuperado: clave verificada.",
                         actor=identity, origin=ws["origin"], action="CIFRADO_ENGINE", result="RECUPERADO")
            if state == "KO" and previous != state:
                self.stop_order(identity, "ENGINE_AVERIADO")
                self.finish(identity, "ENGINE_AVERIADO_ULTIMA_MEDIDA")
            self.save(ws)
            run = self.active.get(identity)
            allowed = (state == "OK" and not ws["blocked"] and not self.weather_for(identity)["alert"]
                       and self.ready.is_set())
            permit = (run["id"] if allowed and run and not run["started"]
                      and run.get("key_version") == version else "")
            if permit and time.monotonic() - run.get("last_dispatch", 0) >= 3:
                run["last_dispatch"] = time.monotonic()
                self.emit("ws_orders", dict(run, type="START"))
            return dict(type="HEALTH_OK", seq=seq, permit=permit,
                        weather_hold=self.weather_for(identity)["alert"], blocked=bool(ws["blocked"]),
                        accepting_orders=allowed)

    def sockets(self, port, context, bind="0.0.0.0"):
        with socket.socket() as server:
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            server.bind((bind, port))
            server.listen()
            self.log(f"Socket TLS escuchando en {server.getsockname()[1]}")
            while True:
                sock, _ = server.accept()
                threading.Thread(target=self.client, args=(sock, context), daemon=True).start()
