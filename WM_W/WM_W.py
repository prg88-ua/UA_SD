"""Oficina meteorológica. Configuración de ciudades y consulta concurrente."""

import argparse
import json
import math
import os
import re
import socket
import ssl
import threading
import time
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from wm_messages import service_error, weather_error
from wm_state import atomic_json, state_dir


OPENWEATHER_URL = "https://api.openweathermap.org/data/2.5/weather"
POLL_SECONDS = 4
MAX_RESPONSE = 64 * 1024


class ServiceError(Exception):
    """Código saneado para el menú y API. Las URLs del proveedor contienen la clave."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def service_url(value, *, simulate=False, plain=False):
    """Valida la URL de un servicio.

    WM_Registry se consulta siempre por HTTPS (canal seguro que exige la guía).
    API_Central (``plain=True``) y el simulador meteorológico admiten HTTP.
    """
    if not value:
        raise ValueError("Indique la URL del servicio")
    parsed = urlsplit(value)
    schemes = ("https", "http") if simulate or plain else ("https",)
    if (
        parsed.scheme not in schemes
        or not parsed.hostname
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.port == 0
    ):
        raise ValueError("URL de servicio inválida. WM_Registry exige HTTPS")
    return value.rstrip("/")


def secret_file(path):
    try:
        value = Path(path).read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeError, TypeError):
        raise ServiceError("CREDENTIAL_UNAVAILABLE") from None
    if not value or any(not 33 <= ord(char) <= 126 for char in value):
        raise ServiceError("CREDENTIAL_UNAVAILABLE")
    return value


class JsonClient:
    def __init__(self, timeout, ca_file=None):
        self.timeout = timeout
        trust = ssl.create_default_context(cafile=ca_file)
        # No reenviar credenciales a otro servidor en una redirección.
        self.opener = build_opener(NoRedirect(), HTTPSHandler(context=trust))

    def request(self, url, *, method="GET", body=None, token=None):
        headers = {"Accept": "application/json"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        payload = None
        if body is not None:
            payload = json.dumps(body, allow_nan=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = Request(url, method=method, data=payload, headers=headers)
        deadline = time.monotonic() + self.timeout
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                data = bytearray()
                while len(data) <= MAX_RESPONSE:
                    chunk = response.read1(min(8192, MAX_RESPONSE + 1 - len(data)))
                    if time.monotonic() >= deadline:
                        raise ServiceError("TIMEOUT")
                    if not chunk:
                        break
                    data.extend(chunk)
            if len(data) > MAX_RESPONSE:
                raise ServiceError("RESPONSE_TOO_LARGE")
            return json.loads(data)
        except HTTPError as error:
            code = error.code
            error.close()
            raise ServiceError(f"HTTP_{code}") from None
        except URLError as error:
            if isinstance(error.reason, TimeoutError):
                raise ServiceError("TIMEOUT") from None
            if isinstance(error.reason, ssl.SSLError):
                raise ServiceError("TLS_ERROR") from None
            raise ServiceError("CONNECTION_ERROR") from None
        except socket.timeout:
            raise ServiceError("TIMEOUT") from None
        except ssl.SSLError:
            raise ServiceError("TLS_ERROR") from None
        except OSError:
            raise ServiceError("CONNECTION_ERROR") from None
        except (HTTPException, ValueError, UnicodeError):
            raise ServiceError("RESPONSE_INVALID") from None


def finite_number(value):
    return type(value) in (float, int) and math.isfinite(value)


def observation(payload, sampled_at):
    """Interpreta el mismo JSON de OpenWeather en los dos modos."""
    try:
        code = str(payload.get("cod", 200))
        if code != "200":
            raise ServiceError(f"HTTP_{code}" if re.fullmatch(r"[45]\d{2}", code) else "RESPONSE_INVALID")
        temp = payload["main"]["temp"]
        conditions = payload["weather"]
        if not finite_number(temp) or not isinstance(conditions, list) or not conditions:
            raise ValueError
        rain = False
        for condition in conditions:
            code = condition["id"]
            if type(code) is not int or not isinstance(condition["main"], str):
                raise ValueError
            # Algunos códigos de tormenta incluyen lluvia o llovizna.
            rain |= (
                condition["main"].casefold() in ("rain", "drizzle")
                or 300 <= code < 400
                or 500 <= code < 600
                or code in (200, 201, 202, 230, 231, 232, 615, 616)
            )
        rain_amounts = payload.get("rain", {})
        if isinstance(rain_amounts, dict):
            rain |= any(finite_number(value) and value > 0 for value in rain_amounts.values())
        reported_at = payload.get("dt")
        observed_at = min(reported_at, sampled_at) if finite_number(reported_at) and reported_at > 0 else sampled_at
        return {"observed_at": observed_at, "temperature": temp, "rain": rain}
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        raise ServiceError("RESPONSE_INVALID") from None


class OpenWeather:
    def __init__(self, client, key_file=None, simulated_url=None):
        self.client = client
        self.key_file = key_file
        self.url = service_url(simulated_url, simulate=True) if simulated_url else OPENWEATHER_URL
        self.source = "simulated" if simulated_url else "openweather"

    def sample(self, city):
        params = {"q": city, "units": "metric"}
        try:
            if self.source == "openweather":
                params["appid"] = secret_file(self.key_file)
            payload = self.client.request(f"{self.url}?{urlencode(params)}")
            sampled_at = time.time()
            return sampled_at, observation(payload, sampled_at), None
        except ServiceError as error:
            return time.time(), None, str(error)


class Registry:
    def __init__(self, client, url):
        self.client = client
        self.url = service_url(url)

    def stations(self):
        payload = self.client.request(f"{self.url}/stations")
        if not isinstance(payload, list):
            raise ServiceError("RESPONSE_INVALID")
        entries = {}
        for row in payload:
            if (
                not isinstance(row, dict)
                or not valid_station(row.get("id"))
                or not isinstance(row.get("location"), str)
                or type(row.get("registered")) is not bool
            ):
                raise ServiceError("RESPONSE_INVALID")
            entries[row["id"]] = row
        return entries


class CentralApi:
    """Publica en API_Central (PUT /api/weather/<ws>) el clima de cada estación."""

    def __init__(self, client, url):
        self.client = client
        self.url = service_url(url, plain=True)

    def publish(self, station, report):
        self.client.request(
            f"{self.url}/api/weather/{quote(station, safe='')}",
            method="PUT",
            body=report,
        )


def api_message(error):
    """Resultado de publicar en API_Central, legible para quien maneja WM_W."""
    if error is None:
        return "Conexión con API_Central restablecida."
    specific = {
        "HTTP_400": "Central rechaza la observación por no ser válida (HTTP_400).",
        "HTTP_404": "Central no conoce esta WS; revisa el ID en el catálogo (HTTP_404).",
        "HTTP_409": "Central ya tiene una muestra más reciente; esta se descarta (HTTP_409).",
    }
    return specific.get(error) or service_error("API_Central", error)


def valid_station(station):
    return (
        isinstance(station, str)
        and re.fullmatch(r"WS-[0-9]{2,6}", station) is not None
        and int(station[3:]) > 0
    )


def valid_city(city):
    return isinstance(city, str) and 1 <= len(city) <= 100 and city.isprintable()


class WeatherOffice:
    def __init__(self, provider, registry, api, cities_file, *, clock=time.time):
        self.provider = provider
        self.registry = registry
        self.api = api
        self.cities_file = Path(cities_file)
        self.clock = clock
        self.lock = threading.RLock()
        self.stopped = threading.Event()
        self.cities = self.load_cities()
        self.catalog = None
        self.generations = {}
        self.reports = {}

    def load_cities(self):
        try:
            values = json.loads(self.cities_file.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            raise ValueError("No se pudo leer el archivo de ciudades") from None
        if not isinstance(values, dict) or any(
            not valid_station(station) or not valid_city(city) or city != city.strip()
            for station, city in values.items()
        ):
            raise ValueError("Se esperaba un objeto JSON con IDs WS y nombres de ciudades")
        return values

    def selected_stations(self):
        # Con Registry caído, se conservan las últimas identidades conocidas.
        # Tras un arranque sin Registry se prueban las WS del archivo privado.
        with self.lock:
            return {
                station: city
                for station, city in self.cities.items()
                if self.catalog is None or self.catalog.get(station, {}).get("registered")
            }

    def set_catalog(self, entries):
        with self.lock:
            previous = set(self.selected_stations())
            self.catalog = entries
            for station in previous - set(self.selected_stations()):
                self.generations[station] = self.generations.get(station, 0) + 1
                self.reports.pop(station, None)

    def station_rows(self):
        with self.lock:
            return [
                (station, (self.catalog or {}).get(station, {}), self.cities.get(station), self.reports.get(station))
                for station in sorted(set(self.cities) | set(self.catalog or {}))
            ]

    def set_city(self, station, city):
        city = city.strip() if isinstance(city, str) else city
        if not valid_station(station) or not valid_city(city):
            raise ValueError("Indique un ID WS válido y una ciudad de 1 a 100 caracteres")
        with self.lock:
            if self.cities.get(station) == city:
                return
            updated = self.cities | {station: city}
            self.cities_file.parent.mkdir(parents=True, exist_ok=True)
            atomic_json(self.cities_file, updated)
            self.cities = updated
            self.generations[station] = self.generations.get(station, 0) + 1
            self.reports[station] = {
                "city": city,
                "source": self.provider.source,
                "sampled_at": self.clock(),
                "observation": None,
                "error": "AWAITING_CITY_SAMPLE",
            }

    def targets_for(self, city_key):
        with self.lock:
            return [
                (station, city, self.generations.get(station, 0))
                for station, city in self.selected_stations().items()
                if city.casefold() == city_key
            ]

    def record(self, targets, sampled_at, observed, error):
        with self.lock:
            selected = self.selected_stations()
            for station, city, generation in targets:
                # Incluso A -> B -> A invalida una consulta iniciada en la primera A.
                if generation != self.generations.get(station, 0) or selected.get(station) != city:
                    continue
                previous = self.reports.get(station) or {}
                if previous.get("sampled_at", 0) > sampled_at:
                    continue
                last_valid = previous.get("observation")
                self.reports[station] = {
                    "city": city,
                    "source": self.provider.source,
                    "sampled_at": sampled_at,
                    # Se reconcilia el último dato válido si la API se perdió antes de entregarlo.
                    "observation": observed if observed is not None else last_valid,
                    "error": error,
                }
                if error != previous.get("error"):
                    # Mismo texto que Central y el Front («Imposible acceder al
                    # clima...»), con el código saneado entre paréntesis.
                    if error:
                        detail = weather_error(error, self.provider.source)
                    elif previous.get("error") == "AWAITING_CITY_SAMPLE":
                        detail = "primera consulta de la nueva ciudad completada"
                    else:
                        detail = "acceso al clima restablecido; consulta recuperada"
                    print(f"[CLIMA {station}] {city}: {detail}", flush=True)
                if observed is not None and (
                    not last_valid or
                    (observed["temperature"] < 0 or observed["rain"])
                    != (last_valid["temperature"] < 0 or last_valid["rain"])
                ):
                    state = "ALERTA" if observed["temperature"] < 0 or observed["rain"] else "FAVORABLE"
                    print(f"[CLIMA {station}] {city}: {state} ({observed['temperature']} °C)", flush=True)

    def latest(self, station):
        with self.lock:
            if station in self.selected_stations():
                return self.reports.get(station)
            return None

    def city_loop(self, city_key, stop):
        while not stop.is_set() and not self.stopped.is_set():
            started = time.monotonic()
            targets = self.targets_for(city_key)
            if targets:
                self.record(targets, *self.provider.sample(targets[0][1]))
            stop.wait(max(0, POLL_SECONDS - (time.monotonic() - started)))

    def registry_loop(self):
        previous_error = None
        while not self.stopped.is_set():
            try:
                self.set_catalog(self.registry.stations())
                error = None
            except ServiceError as failure:
                error = str(failure)
            if error != previous_error:
                print("[REGISTRY] " + (service_error("WM_Registry", error)
                                       + " Se mantienen las últimas WS conocidas." if error
                                       else "Conexión con WM_Registry restablecida."), flush=True)
            previous_error = error
            self.stopped.wait(POLL_SECONDS)

    def publisher_loop(self, station, stop):
        sent_at = None
        previous_error = None
        while not stop.is_set() and not self.stopped.is_set():
            report = self.latest(station)
            if report is not None and report["sampled_at"] != sent_at:
                try:
                    self.api.publish(station, report)
                    error = None
                    sent_at = report["sampled_at"]
                except ServiceError as failure:
                    error = str(failure)
                    if error == "HTTP_409":
                        # Una muestra anterior a la de Central ya no es publicable.
                        sent_at = report["sampled_at"]
                if error != previous_error:
                    print(f"[API_CENTRAL {station}] {api_message(error)}", flush=True)
                previous_error = error
            # Cada reintento vuelve a leer la última muestra. La cola no guarda transiciones antiguas.
            stop.wait(0.75)

    def run(self):
        threading.Thread(target=self.registry_loop, daemon=True).start()
        workers = {}
        try:
            while not self.stopped.is_set():
                stations = self.selected_stations()
                desired = {
                    ("city", city.casefold()): self.city_loop for city in stations.values()
                }
                desired.update({("api", station): self.publisher_loop for station in stations})
                for key in workers.keys() - desired.keys():
                    # Retener la plaza hasta que finalice su petición en curso.
                    workers[key][0].set()
                for key in list(workers):
                    if not workers[key][1].is_alive():
                        del workers[key]
                for key in desired.keys() - workers.keys():
                    stop = threading.Event()
                    worker = threading.Thread(target=desired[key], args=(key[1], stop), daemon=True)
                    workers[key] = (stop, worker)
                    worker.start()
                self.stopped.wait(0.25)
        finally:
            self.stopped.set()
            for stop, _ in workers.values():
                stop.set()


def menu(office):
    while True:
        option = input("[WM_W] l=listar, c=cambiar ciudad, s=salir > ").strip().lower()
        if option == "s":
            return
        if option == "l":
            for station, entry, city, report in office.station_rows():
                location = entry.get("location", "ubicación no disponible")
                registered = "registrada" if entry.get("registered") else "sin registro confirmado"
                observed = report and report["observation"]
                sample = f"{observed['temperature']} °C" if observed else "sin observación"
                if observed and (observed["temperature"] < 0 or observed["rain"]):
                    sample += ", ALERTA"
                if report and report["error"]:
                    sample += f", {report['error']}"
                print(f"{station} | {location} | {registered} | {city or 'sin ciudad'} | {sample}", flush=True)
        elif option == "c":
            try:
                station = input("ID de la estación > ").strip().upper()
                office.set_city(station, input("Ciudad meteorológica > "))
            except (OSError, ValueError) as error:
                print(f"[CONFIGURACIÓN] {error}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry-url", default=os.getenv("WM_REGISTRY_URL"))
    parser.add_argument("--api-url", default=os.getenv("WM_API_URL"))
    parser.add_argument("--ca-file", default=os.getenv("WM_CA_FILE"))
    parser.add_argument("--key-file", default=os.getenv("WM_OPENWEATHER_KEY_FILE"))
    parser.add_argument("--cities-file", default=os.getenv("WM_CITIES_FILE"))
    parser.add_argument("--simulate", metavar="URL", help="Endpoint local con formato OpenWeather")
    parser.add_argument("--timeout", type=float, default=2.5, help="Tiempo máximo de espera de red")
    parser.add_argument("--no-menu", action="store_true")
    options = parser.parse_args()
    if not options.simulate and not options.key_file:
        parser.error("Indique el archivo de la clave OpenWeather (--key-file)")
    if not 0 < options.timeout < POLL_SECONDS:
        parser.error("El timeout debe ser positivo e inferior a cuatro segundos")
    try:
        local_client = JsonClient(options.timeout, options.ca_file)
        provider_client = local_client if options.simulate else JsonClient(options.timeout)
        provider = OpenWeather(provider_client, options.key_file, options.simulate)
        registry = Registry(local_client, options.registry_url)
        api = CentralApi(local_client, options.api_url)
        filename = options.cities_file or state_dir() / "weather_cities.json"
        office = WeatherOffice(provider, registry, api, filename)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(f"[WM_W] Fuente: {'SIMULADA' if options.simulate else 'OpenWeather'}", flush=True)
    try:
        if options.no_menu:
            office.run()
        else:
            worker = threading.Thread(target=office.run, daemon=True)
            worker.start()
            menu(office)
    except (EOFError, KeyboardInterrupt):
        pass
    finally:
        office.stopped.set()


if __name__ == "__main__":
    main()
