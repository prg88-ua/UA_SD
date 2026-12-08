"""Proveedor local de ensayo con respuestas de OpenWeather controladas por ciudad."""

import argparse
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


CASES = {
    "helada": (-1, False),
    "cero": (0, False),
    "lluvia": (12, True),
    "seco": (12, False),
    "timeout": (12, False),
}


class FixtureHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        # Los clientes deben poder demostrar que el proveedor no registra su query.
        return

    def do_GET(self):
        url = urlsplit(self.path)
        params = parse_qs(url.query)
        city = params.get("q", [""])[0].casefold()
        if url.path != "/data/2.5/weather":
            self.reply(404, {"cod": "404"})
        elif params.get("units") != ["metric"]:
            self.reply(400, {"cod": "400", "message": "units=metric requerido"})
        elif city in ("401", "429", "error"):
            code = 503 if city == "error" else int(city)
            self.reply(code, {"cod": str(code)})
        elif city not in CASES:
            self.reply(404, {"cod": "404", "message": "city not found"})
        else:
            temperature, rain = CASES[city]
            if city == "timeout":
                time.sleep(5)
            response = {
                "main": {"temp": temperature},
                "weather": [{"id": 500 if rain else 800, "main": "Rain" if rain else "Clear"}],
                "dt": int(time.time()),
                "cod": 200,
            }
            if rain:
                response["rain"] = {"1h": 0.6}
            self.reply(200, response)

    def reply(self, status, response):
        data = json.dumps(response).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # El cliente ya ejercitó el timeout y cerró el socket.
            pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8081)
    options = parser.parse_args()
    with ThreadingHTTPServer((options.host, options.port), FixtureHandler) as server:
        host, port = server.server_address
        print(f"[SIMULACIÓN] http://{host}:{port}/data/2.5/weather", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
