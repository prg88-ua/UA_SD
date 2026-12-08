"""Estado de meteorología persistente e independiente de los demás bloqueos."""
import json
import math
import re
import time

from WM_Central.database import connection
from wm_common import field
from wm_messages import weather_error


class WeatherState:
    def weather_for(self, station):
        with connection() as conn:
            row = conn.execute("SELECT payload FROM weather WHERE ws_id=?", (station,)).fetchone()
        data = (json.loads(row[0]) if row else
                dict(city=None, source=None, temperature=None, rain=None, alert=False,
                     sampled_at=None, observed_at=None, error=None))
        data["stale"] = not data["sampled_at"] or time.time() - data["sampled_at"] > 12
        return data

    def put_weather(self, station, body, origin):
        now = time.time()
        if not isinstance(body, dict):
            return {"error": "OBSERVACION_INVALIDA"}, 400
        city, source, stamp = (body.get(k) for k in ("city", "source", "sampled_at"))
        observation, error = body.get("observation"), body.get("error")
        if (not field(city) or len(city) > 160 or source not in ("openweather", "simulated")
                or not timestamp(stamp, now)
                or (error is not None and (not isinstance(error, str)
                    or not re.fullmatch(r"[A-Z0-9_]{1,60}", error)))
                or (observation is None and not error)):
            return {"error": "OBSERVACION_INVALIDA"}, 400
        if observation is not None:
            if not isinstance(observation, dict):
                return {"error": "OBSERVACION_INVALIDA"}, 400
            observed, temperature, rain = (observation.get(k) for k in
                                           ("observed_at", "temperature", "rain"))
            if (not timestamp(observed, stamp) or type(temperature) not in (int, float)
                    or not -150 <= temperature <= 100 or type(rain) is not bool):
                return {"error": "OBSERVACION_INVALIDA"}, 400

        with self.lock, connection() as conn:
            self.station_metadata()
            if station not in self.stations:
                return {"error": "ESTACION_NO_EXISTE"}, 404
            old = self.weather_for(station)
            if old["sampled_at"] and stamp <= old["sampled_at"]:
                if stamp == old["sampled_at"]:
                    return {"ok": True, "weather": old}, 200
                return {"error": "OBSERVACION_ANTIGUA"}, 409
            # Si cambia la ciudad y falla el proveedor, la decisión anterior
            # sigue vigente, aunque sus medidas sigan atribuidas a la anterior.
            data = dict(old, city=city, source=source, sampled_at=stamp, error=error,
                        stale=now - stamp > 12)
            if observation is not None and (old["city"] != city or
                                             observed >= (old["observed_at"] or 0)):
                data.update(observed_at=observed, temperature=temperature, rain=rain,
                            observed_city=city, observed_source=source, alert=temperature < 0 or rain)
            conn.execute("""
                INSERT INTO weather(ws_id,payload) VALUES (?,?)
                ON CONFLICT(ws_id) DO UPDATE SET payload=excluded.payload
            """, (station, json.dumps(data)))
            if data["alert"] != old["alert"]:
                self.emit("ws_orders", dict(type="WEATHER_HOLD", ws=station, hold=data["alert"],
                                            sampled_at=stamp))
                if data["alert"]:
                    text = (f"{station}: alerta meteorológica activada en {city} "
                            f"({data['temperature']} °C{', lluvia' if data['rain'] else ''}). "
                            "Se para la WS; un riego en curso termina con normalidad.")
                else:
                    # La misma transacción ya ve el clima nuevo: si la WS sigue
                    # fuera de servicio (p. ej. bloqueada), se dice el motivo.
                    status, why = self.status_with_reason(self.stations[station])
                    text = (f"{station}: alerta meteorológica cancelada en {city}. "
                            + (f"La WS sigue fuera de servicio: {why}." if status == "OUT_OF_SERVICE"
                               else "La WS se restaura."))
                self.log(text, actor="WM_W", origin=origin, action="CLIMA")
            if old["error"] != error or (old["stale"] and not data["stale"]):
                # Guía: «Imposible acceder al clima. Conexión con OpenWeather no
                # disponible.» El código del proveedor se conserva entre paréntesis.
                if error:
                    text = f"{station}: {weather_error(error, source)}"
                elif not old["sampled_at"]:
                    text = f"{station}: primeros datos meteorológicos recibidos de WM_W ({city})."
                else:
                    text = f"{station}: acceso al clima restablecido; datos meteorológicos actualizados."
                self.log(text, "WARNING" if error else "INFO", actor="WM_W", origin=origin,
                         action="PROVEEDOR_CLIMA", result="ERROR" if error else "RECUPERADO")
            self.save(self.stations[station])
        return {"ok": True, "weather": data}, 200


def timestamp(value, reference):
    return type(value) in (int, float) and 0 < value <= reference + 120 and math.isfinite(value)
