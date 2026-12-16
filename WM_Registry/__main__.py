"""Registry HTTPS. La credencial de instalación pertenece a un único ID."""
import json
import os
import time

from flask import Flask, jsonify, request

from WM_Central.database import audit, connection, init_db
from wm_common import field
from wm_security import (bearer, matches, new_token, secret_file, serve_flask_tls, station_id,
                         tls_server, token_digest)


def create_app(enrollments, ttl=86400):
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 8192
    if not 1 <= ttl <= 30 * 86400:
        raise ValueError("WM_TOKEN_TTL debe estar entre 1 y 2592000 segundos")

    def authorized(identity, action):
        try:
            configured = enrollments() if callable(enrollments) else enrollments
        except (OSError, ValueError):
            audit("REGISTRY", request.remote_addr, action, "ERROR", "Fichero de instalación no disponible",
                  "ERROR")
            return False
        if station_id(identity) and matches(bearer(request.headers), configured.get(identity)):
            return True
        audit(identity if station_id(identity) else "desconocido", request.remote_addr,
              action, "DENEGADA", "Credencial de instalación inválida", "WARNING")
        return False

    def issue(conn, identity):
        # Registry entrega el token una única vez. Solo guarda su resumen.
        token = new_token()
        expires = time.time() + ttl
        conn.execute("UPDATE station_registrations SET token_hash=?, token_expires_at=? WHERE ws_id=?",
                     (token_digest(token), expires, identity))
        response = jsonify(id=identity, token=token, token_expires_at=expires)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/health")
    def health():
        return jsonify(ok=True)

    @app.get("/stations")
    def stations():
        with connection() as conn:
            rows = conn.execute("""
                SELECT w.id,w.location,COALESCE(r.registered,0) AS registered
                FROM watering_stations w LEFT JOIN station_registrations r ON r.ws_id=w.id
                ORDER BY w.id
            """).fetchall()
        return jsonify([dict(row) | {"registered": bool(row["registered"])} for row in rows])

    @app.post("/stations")
    def register():
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify(error="CUERPO_INVALIDO"), 400
        identity, location = body.get("id"), body.get("location")
        if not station_id(identity) or not field(location) or len(location) > 100:
            return jsonify(error="IDENTIDAD_O_UBICACION_INVALIDA"), 400
        if not authorized(identity, "REGISTRY_ALTA"):
            return jsonify(error="NO_AUTORIZADA"), 401
        with connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT registered FROM station_registrations WHERE ws_id=?",
                               (identity,)).fetchone()
            if row and row["registered"]:
                audit(identity, request.remote_addr, "REGISTRY_ALTA", "CONFLICTO", "Alta duplicada",
                      "WARNING")
                return jsonify(error="YA_REGISTRADA"), 409
            conn.execute("""
                INSERT INTO watering_stations(id,location) VALUES (?,?)
                ON CONFLICT(id) DO UPDATE SET location=excluded.location
            """, (identity, location.strip()))
            conn.execute("""
                INSERT INTO station_registrations(ws_id,registered) VALUES (?,1)
                ON CONFLICT(ws_id) DO UPDATE SET registered=1
            """, (identity,))
            response = issue(conn, identity)
            audit(identity, request.remote_addr, "REGISTRY_ALTA", "OK", "Token inicial emitido")
        return response, 201

    @app.post("/stations/<identity>/token")
    def rotate(identity):
        if not authorized(identity, "REGISTRY_RENOVACION"):
            return jsonify(error="NO_AUTORIZADA"), 401
        with connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT registered FROM station_registrations WHERE ws_id=?",
                               (identity,)).fetchone()
            if not row or not row["registered"]:
                audit(identity, request.remote_addr, "REGISTRY_RENOVACION", "NO_REGISTRADA")
                return jsonify(error="NO_REGISTRADA"), 404
            response = issue(conn, identity)
            audit(identity, request.remote_addr, "REGISTRY_RENOVACION", "OK", "Token sustituido")
        return response

    @app.delete("/stations/<identity>")
    def unregister(identity):
        if not authorized(identity, "REGISTRY_BAJA"):
            return jsonify(error="NO_AUTORIZADA"), 401
        with connection() as conn:
            changed = conn.execute("""
                UPDATE station_registrations
                SET registered=0,token_hash=NULL,token_expires_at=NULL,session_key=NULL
                WHERE ws_id=? AND registered=1
            """, (identity,)).rowcount
            audit(identity, request.remote_addr, "REGISTRY_BAJA", "OK" if changed else "YA_INACTIVA",
                  "Registro y clave invalidados")
        return "", 204

    return app


def load_enrollments(path):
    enrollments = json.loads(secret_file(path))
    if (not isinstance(enrollments, dict) or not enrollments
            or any(not station_id(ws) or not isinstance(secret, str) or len(secret) < 32
                   for ws, secret in enrollments.items())
            or len(set(enrollments.values())) != len(enrollments)):
        raise ValueError("Se necesita un secreto de instalación fuerte y distinto por WS")
    return enrollments


def main():
    path = os.environ["WM_REGISTRY_ENROLLMENTS_FILE"]
    load_enrollments(path)
    context = tls_server(os.environ["WM_REGISTRY_CERT_FILE"], os.environ["WM_REGISTRY_KEY_FILE"])
    init_db(seed_demo=False)
    app = create_app(lambda: load_enrollments(path), int(os.getenv("WM_TOKEN_TTL", "86400")))
    # Saludo TLS por conexión: un cliente mudo no deja sin Registry a las WS.
    serve_flask_tls(app, "0.0.0.0", int(os.getenv("WM_REGISTRY_PORT", "5444")), context)


if __name__ == "__main__":
    main()
