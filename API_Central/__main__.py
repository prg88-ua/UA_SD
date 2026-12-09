"""API HTTPS pública. Solo este proceso conoce el secreto de la interfaz interna."""
import os
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from flask import Flask, Response, jsonify, request

from wm_security import (NoRedirect, bearer, matches, secret_file, serve_flask_tls, station_id,
                         tls_server)


def create_app(upstream, internal_token, admin_token, weather_token, cors_origins, opener=None):
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024
    opener = opener or build_opener(ProxyHandler({}), NoRedirect())
    public_reads = {"stations", "operators", "irrigations", "history", "weather", "logs", "events"}

    @app.after_request
    def headers(response):
        response.headers["Cache-Control"] = "no-store"
        origin = request.headers.get("Origin")
        if origin in cors_origins:
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, OPTIONS"
            response.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type"
        response.headers.add("Vary", "Origin")
        return response

    def forward(path):
        metadata = {"Authorization": f"Bearer {internal_token}",
                    # El API aporta su peer HTTP. Se ignoran cabeceras enviadas por el cliente.
                    "X-WM-Origin": request.remote_addr or "desconocido"}
        if request.content_type:
            metadata["Content-Type"] = request.content_type
        query = request.query_string.decode("ascii", "ignore")
        target = f"{upstream.rstrip('/')}{path}" + (f"?{query}" if query else "")
        try:
            req = Request(target, data=request.get_data() or None, headers=metadata, method=request.method)
            with opener.open(req, timeout=3) as reply:
                return Response(reply.read(), status=reply.status, mimetype="application/json")
        except HTTPError as error:
            with error:
                return Response(error.read(), status=error.code, mimetype="application/json")
        except (URLError, OSError):
            return jsonify(error="CENTRAL_NO_DISPONIBLE"), 503

    @app.get("/health")
    def health():
        return forward("/health")

    @app.get("/api/<name>")
    def read(name):
        if name not in public_reads:
            return jsonify(error="RECURSO_NO_EXISTE"), 404
        return forward(f"/api/{name}")

    @app.post("/api/catalog")
    @app.post("/api/stations/<station>/<action>")
    def admin(station=None, action=None):
        if not matches(bearer(request.headers), admin_token):
            return jsonify(error="NO_AUTORIZADO"), 401
        if station is not None and (not (station == "ALL" or station_id(station))
                                    or action not in ("start", "block", "activate", "revoke")):
            return jsonify(error="ACCION_INVALIDA"), 400
        return forward("/api/catalog" if station is None else f"/api/stations/{station}/{action}")

    @app.put("/api/weather/<station>")
    def weather(station):
        if not matches(bearer(request.headers), weather_token):
            return jsonify(error="NO_AUTORIZADO"), 401
        if not station_id(station):
            return jsonify(error="ESTACION_INVALIDA"), 400
        return forward(f"/api/weather/{station}")

    return app


def main():
    internal, admin, weather = [secret_file(os.environ[key]) for key in
                                ("WM_INTERNAL_TOKEN_FILE", "WM_ADMIN_TOKEN_FILE", "WM_WEATHER_TOKEN_FILE")]
    if min(map(len, (internal, admin, weather))) < 32 or len({internal, admin, weather}) != 3:
        raise ValueError("Configura tres secretos fuertes e independientes para API_Central")
    context = tls_server(os.environ["WM_API_CERT_FILE"], os.environ["WM_API_KEY_FILE"])
    origins = {value.strip() for value in os.getenv("WM_FRONT_ORIGINS", "").split(",") if value.strip()}
    app = create_app(os.getenv("WM_CENTRAL_INTERNAL_URL", "http://central:5001"),
                     internal, admin, weather, origins)
    # No app.run(ssl_context=...): un cliente que no completa el saludo TLS
    # bloquearía la API para todos (ver wm_security.serve_tls).
    serve_flask_tls(app, "0.0.0.0", int(os.getenv("WM_API_PORT", "5443")), context)


if __name__ == "__main__":
    main()
