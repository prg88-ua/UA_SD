import json
import os
import secrets
import socket
import ssl
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tools.bootstrap_demo import bootstrap
from WM_Central import database
from WM_Central.WM_Central import Central
from WM_Registry.__main__ import create_app
from wm_common import LineReader, send_line
from wm_security import CipherWriter, SecurityError, open_envelope, tls_client, tls_server


class StationSecurityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name)
        self.private = path / "private"
        bootstrap(self.private, ["127.0.0.1", "localhost"], ["WS-01", "WS-02"])
        db = patch.object(database, "DB_NAME", str(path / "central.db"))
        db.start()
        self.addCleanup(db.stop)
        database.init_db()
        self.central = Central()
        self.central.ready.set()
        enrollments = json.loads((self.private / "registry-enrollments.json").read_text())
        registry = create_app(enrollments).test_client()
        self.tokens = {}
        for station, token in enrollments.items():
            response = registry.post("/stations", json={"id": station, "location": "Pruebas"},
                                     headers={"Authorization": f"Bearer {token}"})
            self.assertEqual(response.status_code, 201)
            self.tokens[station] = response.json["token"]
        self.server_context = tls_server(str(self.private / "central.crt"), str(self.private / "central.key"))

    def tls(self, payload, ca=True, hostname="localhost"):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()

            def serve():
                conn, _ = listener.accept()
                self.central.client(conn, self.server_context)

            server = threading.Thread(target=serve)
            server.start()
            self.addCleanup(server.join, 3)
            trust = tls_client(str(self.private / "ca.crt") if ca else None)
            with socket.create_connection(listener.getsockname(), timeout=3) as raw:
                with trust.wrap_socket(raw, server_hostname=hostname) as sock:
                    send_line(sock, json.dumps(payload))
                    return json.loads(LineReader(sock).read())

    def auth(self, station, token, explicit=False):
        return self.tls(dict(type="AUTH", ws=station, token=token, reauth=explicit))

    def test_tls_token_scope_expiration_and_revocation(self):
        token = self.tokens["WS-01"]
        for ca, hostname in ((False, "localhost"), (True, "otro-host")):
            with self.assertRaises(ssl.SSLCertVerificationError):
                self.tls({}, ca=ca, hostname=hostname)
        self.assertEqual(self.auth("WS-01", None)["error"], "TOKEN_INVALIDO")
        self.assertEqual(self.auth("WS-03", token)["error"], "NO_REGISTRADA")
        self.assertEqual(self.auth("WS-02", token)["error"], "TOKEN_INVALIDO")
        first = self.auth("WS-01", token)
        second = self.auth("WS-02", self.tokens["WS-02"])
        self.assertEqual(first["version"], 1)
        self.assertNotEqual(first["key"], second["key"])
        self.assertEqual(self.central.admin("revoke", "WS-01")[1], 200)
        self.assertEqual(self.auth("WS-01", token)["error"], "REAUTENTICACION_REQUERIDA")
        self.assertEqual(self.auth("WS-02", self.tokens["WS-02"])["key"], second["key"])
        renewed = self.auth("WS-01", token, explicit=True)
        self.assertEqual(renewed["version"], 2)
        self.assertNotEqual(renewed["key"], first["key"])
        with database.connection() as conn:
            conn.execute("UPDATE station_registrations SET token_expires_at=? WHERE ws_id='WS-01'",
                         (time.time() - 1,))
        self.assertEqual(self.auth("WS-01", token)["error"], "TOKEN_CADUCADO")
        logs = Central().logs.read()["entries"]
        self.assertTrue(any(row["actor"] == "WS-01" and row["origin"] == "127.0.0.1"
                            and row["action"] == "AUTH" for row in logs))
        self.assertNotIn(token, json.dumps(logs))
        self.assertNotIn(first["key"], json.dumps(logs))

    def test_cipher_scoped_and_plaintext_messages_do_not_act(self):
        key = secrets.token_bytes(32)
        writer = CipherWriter()
        message = {"type": "START", "duration": 12}
        first = writer.seal("WS-01", 1, key, "ws_orders", message)
        second = writer.seal("WS-01", 1, key, "ws_orders", message)
        restarted = CipherWriter().seal("WS-01", 1, key, "ws_orders", message)
        self.assertEqual(len({(v["stream"], v["seq"]) for v in (first, second, restarted)}), 3)
        self.assertNotIn("duration", json.dumps(first))
        self.assertEqual(open_envelope(first, "WS-01", 1, key, "ws_orders"), message)
        for forged, context, use_key in (
            (dict(first, seq=2), "ws_orders", key),
            (first, "ws_events", key),
            (first, "ws_orders", secrets.token_bytes(32)),
        ):
            with self.assertRaises(SecurityError):
                open_envelope(forged, "WS-01", 1, use_key, context)
        self.auth("WS-01", self.tokens["WS-01"])
        clear = dict(type="MANUAL_REQUEST", ws="WS-01", id="supuesta", duration=1, operator="FO-01")
        self.central.process_record(SimpleNamespace(topic="ws_events", partition=0, offset=0,
                                                    value=json.dumps(clear).encode()))
        self.assertIsNone(self.central.load_request("supuesta"))
        self.assertEqual(self.central.offsets()[("ws_events", 0)], 1)
        self.assertIsNone(self.central.protect_order(dict(type="START", ws="WS-01", id="release1")))
