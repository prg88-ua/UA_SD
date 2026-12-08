"""Regresión de litros, fuga, duplicación e historial previo."""
import json
import os
import queue
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from WM_Central import database
from WM_Central.WM_Central import Central
from WM_FO.WM_FO import ResponseInbox
from WM_Registry.__main__ import create_app
from WM_WS.WM_WS_E.WM_WS_E import Valve


class Release1Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        db = patch.object(database, "DB_NAME", str(Path(self.tmp.name) / "central.db"))
        db.start()
        self.addCleanup(db.stop)
        env = patch.dict(os.environ, {"WM_STATE_DIR": self.tmp.name})
        env.start()
        self.addCleanup(env.stop)

    def test_run_duplicate_and_leak(self):
        database.init_db()
        central = Central()
        central.ready.set()
        with create_app({"WS-01": "instalacion-de-prueba"}).test_client() as registry:
            response = registry.post("/stations", json={"id": "WS-01", "location": "Parque Central"},
                                     headers={"Authorization": "Bearer instalacion-de-prueba"})
        self.assertEqual(response.status_code, 201)
        auth, _ = central.authenticate({"type": "AUTH", "ws": "WS-01", "token": response.json["token"]},
                                       None, "127.0.0.1")
        self.assertEqual(auth["type"], "AUTH_OK")
        ws = central.stations["WS-01"]
        import time
        ws.update(live=True, health="OK", seen=time.monotonic())
        events = queue.Queue()
        link, fault = threading.Event(), threading.Event()
        link.set()
        valve = Valve("WS-01", events, fault, link)

        def run(request_id, leak=False):
            request = dict(type="REQUEST", id=request_id, ws="WS-01",
                           operator="FO-01", duration=3 if leak else 1)
            record = SimpleNamespace(topic="fo_requests", partition=0,
                                     offset=0 if not leak else 1,
                                     value=json.dumps(request).encode())
            central.process_record(record)
            with database.connection() as conn:
                row = conn.execute(
                    "SELECT payload FROM central_outbox WHERE topic='ws_orders' ORDER BY id DESC"
                ).fetchone()
            order = json.loads(row["payload"])
            valve.start(order)
            started = events.get(timeout=2)
            central.handle_event(started)
            if leak:
                telemetry = events.get(timeout=2)
                central.handle_event(telemetry)
                fault.set()
                valve.close("FUGA")
            valve.worker.join(3)
            while not events.empty():
                end = events.get_nowait()
                central.handle_event(end)
            self.assertEqual(end["type"], "END")
            central.handle_event(end)
            central.handle_request(request)
            return end

        good = run("r1-completo")
        leak = run("r1-fuga", leak=True)
        self.assertEqual((good["volume"], good["reason"]), (0.25, "COMPLETADO"))
        self.assertEqual(leak["reason"], "FUGA")
        self.assertGreaterEqual(leak["volume"], 0.25)
        self.assertLess(leak["volume"], 0.75)
        registration = central.registration("WS-01")
        health = lambda state: central.health_response("WS-01", registration["key_version"],
                                                       registration["token_hash"], state, 1)
        self.assertFalse(health("OK")["accepting_orders"])
        health("KO")
        self.assertTrue(health("OK")["accepting_orders"])
        with database.connection() as conn:
            rows = conn.execute("SELECT request_id,total_volume FROM irrigation_history ORDER BY id").fetchall()
        self.assertEqual([tuple(row) for row in rows],
                         [("r1-completo", 0.25), ("r1-fuga", leak["volume"])])
        print(f"Referencia: r1-completo=0.25 L, r1-fuga={leak['volume']} L; {len(rows)} filas")

    def test_previous_schema_retains_history(self):
        with database.connection() as conn:
            conn.executescript("""
                CREATE TABLE irrigation_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, ws_id TEXT, operator_id TEXT,
                    start_time TEXT, end_time TEXT, total_volume REAL
                );
                INSERT INTO irrigation_history VALUES
                    (19,'WS-01','FO-01','2026-09-10','2026-09-10',2.75);
            """)
        database.init_db()
        database.init_db()
        with database.connection() as conn:
            row = conn.execute("SELECT id,ws_id,operator_id,total_volume,request_id FROM irrigation_history").fetchone()
        self.assertEqual(tuple(row), (19, "WS-01", "FO-01", 2.75, None))

    def test_old_active_preserves_last_measure_without_duplicate_start(self):
        database.init_db()
        run = dict(type="REQUEST", id="activo-r1", operator="FO-01", ws="WS-01", duration=8,
                   started=True, volume=0.5, elapsed=2, start_time="2026-09-10")
        with database.connection() as conn:
            conn.execute("INSERT INTO requests VALUES ('activo-r1','ACTIVE',?)", (json.dumps(run),))
            conn.execute("UPDATE watering_stations SET last_request_id='activo-r1' WHERE id='WS-01'")
            conn.execute("INSERT INTO central_outbox(topic,payload) VALUES ('ws_orders',?)",
                         (json.dumps(dict(run, type="START")),))
        central = Central()
        stage, saved = central.load_request("activo-r1")
        self.assertEqual(stage, "PROVISIONAL")
        self.assertEqual(saved["volume"], 0.5)
        self.assertIsNone(central.protect_order(dict(run, type="START")))
        with database.connection() as conn:
            row = conn.execute("SELECT request_id,total_volume FROM irrigation_history").fetchone()
        self.assertEqual(tuple(row), ("activo-r1", 0.5))

    def test_operator_inbox_filters_by_operator_and_request(self):
        foreign = dict(type="END", id="a", operator="FO-02", volume=12)
        later = dict(type="END", id="b", operator="FO-01", volume=0.50)
        own = dict(type="END", id="a", operator="FO-01", volume=0.25)
        inbox = ResponseInbox(None, "FO-01")
        with patch("WM_FO.WM_FO.messages", return_value=iter([foreign, later, own])):
            self.assertEqual(next(inbox.wait("a", 1)), own)
            self.assertEqual(next(inbox.wait("b", 1)), later)
