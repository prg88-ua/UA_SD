"""Engine: mide y comunica el riego real, incluido el interrumpido."""
import argparse
import json
import queue
import secrets
import signal
import socket
import threading
import time
import uuid
import sys
from pathlib import Path

# Permite ejecutar este archivo directamente desde cualquier carpeta.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from wm_common import (
    LineReader, messages, open_bus, publish, send_line, socket_error_message,
)

from wm_state import EngineJournal
from wm_security import (CipherWriter, SecurityError, engine_proof, load_ws_key,
                         matches, open_envelope, ws_key_file)

FLOW = 15.0  # Litros/minuto de la simulacion.


class Valve:
    def __init__(self, station, outbox, fault, link):
        self.station = station
        self.outbox = outbox
        self.fault = fault
        self.link = link
        self.lock = threading.RLock()
        self.current = None
        self.stop = threading.Event()
        self.reason = "PARADA_MANUAL"
        self.journal = EngineJournal(station)
        self.worker = None
        self.authorization = ("", 0.0, False)
        self.weather_hold = False
        self.blocked = False
        self.key_path = None
        # Clave alternativa SOLO en memoria para la demostración de la guía:
        # «un cambio de clave en solo uno de los extremos provoca una incidencia».
        # El fichero compartido con el Monitor no se toca (está montado en
        # solo lectura), así que al restaurarla todo vuelve a cuadrar.
        self.simulated_key = None

    def key(self):
        """Clave efectiva del Engine: la del fichero o la alterada a propósito.

        Todos los usos (descifrar órdenes, cifrar eventos y responder al
        Monitor) pasan por aquí, de modo que una clave distinta en este extremo
        afecta de forma coherente a Kafka y al enlace local.
        """
        version, key = load_ws_key(self.key_path)
        with self.lock:
            if self.simulated_key is not None:
                return version, self.simulated_key
        return version, key

    def set_authorization(self, permit="", online=False, hold=None, blocked=None):
        with self.lock:
            self.authorization = (permit, time.monotonic(), online)
            if hold is not None:
                self.weather_hold = hold
            if blocked is not None:
                self.blocked = blocked

    def may_request(self, request_id=None):
        with self.lock:
            permit, seen, online = self.authorization
            return (online and self.link.is_set() and not self.fault.is_set()
                    and time.monotonic() - seen < 3 and not self.weather_hold and not self.blocked
                    and (request_id is None or permit == request_id))

    def event(self, kind, run, **data):
        event = dict(type=kind, id=run["id"], ws=self.station,
                     operator=run.get("operator"), start_time=run.get("start_time"), **data)
        if kind == "END":
            # La cola de RAM no es persistencia: guardar ANTES de encolar.
            self.journal.save(event, "FINAL_PENDING")
        self.outbox.put(event)

    def start(self, run):
        with self.lock:
            if self.current and self.current["id"] == run["id"]:
                return

            previous = self.journal.get(run["id"])
            if previous:
                status, saved = previous
                if status in ("FINAL_PENDING", "DELIVERED"):
                    self.outbox.put(saved)  # Reenviar el final, nunca repetir el riego.
                    return

            if (
                self.current
                or self.fault.is_set()
                or not self.link.is_set()
            ):
                self.event(
                    "END",
                    run,
                    volume=0, elapsed=0, flow=0,
                    reason="ENGINE_NO_DISPONIBLE",
                )
                return

            # No comparar expires con la hora local: AWS y el aula pueden tener
            # relojes distintos. El diario impide repetir un riego ya conocido.
            duration = run.get("duration")

            if (
                type(duration) is not int
                or not 1 <= duration <= 3600
            ):
                self.event(
                    "END", run, volume=0, elapsed=0, flow=0,
                    reason="DURACION_INVALIDA"
                )
                return

            self.current = run
            self.stop.clear()
            self.reason = "PARADA_MANUAL"

            self.worker = threading.Thread(
                target=self.water,
                args=(run,),
                daemon=True,
            )
            self.worker.start()

    def close(self, reason, request_id=None):
        with self.lock:
            if self.current and not self.stop.is_set() and (
                request_id is None
                or self.current["id"] == request_id
            ):
                # La primera causa cierra el riego; otra desconexión durante el
                # apagado no debe sobrescribirla antes de guardar el resultado.
                self.reason = reason
                self.stop.set()

    def water(self, run):
        elapsed = volume = 0.0
        reason = "COMPLETADO"
        started = None

        try:
            self.journal.save(dict(run, elapsed=0.0, volume=0.0), "IN_PROGRESS")
            self.event("STARTED", run)
            started = time.monotonic()

            print("[VALVULA] ABIERTA", flush=True)

            while True:
                remaining = (
                    run["duration"] - (time.monotonic() - started)
                )

                if remaining <= 0:
                    break

                # Event.wait permite interrumpir sin esperar un segundo entero.
                stopped = self.stop.wait(min(1.0, remaining))

                elapsed = min(
                    run["duration"], time.monotonic() - started
                )
                volume = FLOW * elapsed / 60
                self.journal.save(dict(run, elapsed=round(elapsed, 3), volume=round(volume, 4)), "IN_PROGRESS")

                if (
                    stopped
                    or self.fault.is_set()
                    or not self.link.is_set()
                ):
                    reason = (
                        "FUGA"
                        if self.fault.is_set()
                        else self.reason
                        if stopped
                        else "MONITOR_DESCONECTADO"
                    )
                    break

                self.event(
                    "TELEMETRY",
                    run,
                    flow=FLOW,
                    volume=round(volume, 4),
                    elapsed=round(elapsed, 3),
                )

                print(
                    f"[RIEGO] {elapsed:.1f}s, {volume:.2f} L",
                    flush=True,
                )

        except Exception as error:
            reason = "ERROR_ENGINE"
            print(f"[RIEGO] {error}", flush=True)

        finally:
            # La red nunca debe impedir el cierre de la valvula.
            if started is not None:
                elapsed = min(
                    run["duration"], time.monotonic() - started
                )
                volume = FLOW * elapsed / 60

            print(
                f"[VALVULA] CERRADA: {reason}, {volume:.2f} L",
                flush=True,
            )

            try:
                self.event(
                    "END",
                    run,
                    flow=0,
                    volume=round(volume, 4),
                    elapsed=round(elapsed, 3),
                    reason=reason,
                )
            except Exception as error:
                print(
                    f"[FIN] No pudo notificarse: {error}",
                    flush=True,
                )
            finally:
                with self.lock:
                    self.current = None


def sender(producer, outbox, stopped, valve):
    """La red va en otro hilo para no retrasar el cierre de la valvula."""
    pending = None
    retry_at = time.monotonic() + 4
    writer = CipherWriter()

    while (
        not stopped.is_set()
        or pending is not None
        or not outbox.empty()
    ):
        try:
            if not stopped.is_set() and time.monotonic() >= retry_at:
                # El ACK del broker no confirma el efecto en Central. El END
                # sigue en SQLite hasta que vuelva END_ACK por Kafka cifrado.
                for event in valve.journal.pending():
                    outbox.put(event)
                retry_at = time.monotonic() + 4
            if pending is None:
                pending = outbox.get(timeout=0.5)

            if pending["type"] == "END":
                saved = valve.journal.get(pending["id"])
                if saved and saved[0] == "DELIVERED":
                    pending = None
                    continue
            version, key = valve.key()
            publish(producer, "ws_events", writer.seal(valve.station, version, key, "ws_events", pending))
            pending = None

        except queue.Empty:
            continue

        except (OSError, ValueError, KeyError):
            if pending is not None and pending["type"] != "END":
                pending = None
            time.sleep(0.5)

        except Exception as error:
            print(
                f"[EVENTOS] Reintentando: {error}",
                flush=True,
            )
            valve.close("ERROR_KAFKA")
            time.sleep(1)


def monitor_loop(
    args, station, link, fault, stopped, valve, initial
):
    current = initial

    while not stopped.is_set():
        sock = None

        try:
            if current is None:
                sock = socket.create_connection(
                    (args.monitor_host, args.monitor_port),
                    timeout=5,
                )

                reader = LineReader(sock)
                send_line(sock, "IDENTIFY")

                if reader.read() != f"IDENTITY#{station}":
                    raise ValueError(
                        "Monitor no disponible o identidad distinta"
                    )

            else:
                sock, reader = current
                current = None

            with sock:
                last_ping = time.monotonic()
                last_seq = 0

                while not stopped.is_set():
                    try:
                        packet = json.loads(reader.read(timeout=1.5))

                    except socket.timeout:
                        if time.monotonic() - last_ping > 3:
                            link.clear()
                            valve.set_authorization()
                            valve.close("MONITOR_SIN_LATIDOS")

                        continue

                    fields = packet["fields"]
                    identity, seq, nonce, announced, mode, permit, hold, blocked = fields
                    if (packet.get("type") != "PING" or identity != station
                            or type(seq) is not int or seq != last_seq + 1):
                        raise SecurityError("Identidad del Monitor inválida")
                    last_seq = seq
                    try:
                        version, key = valve.key()
                        if version != announced or not matches(packet.get("proof"), engine_proof(key, "ping", fields)):
                            raise SecurityError("Clave efectiva incompatible")
                    except (OSError, ValueError, TypeError, KeyError):
                        if link.is_set() or valve.authorization[2]:
                            # Un ping DISABLED llega sin firma porque el Monitor se
                            # ha quedado sin clave (revocada, caducada o baja): no
                            # es una clave distinta y la consola lo dice así.
                            print("[SEGURIDAD] El Monitor no tiene una clave vigente (revocada, caducada "
                                  "o baja): riego deshabilitado hasta que se autentique"
                                  if mode == "DISABLED" else
                                  "[SEGURIDAD] Mensajes con WM_Central no comprensibles", flush=True)
                        link.clear()
                        valve.set_authorization()
                        valve.close("CLAVE_REVOCADA" if mode == "DISABLED" else "CLAVE_ENGINE_INCORRECTA")
                        send_line(sock, json.dumps(dict(state="KEY_ERROR", nonce=nonce)))
                        continue

                    last_ping = time.monotonic()
                    if not link.is_set():
                        print("[MONITOR] Enlace y clave verificados", flush=True)
                    link.set()
                    valve.set_authorization(permit, mode == "ONLINE", hold, blocked)
                    if blocked:
                        valve.close("BLOQUEADA")
                    code = "KO" if fault.is_set() else "OK"
                    send_line(sock, json.dumps(dict(state=code, nonce=nonce,
                                                    proof=engine_proof(key, "pong", fields + [code]))))

        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            message = socket_error_message(error, retry=True) or f"Reconectando: {error}"
            print(
                f"[MONITOR] {message}",
                flush=True,
            )

        finally:
            if sock is not None:
                sock.close()

            link.clear()
            valve.set_authorization()
            valve.close("MONITOR_DESCONECTADO")

        stopped.wait(2)


MENU = ("k=averia, r=reparar, m=pedir riego, p=parar riego, "
        "c=cambiar clave local (simula clave distinta), v=volver a la clave correcta, s=salir")


def keyboard(station, outbox, valve, fault, stopped):
    print(MENU, flush=True)

    while not stopped.is_set():
        try:
            option = input().strip().lower()

            if option == "c":
                # Simula que la clave simétrica cambia SOLO en este extremo.
                # Consecuencias esperadas (guía de corrección):
                #  - Engine: no descifra las órdenes de Central («no comprensibles»).
                #  - Monitor: la prueba HMAC no cuadra -> informa KEY_ERROR.
                #  - Central/Front: la WS pasa a fuera de servicio con el error.
                with valve.lock:
                    valve.simulated_key = secrets.token_bytes(32)
                print("[SEGURIDAD] Clave local del Engine cambiada. Central y Monitor "
                      "dejarán de entender sus mensajes (pulsa v para restaurarla).", flush=True)

            elif option == "v":
                with valve.lock:
                    changed = valve.simulated_key is not None
                    valve.simulated_key = None
                print("[SEGURIDAD] Clave correcta restaurada; esperando la verificación del Monitor."
                      if changed else "[SEGURIDAD] La clave local ya era la correcta.", flush=True)

            elif option == "k":
                fault.set()
                valve.close("FUGA")
                print("Averia activada", flush=True)

            elif option == "r":
                fault.clear()
                print("Averia reparada", flush=True)

            elif option == "p":
                valve.close("PARADA_MANUAL")

            elif option == "m":
                if not valve.may_request():
                    print("[MENU] Estación fuera de servicio o sin enlace con Central", flush=True)
                    continue
                operator = (
                    input("Operario [FO-01]: ").strip()
                    or "FO-01"
                )

                duration = int(
                    input("Segundos [10]: ").strip()
                    or "10"
                )

                if not valve.may_request():
                    print("[MENU] Estación fuera de servicio o sin enlace con Central", flush=True)
                    continue
                outbox.put({
                    "type": "MANUAL_REQUEST",
                    "id": uuid.uuid4().hex,
                    "operator": operator,
                    "ws": station,
                    "duration": duration,
                    "submitted_at": time.time(),
                })

            elif option == "s":
                valve.close("APAGADO_ENGINE")
                stopped.set()

            elif option:
                # Al hacer docker attach no se ve el menú inicial: lo repetimos.
                print(MENU, flush=True)

        except EOFError:
            return

        except Exception as error:
            print(f"[MENU] {error}", flush=True)


def run(args):
    # Preparar Kafka antes de responder OK a las comprobaciones de salud.
    producer, consumer = open_bus(
        args.kafka_broker, ("ws_orders",)
    )

    station = None

    while station is None:
        sock = None

        try:
            sock = socket.create_connection(
                (args.monitor_host, args.monitor_port),
                timeout=5,
            )

            reader = LineReader(sock)
            send_line(sock, "IDENTIFY")
            parts = reader.read().split("#")

            if len(parts) != 2 or parts[0] != "IDENTITY":
                raise ValueError("Monitor aun no registrado")

            station = parts[1]
            initial = (sock, reader)

        except (OSError, ValueError, ConnectionError) as error:
            if sock is not None:
                sock.close()

            message = socket_error_message(error) or str(error)
            print(f"[IDENTIDAD] {message}", flush=True)
            time.sleep(2)

    fault = threading.Event()
    link = threading.Event()
    stopped = threading.Event()
    sender_stopped = threading.Event()

    outbox = queue.Queue()
    valve = Valve(station, outbox, fault, link)
    valve.key_path = ws_key_file(station, args.keys_dir)

    for event in valve.journal.recover():
        print(f"[RECUPERACIÓN] Resultado pendiente: {event['id']}", flush=True)
        outbox.put(event)

    sender_thread = threading.Thread(
        target=sender,
        # El emisor sigue vivo hasta que la válvula haya guardado y encolado END.
        args=(producer, outbox, sender_stopped, valve),
        daemon=True,
    )
    sender_thread.start()

    threading.Thread(
        target=monitor_loop,
        args=(
            args, station, link, fault, stopped,
            valve, initial,
        ),
        daemon=True,
    ).start()

    threading.Thread(
        target=keyboard,
        args=(station, outbox, valve, fault, stopped),
        daemon=True,
    ).start()

    print(f"[ENGINE] Identidad: {station}", flush=True)

    orders = {}
    try:
        while not stopped.is_set():
            try:
                for envelope in messages(consumer):
                    if envelope.get("ws") != station:
                        continue
                    try:
                        version, key = valve.key()
                        # Ningún mensaje de una versión retirada puede actuar.
                        if type(envelope.get("version")) is int and envelope["version"] < version:
                            continue
                        message = open_envelope(envelope, station, version, key, "ws_orders")
                        if message.get("ws") != station:
                            raise SecurityError("Destino de la orden inválido")
                    except (OSError, ValueError, TypeError, KeyError):
                        # Guía (errores visibles en la WS): «Mensajes con
                        # WM_Central no comprensibles». AES-GCM no autentica la
                        # orden: otra clave o mensaje alterado. No se ejecuta.
                        print("[SEGURIDAD] Mensajes con WM_Central no comprensibles: "
                              "orden descartada (clave distinta o mensaje alterado)", flush=True)
                        continue
                    if message.get("type") == "START":
                        orders[message["id"]] = (time.monotonic(), message, version)
                    elif message.get("type") == "STOP":
                        orders.pop(message.get("id"), None)
                        valve.close(message.get("reason", "CENTRAL"), message.get("id"))
                    elif message.get("type") == "WEATHER_HOLD":
                        with valve.lock:
                            valve.weather_hold = message["hold"]
                        print(f"[CLIMA] {'bloqueo diferido' if message['hold'] else 'alerta cancelada'}",
                              flush=True)
                    elif message.get("type") == "END_ACK":
                        valve.journal.delivered(message["id"])

                for identity, (seen, message, version) in list(orders.items()):
                    if time.monotonic() - seen > 15 or valve.journal.get(identity):
                        orders.pop(identity, None)
                    elif valve.may_request(identity):
                        current_version, _ = valve.key()
                        orders.pop(identity, None)
                        if current_version == version:
                            valve.start(message)

            except Exception as error:
                print(f"[KAFKA] {error}", flush=True)
                valve.close("ERROR_KAFKA")
                stopped.wait(1)

    except KeyboardInterrupt:
        pass

    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        shutdown(valve, stopped, sender_stopped, sender_thread, consumer, producer)


def shutdown(valve, stopped, sender_stopped, sender_thread, consumer, producer):
    """Cerrar, guardar y después intentar confirmar el resultado en Kafka."""
    valve.close("APAGADO_ENGINE")
    stopped.set()
    if valve.worker:
        valve.worker.join(timeout=5)
    # No anunciar «no habrá más eventos» antes de que termine quien produce END.
    # Si el disco está bloqueado, el emisor puede continuar mientras esperamos.
    if valve.worker is None or not valve.worker.is_alive():
        sender_stopped.set()
    sender_thread.join(timeout=15)
    if sender_thread.is_alive():
        print("[CIERRE] Entrega no confirmada; el diario se recuperará al arrancar.", flush=True)
    consumer.close()
    producer.close(timeout=2)


def termination_signal(signum, frame):
    # SIGTERM (docker stop) y Ctrl+C recorren el mismo finally de recuperación.
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--monitor-host", default="localhost")
    parser.add_argument("--monitor-port", type=int, required=True)
    parser.add_argument("--kafka-broker", required=True)
    parser.add_argument("--keys-dir", default=None)
    args = parser.parse_args()
    previous = signal.signal(signal.SIGTERM, termination_signal)
    try:
        run(args)
    except KeyboardInterrupt:
        print("[ENGINE] Arranque interrumpido; se conserva el diario.", flush=True)
    finally:
        signal.signal(signal.SIGTERM, previous)


if __name__ == "__main__":
    main()
