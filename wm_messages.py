"""Textos legibles para los códigos que viajan entre módulos.

Por la red (Kafka, sockets y API) siguen viajando CÓDIGOS estables
(ESTACION_NO_DISPONIBLE, HTTP_429, CLAVE_ENGINE_INCORRECTA...): con ellos
deciden los programas y los comprueban las pruebas. Lo que lee una persona en
una terminal o en el Front se redacta aquí, en un único sitio, para que
Central, Front, WM_W y FO describan el mismo fallo con las mismas palabras.

Guía de corrección («errores visibles»): cada texto conserva el código entre
paréntesis, así se entiende el fallo y a la vez se puede buscar en el código.
No tiene dependencias: lo importan módulos que se ejecutan en PCs distintos.
"""

STATUS_LABELS = {
    "AVAILABLE": "Disponible",
    "WATERING": "Regando",
    "LEAK": "Avería o fuga",
    "OUT_OF_SERVICE": "Fuera de servicio",
    "OFFLINE": "Desconectada",
}

# Comunicación cifrada Central <-> WS (Kafka y latidos). Guía: «Imposible
# conectar con WS X. Mensajes no comprensibles.»
SECURITY_ERRORS = {
    "CLAVE_ENGINE_INCORRECTA": "la clave del Engine no coincide con la de Central",
    "MENSAJE_WS_NO_AUTENTICADO": "Central no puede descifrar sus mensajes (clave distinta o mensaje alterado)",
}

# Por qué Central rechaza una autenticación del Monitor por el socket TLS.
AUTH_DENIALS = {
    "NO_REGISTRADA": "la WS no está dada de alta en WM_Registry",
    "TOKEN_INVALIDO": "token incorrecto o de otra WS",
    "TOKEN_CADUCADO": "token caducado; el Monitor debe renovarlo en WM_Registry",
    "REAUTENTICACION_REQUERIDA": "clave revocada; falta la autenticación explícita desde el menú del Monitor",
    "SESION_DUPLICADA": "ya hay una sesión abierta para esta WS",
}

# Respuesta DENIED que reciben los FO. {ws} es la estación pedida.
REQUEST_DENIALS = {
    "OPERARIO_NO_REGISTRADO": "Operario no registrado en WM_Central",
    "PETICION_INVALIDA": "Petición con formato no válido",
    "ID_PETICION_REUTILIZADO": "El ID de la petición ya se usó para otra orden",
    "DURACION_INVALIDA": "La duración debe ser un entero entre 1 y 3600 segundos",
    "CENTRAL_NO_DISPONIBLE": "WM_Central está recuperando su estado; inténtalo en unos segundos",
    "ESTACION_NO_EXISTE": "La estación {ws} no existe en el sistema",
    "ESTACION_NO_DISPONIBLE": "{ws} no disponible. WS fuera de servicio",
}

# Fallos de una petición HTTPS que WM_W clasifica con un código saneado
# (la URL de OpenWeather lleva la API_KEY: nunca se muestra el error crudo).
_SERVICE_ERRORS = {
    "CONNECTION_ERROR": "Conexión con {service} no disponible",
    "TIMEOUT": "{service} no responde a tiempo",
    "TLS_ERROR": "No se puede verificar el certificado de {service}",
    "RESPONSE_INVALID": "{service} ha enviado una respuesta no válida",
    "RESPONSE_TOO_LARGE": "{service} ha enviado una respuesta demasiado grande",
    "CREDENTIAL_UNAVAILABLE": "Falta la credencial de {service} o no se puede leer",
    "HTTP_401": "{service} rechaza la credencial",
    "HTTP_403": "{service} rechaza la credencial",
}


def label(status):
    return STATUS_LABELS.get(status, status or "—")


def _sentence(text):
    return text[:1].upper() + text[1:]


def service_error(service, code):
    """«Conexión con API_Central no disponible (CONNECTION_ERROR).»"""
    text = _SERVICE_ERRORS.get(code)
    if text is None:
        text = ("{service} responde con el error HTTP " + code[5:]
                if code.startswith("HTTP_") else "Error de comunicación con {service}")
    return _sentence(text.format(service=service)) + f" ({code})."


def weather_error(code, source="openweather"):
    """Fallo del proveedor del clima, igual en Central, Front y WM_W.

    Guía: «Imposible acceder al clima. Conexión con OpenWeather no disponible.»
    """
    if not code:
        return None
    if code == "AWAITING_CITY_SAMPLE":
        return "Ciudad cambiada en WM_W: esperando su primera consulta (AWAITING_CITY_SAMPLE)."
    simulated = source == "simulated"
    provider = "el simulador meteorológico" if simulated else "OpenWeather"
    specific = {
        "HTTP_401": f"{provider} rechaza la API_KEY",
        "HTTP_404": f"{provider} no encuentra la ciudad",
        "HTTP_429": f"límite de consultas {'del simulador' if simulated else 'de OpenWeather'} superado",
        "CREDENTIAL_UNAVAILABLE": "falta la API_KEY de OpenWeather o no se puede leer",
    }
    if code in specific:
        return f"Imposible acceder al clima. {_sentence(specific[code])} ({code})."
    return "Imposible acceder al clima. " + service_error(provider, code)


def station_unreachable(station, code):
    """«Imposible conectar con WS-01. Mensajes no comprensibles (...)»."""
    detail = SECURITY_ERRORS.get(code, "clave o cifrado incorrectos")
    return f"Imposible conectar con {station}. Mensajes no comprensibles ({code}): {detail}."


def auth_denied(station, code):
    detail = AUTH_DENIALS.get(code, "credenciales no válidas")
    return f"Autenticación de {station} denegada ({code}): {detail}."


def request_denied(code, station=None):
    """«WS-01 no disponible. WS fuera de servicio (ESTACION_NO_DISPONIBLE).»"""
    text = REQUEST_DENIALS.get(code, "Solicitud denegada").format(ws=station or "La WS")
    return f"{text} ({code})."
