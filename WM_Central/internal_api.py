"""Interfaz privada para API_Central. El núcleo sigue siendo dueño del estado."""
import os

from flask import Flask, jsonify, request

from WM_Central.database import connection
from wm_security import bearer, matches, secret_file


def create_app(central, token=None):
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024
    expected = token if token is not None else secret_file(os.environ["WM_INTERNAL_TOKEN_FILE"])
    if not expected:
        raise ValueError("Se necesita el secreto de API interna")

    @app.before_request
    def authorize():
        if not matches(bearer(request.headers), expected):
            return jsonify(error="NO_AUTORIZADO"), 401

    @app.get("/health")
    def health():
        return jsonify(kafka=central.ready.is_set())

    @app.get("/api/stations")
    def stations():
        return jsonify(central.snapshot())

    @app.get("/api/operators")
    def operators():
        with connection() as conn:
            return jsonify([dict(row) for row in conn.execute("SELECT id,name FROM operators ORDER BY id")])

    @app.get("/api/irrigations")
    def irrigations():
        with central.lock:
            fields = ("id", "ws", "operator", "started", "elapsed", "volume", "duration", "start_time")
            return jsonify([{key: run.get(key) for key in fields} for run in central.active.values()])

    @app.get("/api/history")
    def history():
        with connection() as conn:
            rows = conn.execute("SELECT * FROM irrigation_history ORDER BY id DESC LIMIT 200")
            return jsonify([dict(row) for row in rows])

    @app.get("/api/weather")
    def weather():
        return jsonify([{"id": ws["id"], "weather": ws["weather"]} for ws in central.snapshot()])

    @app.get("/api/logs")
    @app.get("/api/events")
    def logs():
        try:
            after = int(request.args.get("after", "0"))
            if after < 0:
                raise ValueError
        except ValueError:
            return jsonify(error="CURSOR_INVALIDO"), 400
        return jsonify(central.logs.read(after, request.args.get("session")))

    def origin():
        return request.headers.get("X-WM-Origin") or request.remote_addr

    @app.post("/api/catalog")
    def catalog():
        try:
            result = central.register_catalog(request.get_json(silent=True))
            counts = result["created"]
            central.log(f"Catálogo: {counts['operators']} FO y {counts['stations']} WS nuevos",
                        actor="PANEL", origin=origin(), action="CATALOGO")
            return jsonify(result)
        except ValueError as error:
            return jsonify(error=str(error)), 400

    @app.post("/api/stations/<station>/<action>")
    def order(station, action):
        body = request.get_json(silent=True)
        if body is None and not request.data:
            body = {}
        if not isinstance(body, dict):
            return jsonify(error="CUERPO_INVALIDO"), 400
        result, status = central.admin(action, station, body.get("duration", 10), origin=origin())
        return jsonify(result), status

    @app.put("/api/weather/<station>")
    def publish_weather(station):
        result, status = central.put_weather(station, request.get_json(silent=True), origin())
        return jsonify(result), status

    return app
