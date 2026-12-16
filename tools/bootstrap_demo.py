"""Crea fuera del contexto Docker material efímero para todo el simulacro.

Genera una CA propia, un certificado de servidor para los dos servicios que
usan TLS (WM_Central en el socket 6000 y WM_Registry en HTTPS), el secreto
interno entre API_Central y Central, y un secreto de instalación por WS.

Ejemplo para la nube (la IP o DNS de AWS debe ir en --name para que los clientes
puedan verificar el nombre del servidor):

    python tools/bootstrap_demo.py C:/ruta/privada --name 54.12.34.56 --days 120
"""
import argparse
import ipaddress
import json
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

# Antes los certificados duraban 7 días: si se generaban una semana antes de la
# corrección, TLS dejaba de funcionar justo el día del examen. Ahora la validez
# es configurable y por defecto cubre todo el cuatrimestre.
DEFAULT_DAYS = 120
# Diez secretos de instalación permiten añadir WS en caliente durante la
# corrección (WS-04, WS-05...) sin volver a generar nada en la nube.
DEFAULT_STATIONS = [f"WS-{number:02d}" for number in range(1, 11)]


def write(path, data):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
        stream.write(data)


def subject(name):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])


def key_usage(*, signer):
    """KeyUsage obligatorio en modo estricto (Python 3.13+ / OpenSSL X509_STRICT)."""
    return x509.KeyUsage(
        digital_signature=not signer, content_commitment=False, key_encipherment=False,
        data_encipherment=False, key_agreement=False, key_cert_sign=signer, crl_sign=signer,
        encipher_only=False, decipher_only=False,
    )


def certificate(who, issuer, key, now, days):
    # El identificador de clave del sujeto (SKI) permite encadenar el certificado
    # con su emisor; Python 3.13+ rechaza cadenas sin SKI/AKI («Missing Authority
    # Key Identifier»), por eso se añade en todos los certificados.
    return (x509.CertificateBuilder().subject_name(who).issuer_name(issuer)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(days=days))
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False))


def san(value):
    try:
        return x509.IPAddress(ipaddress.ip_address(value))
    except ValueError:
        return x509.DNSName(value)


def bootstrap(folder, names, stations, days=DEFAULT_DAYS):
    folder = Path(folder)
    folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    now = datetime.now(timezone.utc)
    authority = subject("WM CA efimera")
    root = ec.generate_private_key(ec.SECP256R1())
    ca = (certificate(authority, authority, root, now, days)
          .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
          .add_extension(key_usage(signer=True), critical=True)
          .sign(root, hashes.SHA256()))
    write(folder / "ca.crt", ca.public_bytes(serialization.Encoding.PEM))
    # AKI de los certificados de servicio: «quién me firmó» = SKI de la CA.
    issuer_id = x509.AuthorityKeyIdentifier.from_issuer_public_key(root.public_key())
    for role in ("central", "registry"):
        key = ec.generate_private_key(ec.SECP256R1())
        cert = (certificate(subject(role), authority, key, now, days)
                .add_extension(issuer_id, critical=False)
                .add_extension(key_usage(signer=False), critical=True)
                .add_extension(x509.SubjectAlternativeName([san(x) for x in sorted(set(names) | {role})]),
                               critical=False)
                .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
                .sign(root, hashes.SHA256()))
        write(folder / f"{role}.crt", cert.public_bytes(serialization.Encoding.PEM))
        write(folder / f"{role}.key", key.private_bytes(serialization.Encoding.PEM,
              serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    for role in ("internal",):
        write(folder / f"{role}.token", secrets.token_urlsafe(32).encode())
    enrollments = {}
    for ws in stations:
        enrollments[ws] = secrets.token_urlsafe(32)
        write(folder / f"{ws}.token", enrollments[ws].encode())
    write(folder / "registry-enrollments.json", json.dumps(enrollments).encode())


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("directory", type=Path, help="Directorio nuevo y privado fuera del repositorio")
    parser.add_argument("--name", action="append", default=[],
                        help="IP o DNS extra para los certificados (p. ej. la IP pública de AWS)")
    parser.add_argument("--station", action="append", default=[],
                        help="ID de WS con secreto de instalación (por defecto WS-01 a WS-10)")
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS,
                        help=f"Días de validez de los certificados (por defecto {DEFAULT_DAYS})")
    args = parser.parse_args()
    if not 1 <= args.days <= 825:
        parser.error("La validez debe estar entre 1 y 825 días")
    names = ["localhost", "127.0.0.1", "host.docker.internal", *args.name]
    stations = args.station or DEFAULT_STATIONS
    if len(set(stations)) != len(stations) or any(
        not re.fullmatch(r"WS-[0-9]{2,6}", ws) or int(ws[3:]) < 1 for ws in stations
    ):
        parser.error("IDs de estación inválidos o repetidos")
    bootstrap(args.directory, names, stations, args.days)
    expires = datetime.now(timezone.utc) + timedelta(days=args.days)
    print("CA, certificados y credenciales creados; su contenido permanece en ficheros privados.")
    print(f"Certificados válidos hasta {expires:%Y-%m-%d} (UTC) para: {', '.join(names)}")
    print(f"Secretos de instalación para: {', '.join(stations)}")


if __name__ == "__main__":
    main()
