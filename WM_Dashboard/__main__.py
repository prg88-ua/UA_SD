"""Servidor del Front. Entrega la interfaz y la URL pública de API_Central.

En el despliegue se sirve en HTTP: el panel solo muestra el estado que publica
API_Central y la guía no exige cifrado en este tramo. Si se indican
--cert-file y --key-file, el mismo servidor puede servir HTTPS.
"""
import argparse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from wm_security import serve_tls, tls_server


ROOT = Path(__file__).resolve().parent
ASSETS = {
    "/": ("index.html", "text/html"),
    "/index.html": ("index.html", "text/html"),
    "/dashboard.css": ("dashboard.css", "text/css"),
    "/dashboard.js": ("dashboard.js", "application/javascript"),
}


def api_origin(url):
    parsed = urlsplit(url)
    if (
        parsed.scheme not in {"http", "https"} or not parsed.hostname
        or parsed.username is not None or parsed.password is not None
        or parsed.path not in ("", "/") or parsed.query or parsed.fragment
    ):
        raise ValueError("WM_PUBLIC_API_URL debe ser un origen HTTP(S) sin ruta ni credenciales")
    if not all(char.isascii() and (char.isalnum() or char in "-.[]:") for char in parsed.netloc):
        raise ValueError("Nombre de host inválido en WM_PUBLIC_API_URL")
    if parsed.port == 0:
        raise ValueError("Puerto inválido en WM_PUBLIC_API_URL")
    return f"{parsed.scheme}://{parsed.netloc}"


def front_handler(api_url):
    origin = api_origin(api_url)
    runtime_config = f"window.WM_PUBLIC_API_URL = {json.dumps(origin)};\n".encode()

    class FrontHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.serve_resource()

        def do_HEAD(self):
            self.serve_resource(send_body=False)

        def serve_resource(self, send_body=True):
            path = urlsplit(self.path).path
            if path == "/config.js":
                body, content_type = runtime_config, "application/javascript"
            elif path in ASSETS:
                resource, content_type = ASSETS[path]
                body = (ROOT / resource).read_bytes()
            else:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", f"{content_type}; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                f"default-src 'none'; script-src 'self'; style-src 'self'; connect-src {origin}; "
                "base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
            )
            self.end_headers()
            if send_body:
                self.wfile.write(body)

    return FrontHandler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", default=os.getenv("WM_FRONT_BIND", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=os.getenv("WM_FRONT_PORT", "5000"))
    parser.add_argument("--api-url", default=os.getenv("WM_PUBLIC_API_URL", "http://localhost:5443"))
    parser.add_argument("--cert-file", default=os.getenv("WM_FRONT_CERT_FILE"))
    parser.add_argument("--key-file", default=os.getenv("WM_FRONT_KEY_FILE"))
    args = parser.parse_args()
    if bool(args.cert_file) != bool(args.key_file):
        parser.error("Indica ambos archivos TLS del Front o deja ambos vacíos")
    try:
        handler = front_handler(args.api_url)
    except ValueError as error:
        parser.error(str(error))
    with ThreadingHTTPServer((args.bind, args.port), handler) as server:
        print(f"[FRONT] Puerto {server.server_port}. API pública {api_origin(args.api_url)}", flush=True)
        try:
            if args.cert_file:
                # No se cifra server.socket: el saludo TLS se haría en accept()
                # y un cliente mudo bloquearía el panel para todos. serve_tls lo
                # hace en el hilo de cada conexión (ver wm_security).
                serve_tls(server, tls_server(args.cert_file, args.key_file))
            else:
                server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
