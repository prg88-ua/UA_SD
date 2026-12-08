"""Núcleo único de riego. El API y el panel se ejecutan por separado."""
import argparse
import json
import os
import re
import socket
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from WM_Central.database import connection, init_db
from WM_Central.logs import CentralLogs

from WM_Central.station_security import StationSecurity
from WM_Central.weather import WeatherState
from wm_common import broker_reachable, field, open_bus, publish
from wm_messages import label, request_denied, station_unreachable, weather_error
from wm_security import CipherWriter, SecurityError, open_envelope, tls_server


class Central(StationSecurity, WeatherState):
    def __init__(self):
        self.logs = CentralLogs()
        self.lock = threading.RLock()
        self.ready = threading.Event()
        self.monitors = {}
        self.cipher = CipherWriter()
        self.weather_stale = {}
        self.recovering = True
        with connection() as conn:
            self.stations = {
                r["id"]: dict(r) for r in conn.execute("SELECT * FROM watering_stations")
            }
        self.restore_requests()
        for ws in self.stations.values():
            # Reiniciar Central no demuestra que Monitor y Engine estén vivos.
            ws.update(live=False, health=None, seen=0)
            run = self.active.get(ws["id"])
            ws["current_operator"] = run["operator"] if run else None
            ws["current_flow"] = 0
            self.save(ws)
        # Un ACTIVE Release 1 puede venir de una válvula que ya se cerró.
        # Conservamos su última medida, sin emitir otro START al migrar.
        with connection():
            for identity, run in list(self.active.items()):
                if "key_version" not in run:
                    self.finish(identity, "MIGRACION_RELEASE1_ULTIMA_MEDIDA")
        self.log("[CENTRAL] Estado recuperado. Esperando conexiones de las estaciones.")

    def log(self, message, level="INFO", **context):
        """El mismo evento se conserva para el panel y sigue saliendo en Docker."""
        self.logs.append(message, level, **context)
        # En la terminal se añade quién, desde dónde y qué acción (lo mismo que
        # guarda la auditoría): un «TOKEN_CADUCADO» suelto no decía qué WS falló.
        who = " · ".join(str(context[key]) for key in ("actor", "origin", "action", "result")
                         if context.get(key))
        prefix = f"[{level}] " if level != "INFO" else ""
        print(f"{prefix}{message}" + (f" [{who}]" if who else ""), flush=True)

    def restore_requests(self):
        """La memoria es una caché; SQLite conserva la verdad tras una caída."""
        self.active = {}
        self.last_completed_by_operator = {}
        with connection() as conn:
            rows = conn.execute("SELECT status,payload FROM requests").fetchall()
            for row in conn.execute("SELECT * FROM watering_stations"):
                self.stations.setdefault(row["id"], dict(live=False, health=None, seen=0))
                self.stations[row["id"]].update(dict(row))
        for row in rows:
            run = json.loads(row["payload"])
            if row["status"] == "ACTIVE":
                run["last_event"] = time.monotonic()
                run.pop("last_dispatch", None)
                self.active[run["ws"]] = run
            elif row["status"] in ("FINAL", "PROVISIONAL"):
                self.remember_result(run)

    def remember_result(self, result):
        previous = self.last_completed_by_operator.get(result.get("operator"))
        # Una corrección tardía no sustituye el resultado de un riego más reciente.
        if not previous or result["timestamp"] >= previous["timestamp"]:
            self.last_completed_by_operator[result["operator"]] = result

    def store_request(self, run, status):
        with connection() as conn:
            conn.execute("""
                INSERT INTO requests VALUES (?,?,?)
                ON CONFLICT(request_id) DO UPDATE
                SET status=excluded.status,payload=excluded.payload
            """, (run["id"], status, json.dumps(run)))

    def load_request(self, request_id):
        with connection() as conn:
            row = conn.execute("SELECT status,payload FROM requests WHERE request_id=?",
                               (request_id,)).fetchone()
        return (row["status"], json.loads(row["payload"])) if row else None

    def status(self, ws):
        return self.status_with_reason(ws)[0]

    def status_with_reason(self, ws):
        """Estado de la WS y el motivo legible que se muestra en Central, Front y FO.

        Un único árbol de decisión devuelve las dos cosas: así el motivo que
        lee el profesor nunca puede contradecir al estado que decide Central.
        """
        registration = self.registration(ws["id"])
        if registration.get("revoked"):
            return "OUT_OF_SERVICE", "clave revocada; el Monitor debe autenticarse de nuevo desde su menú"
        if registration.get("registered") and not self.valid_registration(registration):
            return "OUT_OF_SERVICE", "token caducado; el Monitor debe renovarlo en WM_Registry"
        if not registration.get("registered"):
            return "OFFLINE", "sin alta en WM_Registry"
        if (registration.get("session_key") is None
                or registration.get("token_hash") != ws.get("session_token_hash")
                or registration.get("key_version") != ws.get("session_version")):
            return "OFFLINE", "Monitor sin autenticar con la clave vigente"
        if not ws["live"] or time.monotonic() - ws["seen"] > 5:
            return "OFFLINE", "sin latidos del Monitor"

        if ws["health"] is None:
            return "OFFLINE", "esperando el primer latido del Monitor"

        if ws["health"] == "KEY_ERROR":
            return "OUT_OF_SERVICE", "mensajes no comprensibles (la clave del Engine no coincide)"
        if ws["health"] != "OK":
            # El Monitor envía KO tanto si el Engine pulsa avería como si no
            # responde (p. ej. al arrancar, antes de que el Engine se conecte).
            return "LEAK", "el Monitor informa de una avería: fuga en el Engine o Engine sin respuesta"

        if ws["blocked"]:
            return "OUT_OF_SERVICE", "bloqueada desde Central; usa Activar para restaurarla"

        run = self.active.get(ws["id"])
        if self.weather_for(ws["id"])["alert"]:
            if not (run and run["started"]):
                return "OUT_OF_SERVICE", "alerta meteorológica (helada o lluvia)"
            # Guía: el riego en curso termina con normalidad y después la WS
            # pasa a fuera de servicio.
            return "WATERING", "alerta meteorológica: termina el riego en curso y después queda fuera de servicio"

        return ("WATERING" if run and run["started"] else "AVAILABLE"), None

    def save(self, ws):
        previous_status = ws.get("status")
        ws["status"], reason = self.status_with_reason(ws)

        with connection() as conn:
            conn.execute("""
                UPDATE watering_stations
                SET status=?, current_flow=?,
                    accumulated_volume=?, current_operator=?,
                    last_health_check=?, blocked=?, last_request_id=?
                WHERE id=?
            """, (
                ws["status"],
                ws["current_flow"],
                ws["accumulated_volume"],
                ws["current_operator"],
                ws["last_health_check"],
                int(ws["blocked"]),
                ws.get("last_request_id"),
                ws["id"],
            ))

        if ws["id"] in self.active:
            self.store_request(self.active[ws["id"]], "ACTIVE")
        # save se llama también en cada HEALTH: registrar solo transiciones
        # evita llenar la terminal de OK repetidos y de medidas idénticas.
        if previous_status != ws["status"]:
            level = "WARNING" if ws["status"] in ("LEAK", "OFFLINE") else "INFO"
            # Texto legible y motivo («Disponible -> Fuera de servicio · alerta
            # meteorológica»). Las averías tienen su propia acción en la auditoría;
            # FUGA queda reservada al riego que termina por fuga (ver finalize).
            self.log(f"[ESTADO] {ws['id']}: {label(previous_status)} -> {label(ws['status'])}"
                     + (f" · {reason}" if reason else ""), level,
                     actor=ws["id"], origin=ws.get("origin", "local"),
                     action="AVERIA" if ws["status"] == "LEAK" else "ESTADO")

    def snapshot(self):
        with self.lock, connection():
            self.station_metadata()
            keys = (
                "id", "location", "status", "current_flow",
                "accumulated_volume", "current_operator",
            )

            result = []
            for ws in self.stations.values():
                registration = self.registration(ws["id"])
                status, reason = self.status_with_reason(ws)
                security = ("CLAVE_ENGINE_INCORRECTA" if ws["health"] == "KEY_ERROR"
                            else ws.get("security_error"))
                weather = self.weather_for(ws["id"])
                # Los códigos se mantienen (contrato y pruebas). Los *_message y
                # status_detail son el texto que el Front muestra tal cual: así
                # el panel y la terminal de Central dicen exactamente lo mismo.
                weather["error_message"] = weather_error(weather.get("error"), weather.get("source"))
                result.append({k: ws[k] for k in keys} | dict(
                    status=status, status_detail=reason, blocked=bool(ws["blocked"]),
                    registered=bool(registration.get("registered")),
                    token_valid=self.valid_registration(registration),
                    token_expires_at=registration.get("token_expires_at"),
                    key_version=registration.get("key_version", 0),
                    revoked=bool(registration.get("revoked")),
                    active=status in ("AVAILABLE", "WATERING"),
                    last_health_check=ws["last_health_check"],
                    security_error=security,
                    security_message=station_unreachable(ws["id"], security) if security else None,
                    weather=weather))
            return result

    def register_catalog(self, payload):
        """Da de alta identidades sin modificar un riego ni una fila existente.

        Validamos TODO el lote antes de abrir la transacción. El mismo bloqueo
        que usan Kafka y los monitores protege también la caché de estaciones;
        así una identidad nueva está disponible sin reiniciar Central.
        """
        if not isinstance(payload, dict) or set(payload) - {"operators", "stations"}:
            raise ValueError("El catálogo debe contener operators y/o stations")
        catalog = {}
        limit = 500
        for kind, label in (("operators", "name"), ("stations", "location")):
            entries = payload.get(kind, [])
            if not isinstance(entries, list) or len(entries) > limit:
                raise ValueError(f"{kind} debe ser una lista de hasta {limit} elementos")
            normalized = []
            identities = set()
            for entry in entries:
                if not isinstance(entry, dict) or set(entry) != {"id", label}:
                    raise ValueError(f"Cada elemento de {kind} necesita id y {label}")
                identity = entry["id"]
                prefix = "FO" if kind == "operators" else "WS"
                if (not isinstance(identity, str)
                        or not re.fullmatch(prefix + r"-[0-9]{2,6}", identity)
                        or int(identity.split("-")[1]) < 1):
                    raise ValueError("ID de operario o estación inválido")
                text = entry[label]
                text_limit = 100
                if not isinstance(text, str) or not field(text) or len(text) > text_limit:
                    raise ValueError(f"{label} debe tener entre 1 y 100 caracteres sin # ni saltos")
                if identity in identities:
                    raise ValueError(f"ID repetido dentro de {kind}: {identity}")
                identities.add(identity)
                normalized.append((identity, text))
            catalog[kind] = normalized

        created = {"operators": 0, "stations": 0}
        with self.lock:
            pending_stations = {}
            with connection() as conn:
                for identity, name in catalog["operators"]:
                    cursor = conn.execute(
                        "INSERT OR IGNORE INTO operators(id,name) VALUES (?,?)",
                        (identity, name),
                    )
                    created["operators"] += cursor.rowcount
                for identity, location in catalog["stations"]:
                    cursor = conn.execute(
                        "INSERT OR IGNORE INTO watering_stations(id,location) VALUES (?,?)",
                        (identity, location),
                    )
                    created["stations"] += cursor.rowcount
                    if identity not in self.stations:
                        row = conn.execute(
                            "SELECT * FROM watering_stations WHERE id=?", (identity,)
                        ).fetchone()
                        station = dict(row)
                        station.update(live=False, health=None, seen=0)
                        pending_stations[identity] = station
            # Publicar en memoria SOLO después de confirmar SQLite. Ante error,
            # no queda una estación fantasma que la BD haya deshecho.
            self.stations.update(pending_stations)
        return {
            "ok": True,
            "created": created,
            "operators": [identity for identity, _ in catalog["operators"]],
            "stations": [identity for identity, _ in catalog["stations"]],
        }

    def emit(self, topic, message):
        # Outbox persistente: si caemos antes de publicar, se enviará al reiniciar.
        if topic == "ws_orders":
            reg = self.registration(message["ws"])
            if not reg.get("session_key") or not self.valid_registration(reg):
                return
            message = dict(message, _version=reg["key_version"])
        with connection() as conn:
            conn.execute("INSERT INTO central_outbox(topic,payload) VALUES (?,?)",
                         (topic, json.dumps(message)))

    def reply(self, original, kind, **data):
        self.emit("fo_responses", dict(
            type=kind, id=original["id"], operator=original.get("operator"),
            ws=original.get("ws"), **data,
        ))

    def finalize(self, run, reason, provisional=False):
        ws_id = run["ws"]
        result = dict(run, reason=reason,
                      timestamp=run.get("timestamp", time.time()),
                      updated_at=time.time(), final=not provisional)
        self.store_request(result, "PROVISIONAL" if provisional else "FINAL")
        with connection() as conn:
            # Una fila por petición, incluso si un END se retransmite varias veces.
            conn.execute("""
                INSERT INTO irrigation_history
                (request_id,ws_id,operator_id,start_time,end_time,total_volume)
                VALUES (?,?,?,?,?,?)
                ON CONFLICT(request_id) DO UPDATE
                SET end_time=excluded.end_time,total_volume=excluded.total_volume
            """, (run["id"], ws_id, run["operator"], run.get("start_time"),
                  datetime.now(timezone.utc).isoformat(), run["volume"]))
        self.remember_result(result)
        ws = self.stations[ws_id]
        # Un END antiguo nunca modifica las medidas de otra sesión.
        if ws.get("last_request_id") == run["id"]:
            ws.update(current_flow=0, current_operator=None,
                      accumulated_volume=run["volume"])
            self.save(ws)
        self.reply(result, "END", volume=run["volume"], elapsed=run["elapsed"],
                   reason=reason, final=not provisional, updated_at=result["updated_at"])
        # Guía (auditoría): las fugas se distinguen del resto de finales de riego.
        self.log(f"[FIN] {ws_id}: {reason}, {run['volume']:.2f} L",
                 "WARNING" if reason == "FUGA" else "INFO",
                 actor=ws_id, origin=ws.get("origin", "desconocido"),
                 action="FUGA" if reason == "FUGA" else "FIN_RIEGO", result=reason)

    def finish(self, ws_id, reason):
        with self.lock, connection():
            run = self.active.pop(ws_id, None)
            if run:
                self.finalize(run, reason, provisional="ULTIMA_MEDIDA" in reason)

    def stop_order(self, ws_id, reason):
        run = self.active.get(ws_id)
        if run:
            self.emit("ws_orders", dict(type="STOP", id=run["id"],
                                       ws=ws_id, reason=reason))

    def handle_request(self, message, *, station_origin=False, admin=False):
        with self.lock, connection():
            identity, operator = message.get("id"), message.get("operator")
            if (not isinstance(identity, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", identity)
                    or not field(operator) or len(operator) > 40):
                return
            with connection() as conn:
                operator_ok = conn.execute("SELECT 1 FROM operators WHERE id=?",
                                           (message["operator"],)).fetchone()
            if not (admin and message["operator"] == "CENTRAL") and not operator_ok:
                self.reply(message, "DENIED", reason="OPERARIO_NO_REGISTRADO",
                           detail=request_denied("OPERARIO_NO_REGISTRADO"))
                self.log(f"Operario {operator} no registrado: solicitud denegada", "WARNING", actor=operator,
                         origin=f"declarado por FO: {str(message.get('origin') or 'desconocido')[:80]}",
                         action="SOLICITUD", result="DENEGADA")
                return
            if message.get("type") == "LIST":
                op = message["operator"]
                active = next((dict(r) for r in self.active.values()
                               if r["operator"] == op), None)
                completed = self.last_completed_by_operator.get(op)
                wanted = self.load_request(message.get("recover_id"))
                if wanted and wanted[1].get("operator") == op:
                    if wanted[0] == "ACTIVE":
                        active = wanted[1]
                    elif wanted[0] in ("FINAL", "PROVISIONAL", "DENIED"):
                        completed = wanted[1]
                self.reply(message, "STATIONS", stations=self.snapshot(),
                           active_order=active, last_completed=completed)
                return
            if message.get("type") != "REQUEST" or not field(message.get("ws")):
                self.reply(message, "DENIED", reason="PETICION_INVALIDA")
                return
            previous = self.load_request(message["id"])
            if previous:
                status, run = previous
                if run["operator"] != message["operator"] or run["ws"] != message["ws"]:
                    self.reply(message, "DENIED", reason="ID_PETICION_REUTILIZADO")
                elif status == "DENIED":
                    self.reply(run, "DENIED", reason=run["reason"], detail=run.get("detail"))
                elif status in ("FINAL", "PROVISIONAL"):
                    self.reply(run, "END", volume=run["volume"], elapsed=run["elapsed"],
                               reason=run["reason"], final=run.get("final", True),
                               updated_at=run["updated_at"])
                else:
                    self.reply(run, "ACK" if run["started"] else "PENDING",
                               reason="PETICION_YA_REGISTRADA")
                return
            ws_id = message["ws"]
            duration = message.get("duration")
            self.station_metadata()
            ws = self.stations.get(ws_id)
            origin = (ws.get("origin", "desconocido") if station_origin and ws
                      else str(message.get("origin") or "desconocido")[:80])
            if not station_origin and not admin:
                origin = f"declarado por FO: {origin}"
            reason = None
            # Los PCs pueden tener horas distintas. La fecha es informativa;
            # la identidad persistente de la petición evita ejecutar duplicados.
            if type(duration) is not int or not 1 <= duration <= 3600:
                reason = "DURACION_INVALIDA"
            elif not self.ready.is_set():
                reason = "CENTRAL_NO_DISPONIBLE"
            elif ws is None:
                reason = "ESTACION_NO_EXISTE"
            elif (self.status(ws) != "AVAILABLE" or ws_id in self.active
                  or self.weather_for(ws_id)["alert"]):
                reason = "ESTACION_NO_DISPONIBLE"
            if reason:
                detail = request_denied(reason, ws_id)
                if reason == "ESTACION_NO_DISPONIBLE":
                    # Guía: «WS X no disponible. WS fuera de servicio.» Se añade
                    # el motivo concreto (clima, bloqueo, clave...) del estado.
                    status, why = self.status_with_reason(ws)
                    if ws_id in self.active:
                        detail = f"{ws_id} no disponible. Ya tiene un riego en curso o pendiente de confirmar."
                    else:
                        phrase = {"OFFLINE": "WS desconectada", "LEAK": "WS averiada"}.get(
                            status, "WS fuera de servicio")
                        detail = f"{ws_id} no disponible. {phrase}" + (f": {why}." if why else ".")
                # El detalle legible viaja junto al código: el FO lo imprime
                # y una repetición del mismo ID recibe la misma explicación.
                result = dict(message, reason=reason, detail=detail,
                              timestamp=time.time(), updated_at=time.time())
                self.store_request(result, "DENIED")
                self.reply(message, "DENIED", reason=reason, detail=detail)
                self.log(f"Solicitud denegada: {detail}", "WARNING",
                         actor=ws_id if station_origin else message["operator"],
                         origin=origin, action="SOLICITUD", result="DENEGADA")
                return
            # Copiar campos del pedido, sin almacenar propiedades arbitrarias de Kafka.
            run = dict(type="REQUEST", id=message["id"], operator=message["operator"], ws=ws_id,
                       duration=duration, started=False, volume=0.0, elapsed=0.0,
                       last_event=time.monotonic(), start_time=datetime.now(timezone.utc).isoformat(),
                       key_version=self.registration(ws_id)["key_version"])
            self.active[ws_id] = run
            ws.update(accumulated_volume=0, current_operator=message["operator"],
                      last_request_id=run["id"])
            self.save(ws)
            self.reply(run, "PENDING", reason="ESPERANDO_CONFIRMACION_ENGINE")
            self.emit("ws_orders", dict(run, type="START"))
            self.log(f"[SOLICITUD] {message['operator']} -> {ws_id}, {duration} s, ID {run['id']}",
                     actor=ws_id if station_origin else message["operator"], origin=origin,
                     action="SOLICITUD")

    def handle_event(self, message):
        with self.lock, connection():
            ws_id, request_id = message.get("ws"), message.get("id")
            if not field(ws_id) or ws_id not in self.stations or not field(request_id):
                return
            previous = self.load_request(request_id)
            if previous and previous[0] in ("FINAL", "DENIED"):
                if message.get("type") == "END" and previous[1].get("ws") == ws_id:
                    self.emit("ws_orders", dict(type="END_ACK", id=request_id, ws=ws_id))
                return  # Evento duplicado de una transacción ya cerrada.
            active = self.active.get(ws_id)
            run = active if active and active["id"] == request_id else None
            kind = message.get("type")
            if run is None:
                if kind != "END":
                    return
                if not previous or previous[1].get("ws") != ws_id:
                    return
                run = previous[1]
            ws = self.stations[ws_id]
            if kind == "STARTED":
                if run["started"]:
                    return
                run.update(started=True, last_event=time.monotonic())
                self.save(ws)
                self.reply(run, "ACK", reason="RIEGO_INICIADO")
            elif kind in ("TELEMETRY", "END"):
                volume, elapsed = float(message["volume"]), float(message["elapsed"])
                flow = float(message.get("flow", 0))
                if not (run["volume"] <= volume <= 1000000 and
                        run["elapsed"] <= elapsed <= 7200 and 0 <= flow <= 10000):
                    return
                run.update(volume=volume, elapsed=elapsed, last_event=time.monotonic())
                if kind == "END":
                    if active and active["id"] == request_id:
                        self.active.pop(ws_id)
                    if message.get("reason") == "FUGA" and ws.get("last_request_id") == request_id:
                        # Kafka puede adelantar al latido que aún dice OK.
                        # Sostener la alarma hasta ver el KO o vencer el
                        # desfase de los dos saltos Monitor–Engine–Central.
                        if ws.get("monitor_health") != "KO":
                            ws["leak_pending_until"] = time.monotonic() + 3
                        ws["health"] = "KO"
                    self.finalize(run, message.get("reason", "COMPLETADO"))
                    self.emit("ws_orders", dict(type="END_ACK", id=request_id, ws=ws_id))
                else:
                    ws.update(accumulated_volume=volume, current_flow=flow)
                    self.save(ws)
                    self.reply(run, "UPDATE", volume=volume, elapsed=elapsed, flow=flow)

    def admin(self, action, target, duration=10, *, actor="PANEL", origin="local"):
        with self.lock, connection():
            self.station_metadata()
            ids = (
                list(self.stations)
                if target == "ALL"
                else [target]
            )

            if any(i not in self.stations for i in ids):
                return {"error": "ESTACION_NO_EXISTE"}, 404
            if action == "revoke":
                if target == "ALL":
                    return {"error": "REVOCACION_INDIVIDUAL"}, 400
                return self.revoke(target, actor, origin)

            if action == "start":
                if (
                    type(duration) is not int
                    or not 1 <= duration <= 3600
                ):
                    return {"error": "DURACION_INVALIDA"}, 400

                for ws_id in ids:
                    self.handle_request({
                        "type": "REQUEST",
                        "id": uuid.uuid4().hex,
                        "operator": "CENTRAL",
                        "ws": ws_id,
                        "duration": duration,
                        "submitted_at": time.time(),
                        "origin": origin,
                    }, admin=True)

            elif action in ("block", "activate"):
                for ws_id in ids:
                    ws = self.stations[ws_id]
                    ws["blocked"] = action == "block"

                    if action == "block":
                        self.stop_order(ws_id, "BLOQUEADA")

                    self.save(ws)

            else:
                return {"error": "ACCION_INVALIDA"}, 400

            self.log(f"[PANEL] Acción {action} sobre {target}", actor=actor, origin=origin,
                     action=f"PANEL_{action.upper()}")
            return {"status": "OK"}, 200

    def watchdog(self):
        while True:
            time.sleep(0.5)

            with self.lock, connection():
                self.station_metadata()
                for ws_id, ws in list(self.stations.items()):
                    weather = self.weather_for(ws_id)
                    was_stale = self.weather_stale.get(ws_id, False)
                    if weather["sampled_at"] and weather["stale"] and not was_stale:
                        self.log(f"{ws_id}: imposible acceder al clima. WM_W lleva más de 12 s sin "
                                 "enviar datos; se mantiene la última decisión meteorológica.", "WARNING",
                                 actor="WM_W", origin="Central", action="CLIMA_ANTIGUO",
                                 result="ERROR")
                    self.weather_stale[ws_id] = weather["stale"]
                    if (
                        ws["live"]
                        and time.monotonic() - ws["seen"] > 5
                    ):
                        ws["live"] = False
                        sock = self.monitors.get(ws_id)

                        if sock:
                            try:
                                sock.shutdown(socket.SHUT_RDWR)
                            except OSError:
                                pass

                        self.stop_order(ws_id, "DESCONECTADA")
                        self.finish(
                            ws_id, "DESCONECTADA_ULTIMA_MEDIDA"
                        )
                        self.save(ws)

                for ws_id, run in list(self.active.items()):
                    if self.recovering or not self.ready.is_set():
                        continue
                    limit = 6 if run["started"] else 12

                    if time.monotonic() - run["last_event"] > limit:
                        self.stop_order(
                            ws_id, "SIN_RESPUESTA_ENGINE"
                        )
                        self.finish(
                            ws_id, "SIN_RESPUESTA_ULTIMA_MEDIDA"
                        )

    def offsets(self):
        with connection() as conn:
            return {(r["topic"], r["partition_id"]): r["next_offset"]
                    for r in conn.execute("SELECT * FROM kafka_offsets")}

    def flush_outbox(self, producer):
        with connection() as conn:
            rows = conn.execute("SELECT * FROM central_outbox ORDER BY id LIMIT 50").fetchall()
        for row in rows:
            topic, message = row["topic"], json.loads(row["payload"])
            if topic == "ws_orders":
                with self.lock:
                    wire = self.protect_order(message)
            else:
                wire = message
            if wire is not None:
                publish(producer, topic, wire)
            # La caída entre ACK y DELETE implica un duplicado, nunca una pérdida.
            with connection() as conn:
                conn.execute("DELETE FROM central_outbox WHERE id=?", (row["id"],))

    def protect_order(self, message):
        station = message.get("ws")
        version = message.get("_version")
        # Las filas Release 1 o de una clave retirada se consumen sin publicar.
        if not isinstance(station, str) or version is None:
            return None
        reg = self.registration(station)
        if version != reg.get("key_version") or not reg.get("session_key") or not self.valid_registration(reg):
            return None
        if message["type"] == "START":
            run = self.active.get(station)
            if (not run or run["id"] != message["id"] or run["started"] or run["key_version"] != version
                    or not self.ready.is_set() or self.status(self.stations[station]) != "AVAILABLE"):
                return None
        if message["type"] == "WEATHER_HOLD" and message.get("hold") != self.weather_for(station)["alert"]:
            return None
        payload = {k: v for k, v in message.items() if not k.startswith("_")}
        return self.cipher.seal(station, version, reg["session_key"], "ws_orders", payload)

    def process_record(self, record):
        """Confirmar el efecto y el offset en la MISMA transacción SQLite."""
        with self.lock, connection() as conn:
            previous = conn.execute(
                "SELECT next_offset FROM kafka_offsets WHERE topic=? AND partition_id=?",
                (record.topic, record.partition)).fetchone()
            if previous and record.offset < previous[0]:
                return
            identity = None
            try:
                message = json.loads(record.value.decode("utf-8"))
                if not isinstance(message, dict):
                    raise ValueError("Se esperaba un objeto JSON")
                if record.topic == "fo_requests" and message.get("type") in ("REQUEST", "LIST"):
                    self.handle_request(message)
                elif record.topic == "ws_events":
                    identity = message.get("ws")
                    if not isinstance(identity, str) or identity not in self.stations:
                        raise SecurityError("Estación desconocida")
                    reg = self.registration(identity)
                    if not self.valid_registration(reg) or not reg.get("session_key"):
                        raise SecurityError("Registro o clave inválido")
                    message = open_envelope(message, identity, reg["key_version"],
                                            reg["session_key"], "ws_events")
                    if message.get("ws") != identity:
                        raise SecurityError("Identidad del evento distinta")
                    if message.get("type") == "MANUAL_REQUEST":
                        self.handle_request(dict(message, type="REQUEST"), station_origin=True)
                    elif message.get("type") in ("STARTED", "TELEMETRY", "END"):
                        self.handle_event(message)
                    else:
                        raise SecurityError("Evento de estación desconocido")
                    if self.stations[identity].pop("security_error", None):
                        # Mensaje de restauración (guía): las claves vuelven a coincidir.
                        self.log(f"Comunicación con {identity} restablecida: sus mensajes vuelven a "
                                 "descifrarse.", actor=identity,
                                 origin=self.stations[identity].get("origin", "desconocido"),
                                 action="CIFRADO_WS", result="RECUPERADO")
                else:
                    raise ValueError("Tipo de mensaje incompatible con el topic")
            except (UnicodeError, ValueError, TypeError, KeyError, OverflowError):
                station = self.stations.get(identity, {}) if isinstance(identity, str) else {}
                if station and self.valid_registration(self.registration(identity)):
                    station["security_error"] = "MENSAJE_WS_NO_AUTENTICADO"
                # Guía: «Imposible conectar con WS X. Mensajes no comprensibles.»
                text = (station_unreachable(identity, "MENSAJE_WS_NO_AUTENTICADO")
                        if station else f"Mensaje inválido en {record.topic} (origen no identificado).")
                self.log(text, "WARNING",
                         actor=station.get("id", "desconocido"),
                         origin=station.get("origin", "Kafka, origen no verificado"),
                         action="MENSAJE_INVALIDO", result="DENEGADO")
            conn.execute("""
                INSERT INTO kafka_offsets VALUES (?,?,?)
                ON CONFLICT(topic,partition_id) DO UPDATE
                SET next_offset=MAX(next_offset,excluded.next_offset)
            """, (record.topic, record.partition, record.offset+1))

    def kafka(self, broker):
        while True:
            producer, consumer = open_bus(broker, ("fo_requests", "ws_events"), self.offsets())
            self.recovering = True
            try:
                targets = consumer.end_offsets(consumer.assignment())
                with connection() as conn:
                    for partition in consumer.assignment():
                        conn.execute("INSERT OR IGNORE INTO kafka_offsets VALUES (?,?,?)",
                                     (partition.topic, partition.partition, consumer.position(partition)))
                next_probe = 0.0
                while True:
                    if time.monotonic() >= next_probe:
                        if not broker_reachable(broker):
                            raise ConnectionError("Broker Kafka no disponible")
                        next_probe = time.monotonic() + 2
                    for batch in consumer.poll(timeout_ms=200).values():
                        for record in batch:
                            self.process_record(record)
                    confirmed = self.offsets()
                    if all(confirmed.get((p.topic, p.partition), 0) >= target
                           for p, target in targets.items()):
                        self.recovering = False
                        if not self.ready.is_set():
                            self.log("[KAFKA] Conectado. Recuperación de mensajes completada.")
                        self.ready.set()
                    self.flush_outbox(producer)
            except Exception as error:
                self.ready.clear()
                self.log(f"[KAFKA] Reconectando: {error}", "ERROR")
                # Si falló una escritura, descartar también su caché en memoria.
                with self.lock:
                    self.restore_requests()
            finally:
                self.ready.clear()
                consumer.close()
                producer.close(timeout=3)


def main():
    from WM_Central.internal_api import create_app

    parser = argparse.ArgumentParser()
    parser.add_argument("--socket-port", type=int, required=True)
    parser.add_argument("--kafka-broker", required=True)
    parser.add_argument("--internal-port", type=int, default=int(os.getenv("WM_INTERNAL_PORT", "5001")))
    parser.add_argument("--tls-cert", default=os.getenv("WM_CENTRAL_CERT_FILE"), required=not os.getenv("WM_CENTRAL_CERT_FILE"))
    parser.add_argument("--tls-key", default=os.getenv("WM_CENTRAL_KEY_FILE"), required=not os.getenv("WM_CENTRAL_KEY_FILE"))
    args = parser.parse_args()
    # En despliegues nuevos el BAT da de alta las identidades que se abran.
    # Activar el demo es opcional; las identidades y el historial existentes
    # siempre se conservan, incluso cuando WM_SEED_DEMO está desactivado.
    seed_demo = os.environ.get("WM_SEED_DEMO", "0").strip().lower() in ("1", "true", "yes")
    tls = tls_server(args.tls_cert, args.tls_key)
    init_db(seed_demo=seed_demo)
    central = Central()
    for target, values in (
        (central.kafka, (args.kafka_broker,)),
        (central.sockets, (args.socket_port, tls)),
        (central.watchdog, ()),
    ):
        threading.Thread(target=target, args=values, daemon=True).start()
    create_app(central).run(
        host="0.0.0.0",
        port=args.internal_port,
        debug=False,
        use_reloader=False,
    )


if __name__ == "__main__":
    main()
