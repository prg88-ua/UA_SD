"""API REST pública (HTTP). Solo este proceso conoce el secreto de la interfaz interna.

API_Central es la fachada que consumen el Front (navegadores) y WM_W. La guía
exige que el Front obtenga toda la información a través de ella y que WM_W
notifique el clima por ella; no exige cifrado ni credenciales en este tramo
(el canal seguro obligatorio es WS↔Registry y la autenticación WS↔Central).
Por eso la API se sirve en HTTP simple y sin tokens de cliente.

Lo que sí se mantiene es el secreto INTERNO: Central solo atiende su API
interna (puerto 5001, red privada de Docker) si la petición trae ese secreto,
de modo que el único camino desde fuera hacia Central es este proceso, que
valida rutas y añade la IP real del cliente para la auditoría.
"""
import os
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from flask import Flask, Response, jsonify, request

from wm_security import NoRedirect, secret_file, station_id


def create_app(upstream, internal_token, cors_origins, opener=None):
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024
    opener = opener or build_opener(ProxyHandler({}), NoRedirect())
    public_reads = {"stations", "operators", "irrigations", "history", "weather", "logs", "events"}

    @app.after_request
    def headers(response):
        response.headers["Cache-Control"] = "no-store"
        # CORS: el Front se sirve en otro puerto (otro «origen» para el
        # navegador). Solo los orígenes de WM_FRONT_ORIGINS pueden leer la API
        # desde un navegador; curl, Postman y WM_W no se ven afectados.
        origin = request.headers.get("Origin")
        if origin in cors_origins:
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, OPTIONS"
            response.headers["Access-Control-Allow-Headers"] = "Content-Type"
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
        # Órdenes del panel (regar, bloquear, activar, revocar) y alta de
        # operarios. Se valida el formato aquí y Central decide si procede.
        if station is not None and (not (station == "ALL" or station_id(station))
                                    or action not in ("start", "block", "activate", "revoke")):
            return jsonify(error="ACCION_INVALIDA"), 400
        return forward("/api/catalog" if station is None else f"/api/stations/{station}/{action}")

    @app.put("/api/weather/<station>")
    def weather(station):
        # WM_W notifica aquí el clima y las alertas de cada estación.
        if not station_id(station):
            return jsonify(error="ESTACION_INVALIDA"), 400
        return forward(f"/api/weather/{station}")

    return app


def main():
    from werkzeug.serving import make_server  # servidor con un hilo por petición

    internal = secret_file(os.environ["WM_INTERNAL_TOKEN_FILE"])
    if len(internal) < 32:
        raise ValueError("Configura un secreto interno fuerte para API_Central")
    origins = {value.strip() for value in os.getenv("WM_FRONT_ORIGINS", "").split(",") if value.strip()}
    app = create_app(os.getenv("WM_CENTRAL_INTERNAL_URL", "http://central:5001"), internal, origins)
    port = int(os.getenv("WM_API_PORT", "5443"))
    server = make_server("0.0.0.0", port, app, threaded=True)
    print(f" * API_Central en HTTP 0.0.0.0:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
