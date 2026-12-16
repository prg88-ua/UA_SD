"""TLS, sobres autenticados y secretos privados de Water Management."""
import base64
import binascii
import hashlib
import hmac
import itertools
import json
import os
import re
import secrets
import ssl
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF


class SecurityError(ValueError):
    pass


class NoRedirect(HTTPRedirectHandler):
    """Las credenciales se envían únicamente al destino configurado."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def load_ws_key(path):
    data = read_private(path)
    key, version = _decode(data["key"]), data["version"]
    if len(key) != 32 or type(version) is not int or version < 1:
        raise SecurityError("Archivo de clave inválido")
    return version, key


def json_bytes(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode()


def new_token():
    return secrets.token_urlsafe(32)


def token_digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def valid_token(token, digest):
    return (isinstance(token, str) and 1 <= len(token) <= 256 and bool(digest)
            and hmac.compare_digest(token_digest(token), digest))


def matches(value, expected):
    return bool(expected) and isinstance(value, str) and hmac.compare_digest(
        value.encode(), expected.encode())


def bearer(headers):
    value = headers.get("Authorization", "")
    return value[7:] if value.startswith("Bearer ") else ""


def secret_file(path):
    return Path(path).read_text(encoding="utf-8").strip() if path else ""


def station_id(value):
    return (isinstance(value, str) and bool(re.fullmatch(r"WS-[0-9]{2,6}", value))
            and int(value[3:]) > 0)


def tls_client(ca=None):
    context = ssl.create_default_context(cafile=ca or None)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


def tls_server(cert, key):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key)
    return context


def serve_tls(server, context, handshake_timeout=5, idle_timeout=30):
    """Sirve HTTPS haciendo el saludo TLS en el hilo propio de cada conexión.

    Lo habitual (``ssl_context=`` en Flask o envolver ``server.socket``) cifra el
    socket que ESCUCHA, y entonces el saludo TLS ocurre dentro de ``accept()``,
    en el único hilo que acepta conexiones y sin tiempo límite. Un cliente que
    abre TCP y no habla (una preconexión del navegador, un escáner de puertos)
    deja a todos los demás esperando: el panel ve timeouts y pasa a amarillo.

    Aquí ``accept()`` solo acepta. El saludo se hace en el hilo de la conexión y
    con tiempo límite, así un cliente lento o mudo solo se bloquea a sí mismo.
    ``server`` es cualquier servidor de ``socketserver`` con hilos (el de
    Werkzeug o ``ThreadingHTTPServer``) creado SIN TLS.
    """
    plain_finish = server.finish_request

    def finish_request(request, client_address):
        request.settimeout(handshake_timeout)
        try:
            connection = context.wrap_socket(request, server_side=True)
        except (OSError, ValueError):
            # Saludo fallido, abandonado o que no es TLS: solo cae esta conexión.
            return
        try:
            # Una conexión keep-alive inactiva libera su hilo pasado este tiempo.
            connection.settimeout(idle_timeout)
            plain_finish(connection, client_address)
        finally:
            connection.close()

    # socketserver llama a self.finish_request desde el hilo de cada conexión;
    # el atributo de instancia sustituye al método solo en este servidor.
    server.finish_request = finish_request
    server.serve_forever()


def serve_flask_tls(app, host, port, context):
    """Arranca una app Flask en HTTPS con ``serve_tls`` (ver arriba)."""
    from werkzeug.serving import make_server  # import local: solo lo usan los servidores HTTP

    server = make_server(host, port, app, threaded=True)
    # Sin pasar ssl_context a make_server (cifraría el socket que escucha), pero
    # con el atributo puesto para que Werkzeug marque las peticiones como https.
    server.ssl_context = context
    print(f" * HTTPS en {host}:{port} (saludo TLS por conexión)", flush=True)
    try:
        serve_tls(server, context)
    except KeyboardInterrupt:
        pass


def https_url(value):
    parsed = urlsplit(value)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Se requiere una dirección HTTPS sin credenciales en la URL")
    return value.rstrip("/")


def private_json(path, data):
    """Publica de forma atómica un fichero privado incluso con lectores vivos."""
    path = Path(path)
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".wm-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(json_bytes(data))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def read_private(path):
    return json.loads(Path(path).read_bytes())


def ws_key_file(station, directory=None):
    if not station_id(station):
        raise SecurityError("Identidad de estación inválida")
    return Path(directory or os.getenv("WM_WS_KEYS_DIR", ".wm_state/keys")) / f"{station}.json"


def _b64(value):
    return base64.urlsafe_b64encode(value).decode("ascii")


def _decode(value):
    return base64.b64decode(value, altchars=b"-_", validate=True)


def _header(station, version, context, stream, seq):
    return json_bytes(["WM-R2", station, version, context, stream, seq])


def _cipher(key, station, version, context, stream):
    # Cada arranque y cada dirección obtienen una subclave independiente.
    # El contador de 96 bits nunca vuelve a empezar bajo esa misma subclave.
    return AESGCM(HKDF(algorithm=hashes.SHA256(), length=32, salt=_decode(stream),
                       info=_header(station, version, context, stream, 0)).derive(key))


class CipherWriter:
    def __init__(self):
        self.stream = _b64(secrets.token_bytes(32))
        self.sequence = itertools.count(1)
        self.lock = threading.Lock()

    def seal(self, station, version, key, context, message):
        with self.lock:
            seq = next(self.sequence)
        aad = _header(station, version, context, self.stream, seq)
        encrypted = _cipher(key, station, version, context, self.stream).encrypt(
            seq.to_bytes(12, "big"), json_bytes(message), aad)
        return dict(wm=2, ws=station, version=version, stream=self.stream, seq=seq,
                    ciphertext=_b64(encrypted))


def open_envelope(envelope, station, version, key, context):
    try:
        if (envelope["wm"] != 2 or envelope["ws"] != station
                or type(envelope["version"]) is not int or envelope["version"] != version):
            raise SecurityError("Versión o destino inválido")
        stream, seq = envelope["stream"], envelope["seq"]
        if len(stream) != 44 or len(_decode(stream)) != 32:
            raise SecurityError("Flujo inválido")
        if type(seq) is not int or not 1 <= seq < 2**96:
            raise SecurityError("Secuencia inválida")
        aad = _header(station, version, context, stream, seq)
        payload = _cipher(key, station, version, context, stream).decrypt(
            seq.to_bytes(12, "big"), _decode(envelope["ciphertext"]), aad)
        message = json.loads(payload)
        if not isinstance(message, dict):
            raise SecurityError("Contenido inválido")
        return message
    except (InvalidTag, binascii.Error, KeyError, TypeError, ValueError, UnicodeError) as error:
        raise SecurityError("Mensaje WS no autenticado") from error


def engine_proof(key, context, fields):
    """Prueba de posesión para el enlace local sin transmitir la clave."""
    return hmac.new(key, json_bytes(["WM-R2/local", context, *fields]), "sha256").hexdigest()
