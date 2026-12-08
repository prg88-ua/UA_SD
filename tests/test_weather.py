"""WM_W con proveedor local y contratos HTTP/TLS de ensayo."""

import ipaddress
import json
import secrets
import ssl
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from WM_W.WM_W import CentralApi, JsonClient, OpenWeather, Registry, ServiceError, WeatherOffice
from WM_W.fixture import FixtureHandler


def start_server(test, handler, context=None):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    if context is not None:
        server.socket = context.wrap_socket(server.socket, server_side=True)
    worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    worker.start()
    test.addCleanup(server.server_close)
    test.addCleanup(server.shutdown)
    return server, f"{'https' if context else 'http'}://127.0.0.1:{server.server_port}"


def certificate_files(directory):
    def name(common_name):
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])

    def builder(subject, issuer, key):
        now = datetime.now(timezone.utc)
        # Python 3.13+ verifica en modo estricto: la CA necesita SKI y el
        # certificado del servidor el AKI que apunta a ella.
        return (
            x509.CertificateBuilder().subject_name(subject).issuer_name(issuer)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(hours=1))
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
        )

    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = name("CA efímera WM_W")
    ca = (
        builder(ca_name, ca_name, ca_key)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    leaf_key = ec.generate_private_key(ec.SECP256R1())
    leaf = (
        builder(name("127.0.0.1"), ca_name, leaf_key)
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), False)
        .sign(ca_key, hashes.SHA256())
    )
    ca_file = directory / "ca.pem"
    ca_file.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    cert_file = directory / "server.pem"
    cert_file.write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    key_file = directory / "server.key"
    key_file.write_bytes(leaf_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ))
    return ca_file, cert_file, key_file


class WeatherTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def office(self, provider=None, registry=None, api=None, *, clock=time.time):
        return WeatherOffice(
            provider or SimpleNamespace(source="simulated"), registry, api,
            self.directory / "cities.json", clock=clock,
        )

    def test_openweather_fixture_uses_metric_parser_and_sanitizes_errors(self):
        _, url = start_server(self, FixtureHandler)
        provider = OpenWeather(JsonClient(0.2), simulated_url=url + "/data/2.5/weather")
        for city, values in {"Helada": (-1, False), "Cero": (0, False), "Lluvia": (12, True), "Seco": (12, False)}.items():
            with self.subTest(city=city):
                sampled_at, data, error = provider.sample(city)
                self.assertIsNone(error)
                self.assertEqual((data["temperature"], data["rain"]), values)
                self.assertLessEqual(data["observed_at"], sampled_at)
        cases = {"401": "HTTP_401", "429": "HTTP_429", "Error": "HTTP_503", "Inválida": "HTTP_404", "Timeout": "TIMEOUT"}
        for city, expected in cases.items():
            with self.subTest(city=city):
                _, data, error = provider.sample(city)
                self.assertIsNone(data)
                self.assertEqual(error, expected)

    def test_normal_mode_uses_real_https_endpoint_and_private_key_file(self):
        private_key = secrets.token_urlsafe(24)
        key_file = self.directory / "openweather.key"
        key_file.write_text(private_key, encoding="utf-8")
        client = Mock()
        client.request.return_value = {"main": {"temp": 0}, "weather": [{"id": 800, "main": "Clear"}]}
        provider = OpenWeather(client, key_file)
        _, observed, error = provider.sample("Alicante,ES")
        endpoint = urlsplit(client.request.call_args.args[0])
        self.assertEqual(provider.source, "openweather")
        self.assertEqual((endpoint.scheme, endpoint.hostname), ("https", "api.openweathermap.org"))
        self.assertEqual(endpoint.path, "/data/2.5/weather")
        self.assertEqual(parse_qs(endpoint.query), {
            "q": ["Alicante,ES"], "appid": [private_key], "units": ["metric"],
        })
        self.assertIsNone(error)
        self.assertEqual((observed["temperature"], observed["rain"]), (0, False))

    def test_shared_city_is_sampled_once_at_four_second_cadence(self):
        provider = SimpleNamespace(source="simulated", sample=Mock(return_value=(2, None, "HTTP_401")))
        office = self.office(provider, clock=lambda: 1)
        office.set_city("WS-01", "Lluvia")
        office.set_city("WS-02", "LLUVIA")
        stop = threading.Event()

        def finish_after_first_wait(seconds):
            self.assertAlmostEqual(seconds, 3.75)
            stop.set()

        with patch("WM_W.WM_W.time.monotonic", side_effect=[5, 5.25]):
            with patch.object(stop, "wait", side_effect=finish_after_first_wait) as wait:
                office.city_loop("lluvia", stop)
                self.assertEqual(wait.call_count, 1)
        provider.sample.assert_called_once_with("Lluvia")
        self.assertEqual(office.latest("WS-01")["error"], "HTTP_401")
        self.assertEqual(office.latest("WS-02")["error"], "HTTP_401")

    def test_city_change_ignores_late_response_and_persists_configuration(self):
        office = self.office(clock=lambda: 0.5)
        office.set_city("WS-01", "Lluvia")
        office.set_city("WS-02", "LLUVIA")
        original_targets = office.targets_for("lluvia")
        self.assertEqual(len(original_targets), 2)

        office.set_city("WS-01", "Cero")
        office.set_city("WS-01", "Lluvia")
        rain = {"observed_at": 1.0, "temperature": 12, "rain": True}
        office.record(original_targets, 1.0, rain, None)
        self.assertIsNone(office.latest("WS-01")["observation"])
        self.assertEqual(office.latest("WS-02")["observation"], rain)

        office.record(office.targets_for("lluvia"), 2.0, None, "HTTP_429")
        self.assertEqual(office.latest("WS-02")["observation"], rain)
        self.assertEqual(office.latest("WS-02")["error"], "HTTP_429")
        office.set_city("WS-02", "Seco")
        office.record(office.targets_for("seco"), 3.0, None, "TIMEOUT")
        self.assertIsNone(office.latest("WS-02")["observation"])
        self.assertEqual(self.office().cities, {"WS-01": "Lluvia", "WS-02": "Seco"})

    def test_retries_only_the_latest_report_after_api_recovers(self):
        class GateApi:
            def __init__(self):
                self.attempted = threading.Event()
                self.available = threading.Event()
                self.delivered = threading.Event()
                self.accepted = []

            def publish(self, station, report):
                if not self.available.is_set():
                    self.attempted.set()
                    raise ServiceError("CONNECTION_ERROR")
                self.accepted.append(report)
                self.delivered.set()

        api = GateApi()
        office = self.office(api=api, clock=lambda: 0.5)
        office.set_city("WS-01", "Lluvia")
        rain = {"observed_at": 1.0, "temperature": 12, "rain": True}
        office.record(office.targets_for("lluvia"), 1.0, rain, None)
        stop = threading.Event()
        self.addCleanup(stop.set)
        worker = threading.Thread(target=office.publisher_loop, args=("WS-01", stop), daemon=True)
        worker.start()
        self.assertTrue(api.attempted.wait(2))
        office.set_city("WS-01", "Cero")
        clear = {"observed_at": 2.0, "temperature": 0, "rain": False}
        office.record(office.targets_for("cero"), 2.0, clear, None)
        api.available.set()
        self.assertTrue(api.delivered.wait(3))
        self.assertEqual(api.accepted, [office.latest("WS-01")])
        self.assertEqual(api.accepted[0]["observation"], clear)
        stop.set()
        worker.join(1)

    def test_two_cities_publish_in_parallel_to_tls_with_verified_ca(self):
        _, provider_url = start_server(self, FixtureHandler)
        ca_file, cert_file, key_file = certificate_files(self.directory)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert_file, key_file)
        seen = {}
        quick_received = threading.Event()
        slow_received = threading.Event()
        token = secrets.token_urlsafe(24)

        class ApiHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def reply(self, body, status=200):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path != "/stations":
                    self.reply({"error": "path"}, 404)
                    return
                self.reply([
                    {"id": "WS-01", "location": "Ubicación A", "registered": True},
                    {"id": "WS-02", "location": "Ubicación B", "registered": True},
                ])

            def do_PUT(self):
                if self.headers.get("Authorization") != f"Bearer {token}":
                    self.reply({"error": "authentication"}, 401)
                    return
                station = self.path.rsplit("/", 1)[-1]
                report = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                seen[station] = report
                self.reply({"ok": True})
                if station == "WS-01" and report["error"] == "TIMEOUT":
                    slow_received.set()
                elif station == "WS-02" and report["observation"]:
                    quick_received.set()

        _, api_url = start_server(self, ApiHandler, context)
        with self.assertRaisesRegex(ServiceError, "TLS_ERROR"):
            Registry(JsonClient(0.5), api_url).stations()
        token_file = self.directory / "weather.token"
        token_file.write_text(token, encoding="utf-8")
        provider = OpenWeather(JsonClient(2.5), simulated_url=provider_url + "/data/2.5/weather")
        client = JsonClient(1, ca_file)
        registry = Registry(client, api_url)
        office = self.office(provider, registry, CentralApi(client, api_url, token_file))
        office.set_city("WS-01", "Timeout")
        office.set_city("WS-02", "Lluvia")
        self.assertEqual(registry.stations()["WS-01"]["location"], "Ubicación A")
        self.addCleanup(office.stopped.set)
        worker = threading.Thread(target=office.run, daemon=True)
        worker.start()
        self.assertTrue(quick_received.wait(2))
        self.assertFalse(slow_received.is_set())
        self.assertEqual(seen["WS-02"]["source"], "simulated")
        self.assertEqual(seen["WS-02"]["observation"]["temperature"], 12)
        self.assertTrue(seen["WS-02"]["observation"]["rain"])
        self.assertTrue(slow_received.wait(4))
        self.assertIsNone(seen["WS-01"]["observation"])
        office.stopped.set()
        worker.join(1)


if __name__ == "__main__":
    unittest.main()
