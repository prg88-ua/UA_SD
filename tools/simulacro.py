"""Comprobaciones reproducibles sobre un Compose de ensayo y dos parejas WS.

El cliente prueba Kafka real desde Windows y usa HTTPS con la CA de ensayo.
Las credenciales se leen en memoria y solo se imprimen códigos y resultados.
"""
import argparse
import json
import re
import socket
import subprocess
import sys
import time
import uuid
from collections import defaultdict, deque
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPSHandler, ProxyHandler, Request, build_opener
from kafka.errors import KafkaError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from wm_common import LineReader, messages, open_bus, publish, send_line
from wm_security import NoRedirect, tls_client


class Lab:
    def __init__(self, args):
        self.args = args
        self.private = args.private
        self.context = tls_client(str(self.private / "ca.crt"))
        self.http = build_opener(ProxyHandler({}), NoRedirect(), HTTPSHandler(context=self.context))
        self.producer, self.consumer = open_bus(args.broker, ("fo_responses",), startup_timeout=35)
        self.inbox = defaultdict(deque)

    def call(self, service, path, method="GET", body=None, token=None, status=200):
        port = self.args.api if service == "api" else self.args.registry
        req = Request(f"https://127.0.0.1:{port}{path}", method=method,
                      data=json.dumps(body).encode() if body is not None else None,
                      headers={"Content-Type": "application/json"})
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            response = self.http.open(req, timeout=5)
        except HTTPError as error:
            response = error
        with response:
            value = response.read()
            if response.code != status:
                details = json.loads(value).get("error") if value and response.headers.get_content_type() == "application/json" else None
                raise AssertionError(f"{method} {path}: HTTP {response.code}, se esperaba {status}. {details}")
            return json.loads(value) if value else None

    def token(self, role):
        return (self.private / f"{role}.token").read_text().strip()

    def stations(self):
        return {s["id"]: s for s in self.call("api", "/api/stations")}

    def wait(self, check, timeout=20):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = check()
            if value:
                return value
            time.sleep(0.25)
        raise AssertionError("El estado esperado no llegó a tiempo")

    def post_order(self, station="WS-01", operator="FO-01", duration=1, identity=None):
        order = dict(type="REQUEST", id=identity or uuid.uuid4().hex, ws=station,
                     operator=operator, duration=duration, origin="127.0.0.1")
        deadline = time.monotonic() + 25
        while True:
            try:
                publish(self.producer, "fo_requests", order)
                break
            except KafkaError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.5)
        return order

    def result(self, order, kinds=("END", "DENIED"), timeout=25):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            inbox = self.inbox[order["id"]]
            while inbox:
                record = inbox.popleft()
                if record.get("type") in kinds:
                    assert record.get("operator") == order["operator"], "El resultado debe conservar su FO"
                    return record
            for record in messages(self.consumer):
                self.inbox[record["id"]].append(record)
        raise AssertionError(f"Sin {kinds} para {order['ws']} ({order['id']})")

    def completed(self, station="WS-01", operator="FO-01", duration=1):
        order = self.post_order(station, operator, duration)
        result = self.result(order)
        assert result["type"] == "END" and result["reason"] == "COMPLETADO", result
        assert result["volume"] == duration * 0.25, result
        print(f"{station} {operator} ID {order['id']}: {result['volume']:.2f} L", flush=True)
        return order

    def action(self, station, action):
        return self.call("api", f"/api/stations/{station}/{action}", "POST", {}, self.token("admin"))

    def catalog(self):
        operators = [{"id": f"FO-0{i}", "name": f"Operario de ensayo {i}"} for i in range(1, 4)]
        return self.call("api", "/api/catalog", "POST", {"operators": operators}, self.token("admin"))

    def observation(self, city, temperature, rain, *, error=None):
        stamp = time.time()
        obs = None if temperature is None else dict(observed_at=stamp, temperature=temperature, rain=rain)
        body = dict(city=city, source="simulated", sampled_at=stamp, observation=obs, error=error)
        return self.call("api", "/api/weather/WS-01", "PUT", body, self.token("weather"))

    def authenticate(self, station, token):
        with socket.create_connection(("127.0.0.1", self.args.central), timeout=5) as raw:
            with self.context.wrap_socket(raw, server_hostname="localhost") as sock:
                send_line(sock, json.dumps(dict(type="AUTH", ws=station, token=token, reauth=False)))
                return json.loads(LineReader(sock).read())

    def docker(self, *args):
        return subprocess.run(["docker", *args], check=True, text=True, capture_output=True,
                              timeout=45).stdout.strip()

    def container(self, suffix):
        if not self.args.docker_project:
            raise ValueError("Indique --docker-project para las pruebas de caída")
        name = f"{self.args.docker_project}-{suffix}"
        # Solo contenedores exactos de un proyecto de simulacro.
        actual = self.docker("inspect", "--format", "{{.Name}}", name)
        if actual != "/" + name:
            raise AssertionError(f"Contenedor de simulacro inesperado: {actual}")
        return name


def basic(lab):
    lab.catalog()
    lab.wait(lambda: all(lab.stations().get(f"WS-0{i}", {}).get("status") == "AVAILABLE"
                         for i in (1, 2)))
    first = lab.completed()
    lab.completed("WS-02", "FO-02")
    publish(lab.producer, "fo_requests", first)
    repeat = lab.result(first)
    assert repeat["volume"] == 0.25
    assert sum(row["request_id"] == first["id"] for row in lab.call("api", "/api/history")) == 1
    bad = lab.result(lab.post_order(duration="inválida"))
    assert bad["reason"] == "DURACION_INVALIDA"
    lab.action("WS-01", "block")
    assert lab.result(lab.post_order())["type"] == "DENIED"
    lab.completed("WS-02", "FO-02")
    lab.action("ALL", "block")
    assert lab.result(lab.post_order("WS-02", "FO-02"))["type"] == "DENIED"
    lab.action("ALL", "activate")
    print("Básico: duplicado con una fila, duración inválida y bloqueos individual/global", flush=True)


def registry(lab):
    station = {"id": "WS-03", "location": "Estación externa de ensayo"}
    lab.call("api", "/api/catalog", "POST", {"stations": [station]}, lab.token("admin"))
    assert lab.authenticate(station["id"], "inventado")["error"] == "NO_REGISTRADA"
    lab.call("registry", "/stations", "POST", station, status=401)
    lab.call("registry", "/stations", "POST", station, lab.token("WS-02"), status=401)
    registration = lab.call("registry", "/stations", "POST", station, lab.token("WS-03"), status=201)
    lab.call("registry", "/stations", "POST", station, lab.token("WS-03"), status=409)
    assert lab.authenticate("WS-01", registration["token"])["error"] == "TOKEN_INVALIDO"
    renewed = lab.call("registry", "/stations/WS-03/token", "POST", token=lab.token("WS-03"))
    assert lab.authenticate("WS-03", registration["token"])["error"] == "TOKEN_INVALIDO"
    assert lab.authenticate("WS-03", renewed["token"])["type"] == "AUTH_OK"
    lab.call("registry", "/stations/WS-03", "DELETE", token=lab.token("WS-03"), status=204)
    assert lab.authenticate("WS-03", renewed["token"])["error"] == "NO_REGISTRADA"
    lab.call("api", "/api/stations/WS-01/revoke", "POST", {}, status=401)
    print("Registry: alta y baja HTTPS, credenciales erróneas y ajenas, catálogo y renovación", flush=True)


def weather(lab):
    lab.observation("Cero", 0, False)
    assert not lab.stations()["WS-01"]["weather"]["alert"]
    order = lab.post_order(duration=8)
    lab.result(order, ("ACK",))
    lab.observation("Helada", -1, False)
    assert lab.stations()["WS-01"]["status"] == "WATERING"
    assert lab.result(lab.post_order(operator="FO-02"))["type"] == "DENIED"
    end = lab.result(order)
    assert end["reason"] == "COMPLETADO" and end["volume"] == 2.0, end
    assert lab.stations()["WS-01"]["status"] == "OUT_OF_SERVICE"
    lab.observation("Timeout", None, None, error="TIMEOUT")
    assert lab.stations()["WS-01"]["weather"]["alert"]
    lab.observation("Lluvia", 12, True)
    assert lab.stations()["WS-01"]["weather"]["alert"]
    lab.action("WS-01", "block")
    lab.observation("Seco", 12, False)
    assert lab.stations()["WS-01"]["status"] == "OUT_OF_SERVICE"
    lab.action("WS-01", "activate")
    lab.completed()
    print("Clima: alerta diferida con 2,00 L, error conservó el bloqueo y cancelación selectiva", flush=True)


def weather_live(lab):
    ws = "WS-03"
    lab.wait(lambda: lab.stations().get(ws, {}).get("weather", {}).get("city") == "Seco")
    order = lab.post_order(ws, "FO-03", 25)
    lab.result(order, ("ACK",))
    print("WM_W_LISTO: cambie WS-03 a Lluvia durante el riego", flush=True)
    lab.wait(lambda: lab.stations()[ws]["weather"].get("rain") is True, 18)
    assert lab.stations()[ws]["status"] == "WATERING"
    assert lab.result(lab.post_order(ws, "FO-02"))["type"] == "DENIED"
    result = lab.result(order, timeout=30)
    assert result["volume"] == 6.25 and result["reason"] == "COMPLETADO", result
    print("WM_W_ERROR: cambie WS-03 a 429 para ensayar el fallo de proveedor", flush=True)
    lab.wait(lambda: lab.stations()[ws]["weather"].get("error") == "HTTP_429", 20)
    assert lab.stations()[ws]["status"] == "OUT_OF_SERVICE"
    print("WM_W_RECUPERAR: vuelva a Seco", flush=True)
    lab.wait(lambda: lab.stations()[ws]["status"] == "AVAILABLE", 20)
    lab.completed(ws, "FO-03")
    print("WM_W real con proveedor local: cambio en caliente, 6,25 L, 429 y recuperación", flush=True)


def leak_live(lab):
    order = lab.post_order(duration=20)
    lab.result(order, ("UPDATE",))
    print("ENGINE_FUGA: pulse k en la consola del Engine de WS-01", flush=True)
    result = lab.result(order)
    if not result["final"]:
        result = lab.result(order)
    assert result["reason"] == "FUGA" and 0.25 <= result["volume"] < 5.0, result
    lab.wait(lambda: lab.stations()["WS-01"]["status"] == "LEAK")
    assert lab.result(lab.post_order())["type"] == "DENIED"
    print(f"ENGINE_REPARAR: fuga con {result['volume']:.2f} L; pulse r en Engine", flush=True)
    lab.wait(lambda: lab.stations()["WS-01"]["status"] == "AVAILABLE")
    lab.completed()
    history = lab.call("api", "/api/history")
    assert sum(row["request_id"] == order["id"] for row in history) == 1
    print("Fuga y reparación reales con un único END por ID", flush=True)


def mismatch(lab):
    central = lab.container("central-1")
    monitor = lab.container("monitor-ws-01")
    engine = lab.container("engine-ws-01")
    proof = lab.docker("exec", central, "python", "-c",
                       "import sqlite3; c=sqlite3.connect('/data/water_management.db'); "
                       "keys=c.execute(\"select session_key from station_registrations "
                       "where ws_id in ('WS-01','WS-02')\").fetchall(); "
                       "print(len(keys)==2 and all(r[0] for r in keys) and keys[0]!=keys[1])")
    assert proof == "True", "Las claves efectivas deben ser distintas"
    setup = ("from pathlib import Path; from wm_security import private_json,read_private; "
             "import base64,secrets; p=Path('/keys/WS-01.json'); b=p.with_suffix('.bak'); "
             "assert not b.exists(); d=read_private(p); private_json(b,d); "
             "private_json(p,dict(d,key=base64.b64encode(secrets.token_bytes(32)).decode()))")
    restore = ("from pathlib import Path; import os; p=Path('/keys/WS-01.json'); "
               "b=p.with_suffix('.bak'); b.exists() and os.replace(b,p)")
    try:
        # Monitor conserva su clave en RAM. Alteramos solo el fichero leído
        # por Engine; el escenario no cambia el token, la sesión ni la versión.
        lab.docker("exec", monitor, "python", "-c", setup)
        lab.wait(lambda: lab.stations()["WS-01"]["security_error"] == "CLAVE_ENGINE_INCORRECTA")
        assert "no comprensibles" in lab.docker("logs", "--tail", "20", engine)
        assert lab.result(lab.post_order())["type"] == "DENIED"
        lab.completed("WS-02", "FO-02")
    finally:
        lab.docker("exec", monitor, "python", "-c", restore)
    lab.wait(lambda: lab.stations()["WS-01"]["status"] == "AVAILABLE")
    lab.completed()
    print("Las claves son distintas. Fallo de Engine aislado y recuperado sin rotar la clave", flush=True)

    writer, listener = open_bus(lab.args.broker, ("ws_orders", "ws_events"), {},
                                startup_timeout=20)
    samples = []
    try:
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and {t for t, _ in samples} != {"ws_orders", "ws_events"}:
            for batch in listener.poll(timeout_ms=300).values():
                for record in batch:
                    wire = json.loads(record.value)
                    assert set(wire) == {"wm", "ws", "version", "stream", "seq", "ciphertext"}
                    samples.append((record.topic, wire["ws"]))
    finally:
        listener.close()
        writer.close()
    assert {t for t, _ in samples} == {"ws_orders", "ws_events"}
    print(f"Kafka real: {len(samples)} sobres WS observados sin tipo, duración ni litros en claro", flush=True)


def revoke(lab):
    former = lab.stations()["WS-01"]["key_version"]
    lab.action("WS-01", "revoke")
    lab.wait(lambda: lab.stations()["WS-01"]["revoked"])
    assert lab.result(lab.post_order())["type"] == "DENIED"
    lab.completed("WS-02", "FO-02")
    time.sleep(3)
    assert lab.stations()["WS-01"]["revoked"]
    print(f"WS-01 v{former} revocada y no recupera automáticamente. WS-02 completó 0,25 L", flush=True)


def reauth(lab):
    station = lab.wait(lambda: lab.stations()["WS-01"]
                       if lab.stations()["WS-01"]["status"] == "AVAILABLE" else None)
    assert station["key_version"] >= 2 and not station["revoked"]
    lab.completed()
    print(f"WS-01 recuperada por reautenticación explícita: v{station['key_version']}", flush=True)


def isolation(lab):
    for suffix in ("front-1", "api_central-1", "registry-1", lab.args.weather_container):
        name = lab.container(suffix)
        lab.docker("stop", "-t", "2", name)
        try:
            if suffix == lab.args.weather_container:
                # El último informe queda viejo aunque WM_W no se esté ejecutando.
                lab.wait(lambda: lab.stations()["WS-02"]["weather"]["stale"], 18)
            lab.completed("WS-02", "FO-02")
            print(f"Riego completado con {suffix} detenido", flush=True)
        finally:
            lab.docker("start", name)
        if suffix == "api_central-1":
            def api_ready():
                try:
                    return lab.call("api", "/health")["kafka"]
                except OSError:
                    return False
            lab.wait(api_ready)


def recovery(lab):
    central = lab.container("central-1")
    engine = lab.container("engine-ws-01")
    monitor = lab.container("monitor-ws-01")
    broker = lab.container("broker-1")
    order = lab.post_order("WS-02", "FO-02", 6)
    lab.result(order, ("ACK",))
    lab.docker("stop", "-t", "0", central)
    try:
        time.sleep(7)
    finally:
        lab.docker("start", central)
    final = lab.result(order, timeout=40)
    assert final["volume"] == 1.5 and final["reason"] == "COMPLETADO", final
    print("Central detenida durante el riego: END recuperado, 1,50 L", flush=True)
    lab.wait(lambda: lab.stations()["WS-01"]["status"] == "AVAILABLE")

    order = lab.post_order(duration=9)
    lab.result(order, ("UPDATE",))
    lab.docker("kill", engine)
    try:
        lab.wait(lambda: lab.stations()["WS-01"]["status"] == "LEAK")
        last = lab.result(order)
        assert not last["final"] and last["volume"] >= 0.25, last
    finally:
        lab.docker("start", engine)
    end = lab.result(order, timeout=35)
    assert end["final"] and end["volume"] >= last["volume"], end
    print(f"Engine detenido abruptamente: última medida {last['volume']:.2f} L y END reconciliado", flush=True)
    lab.wait(lambda: lab.stations()["WS-01"]["status"] == "AVAILABLE")

    order = lab.post_order(duration=9)
    lab.result(order, ("UPDATE",))
    lab.docker("kill", monitor)
    try:
        lab.wait(lambda: lab.stations()["WS-01"]["status"] == "OFFLINE")
        final = lab.result(order)
        if not final["final"]:
            final = lab.result(order)
        assert final["final"] and final["reason"] == "MONITOR_DESCONECTADO", final
        assert lab.result(lab.post_order())["type"] == "DENIED"
        lab.completed("WS-02", "FO-02")
    finally:
        lab.docker("start", monitor)
    lab.wait(lambda: lab.stations()["WS-01"]["status"] == "AVAILABLE")
    print("Monitor detenido: Engine cerró, estación no admitió otro riego, WS-02 continuó", flush=True)

    lab.docker("stop", "-t", "3", broker)
    try:
        lab.wait(lambda: not lab.call("api", "/health")["kafka"], 15)
    finally:
        lab.docker("start", broker)
    lab.wait(lambda: lab.call("api", "/health")["kafka"], 60)
    lab.completed()
    history = lab.call("api", "/api/history")
    assert sum(row["request_id"] == order["id"] for row in history) == 1
    print("Kafka restaurado con volumen conservado; riego nuevo e historial sin duplicar", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--private", required=True, type=Path)
    parser.add_argument("--api", type=int, default=15443)
    parser.add_argument("--registry", type=int, default=15444)
    parser.add_argument("--central", type=int, default=16000)
    parser.add_argument("--broker", default="127.0.0.1:19092")
    parser.add_argument("--step", choices=("all", "basic", "registry", "weather", "weather_live", "leak_live",
                                          "mismatch", "isolation", "recovery", "revoke", "reauth"),
                        default="all")
    parser.add_argument("--docker-project", type=project_name)
    parser.add_argument("--weather-container", choices=("weather", "weather-live"), default="weather")
    args = parser.parse_args()
    lab = Lab(args)
    try:
        for check in (basic, registry, weather, weather_live, leak_live,
                      mismatch, isolation, recovery, revoke, reauth):
            if args.step == check.__name__ or (args.step == "all" and check in (basic, registry, weather)):
                check(lab)
    finally:
        lab.consumer.close()
        lab.producer.close(timeout=3)


def project_name(value):
    if not re.fullmatch(r"wm-r2-[a-z0-9][a-z0-9-]*", value):
        raise argparse.ArgumentTypeError("El proyecto debe comenzar por wm-r2-")
    return value


if __name__ == "__main__":
    main()
