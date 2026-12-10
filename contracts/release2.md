# Contrato de Water Management Release 2

WM_Registry se sirve en HTTPS: los clientes verifican el nombre del servidor y una CA de confianza, y el secreto de instalación de cada WS viaja en `Authorization: Bearer VALOR_PRIVADO`. API_Central y el Front se sirven en HTTP y no piden credenciales al cliente. Kafka se publica en la IP de la instancia (puerto 9092).

## Registry

| Método y ruta | Cuerpo | Autorización y respuesta |
| --- | --- | --- |
| `GET /stations` | — | Pública. `200` con `[{id, location, registered}]`. |
| `POST /stations` | `{"id":"WS-01","location":"Jardín norte"}` | Secreto de instalación de WS-01. `201` con `{id, token, token_expires_at}`, `400` entrada inválida, `401` secreto ausente/incorrecto, `409` alta duplicada. |
| `POST /stations/WS-01/token` | — | Secreto de instalación de WS-01. `200` con token nuevo, `401` rechazado, `404` sin alta. |
| `DELETE /stations/WS-01` | — | Secreto de instalación de WS-01. `204` idempotente, `401` rechazado. |
| `GET /health` | — | Pública. `200` si Registry responde. |

El secreto de instalación asocia de antemano el cliente con su ID y permite renovar aun si caduca el token. El token sirve para autenticarse ante Central. Al renovar, el resumen anterior se sustituye. La baja inhabilita el token y retira la clave. Registry almacena el resumen y la fecha UTC de caducidad Unix.

## API_Central

| Método y ruta | Cuerpo | Autorización y respuesta |
| --- | --- | --- |
| `GET /health` | — | Pública. `200` con `{kafka:bool}` si Central responde. |
| `GET /api/stations` | — | Pública. `200` con ubicación, registro, vigencia de token, versión, bloqueo (`blocked`), estado y su motivo legible (`status_detail`), error de cifrado (`security_error` y `security_message`), clima (`weather.error` y `weather.error_message`), operario, caudal y litros. |
| `GET /api/operators`, `/api/irrigations`, `/api/history`, `/api/weather` | — | Públicas. `200` con listas de operarios, riegos actuales, hasta 200 riegos finales y clima por WS. |
| `GET /api/logs?after=0`, `/api/events?after=0` | — | Pública. `200` con las últimas entradas y cursor persistente, `400` cursor inválido. |
| `POST /api/catalog` | `{"operators":[{"id":"FO-01","name":"Operario 1"}],"stations":[{"id":"WS-01","location":"Jardín norte"}]}` | Sin credencial. `200` y recuentos, `400` lote inválido. El catálogo no da un alta de seguridad. |
| `POST /api/stations/WS-01/start` | `{"duration":10}` | Sin credencial. `200` orden evaluada, `400` duración inválida, `404` sin WS. El efecto se consulta como riego/evento. |
| `POST /api/stations/WS-01/{block,activate,revoke}` | `{}` | Sin credencial. `200` operación, `400` acción inválida, `404` sin WS, `409` revocación sin registro. `ALL` admite bloqueo, activación e inicio. |
| `PUT /api/weather/WS-01` | Informe meteorológico | Sin credencial. `200` aplicado o repetido, `400` datos inválidos, `404` sin WS, `409` superado por otro informe. |

La API devuelve `503` si no puede contactar con Central. El API interno 5001 solo acepta peticiones con el secreto interno que conoce API_Central y usa la IP del cliente aportada por API_Central. La API pública ignora cabeceras de origen aportadas por el cliente. El Front público consulta estos recursos y conserva en memoria el último resultado cuando el API no responde.

Informe meteorológico de ejemplo. `sampled_at` y `observed_at` son segundos Unix y deben calcularse al ejecutar la consulta.

```json
{
  "city": "Lluvia",
  "source": "simulated",
  "sampled_at": 1796065200,
  "observation": {"observed_at": 1796065200, "temperature": 12, "rain": true},
  "error": null
}
```

En un error, `observation` puede ser nula o la última observación válida de la ciudad actual. Central conserva la alerta si no recibe datos válidos nuevos. El estado meteorológico queda antiguo tras 12 segundos sin un informe. Cambiar a una ciudad cuyo proveedor falla conserva la decisión previa y el panel puede atribuir la última medida a su ciudad original.

Para ejecutar los ejemplos (Registry por HTTPS con la CA, API_Central por HTTP), usa `python tools/simulacro.py --private RUTA --step registry` o `--step weather`. Los comandos leen la CA y las credenciales desde sus ficheros, comparan los códigos y omiten los secretos de la salida.

## Sockets y Kafka

- Antes de autenticarse, Monitor abre TLS y envía un JSON con `type=AUTH`, `ws`, `token` y `reauth`. En el éxito recibe `AUTH_OK` con `version`, `key` y `channel` por TLS. En el rechazo obtiene `DENIED`. Un latido por segundo lleva `HEALTH`, `seq` y `state` (OK, KO, KEY_ERROR) cifrados. Central responde con `HEALTH_OK` ligado a ese latido o `DISABLED`.
- Los topics `ws_orders` y `ws_events` llevan `{wm,ws,version,stream,seq,ciphertext}`. `ws` permite filtrar el destino. AES-256-GCM vincula ID, versión, contexto, flujo y secuencia como datos autenticados. HKDF deriva una subclave por dirección, sesión de socket o flujo aleatorio de cada emisor. El nonce es un contador de 96 bits dentro de cada subclave. Un emisor que reinicia deriva una subclave nueva; la colisión del identificador aleatorio de 256 bits es criptográficamente despreciable.
- En `ws_orders` viajan START, STOP, WEATHER_HOLD y END_ACK. En `ws_events` viajan MANUAL_REQUEST, STARTED, TELEMETRY y END. El Engine verifica que START coincide con el permiso efímero transmitido por la ruta Monitor y que el ID no consta en su diario. WEATHER_HOLD cambia el permiso de nuevos arranques y deja terminar la válvula en curso. STOP actúa de inmediato sobre el mismo ID.
- La pareja Monitor–Engine usa una conexión privada y pruebas HMAC ligadas al desafío y al latido. Así Monitor detecta que la copia efectiva del Engine es distinta aun cuando Engine no pueda descifrar Kafka. Monitor traslada el fallo y la recuperación a Central por el canal seguro.
- FO conserva `fo_requests` y `fo_responses` sin cambiar el protocolo de resultados. `DENIED` mantiene el código en `reason` y añade `detail`, el texto legible (p. ej. «WS-01 no disponible. WS fuera de servicio: alerta meteorológica (helada o lluvia).»). La procedencia enviada por el FO es declarada. Kafka no autentica la IP de origen del operario. Central rechaza eventos WS en esos topics y descarta las órdenes pendientes antiguas que carecen de versión de clave.
- El efecto Kafka y su offset se confirman juntos en SQLite. El ACK de broker permite retirar el registro de la outbox de Central. El ACK de aplicación END_ACK permite marcar como entregado el END del diario del Engine. Un END repetido reutiliza el mismo ID, y un END recuperado puede corregir el volumen provisional de ese ID.

## Menús y mensajes visibles

- Monitor: `a` alta, `b` baja, `n` renovar token, `t` autenticación explícita (nuevas claves tras una revocación), `e` estado, `s` salir. Con `--register`, si la WS ya estaba dada de alta reutiliza su token vigente o lo renueva. Cuando Central responde `TOKEN_CADUCADO`, el Monitor pide otro token a Registry por HTTPS (como máximo un intento cada 30 s).
- Engine: `k` avería, `r` reparar, `m` riego manual, `p` parar, `c` cambiar la clave solo en el Engine (simula claves distintas en un extremo), `v` volver a la clave correcta, `s` salir.
- Los códigos de este contrato no cambian. Los textos legibles se redactan en `wm_messages.py` y conservan el código entre paréntesis, p. ej. «Imposible conectar con WS-01. Mensajes no comprensibles (CLAVE_ENGINE_INCORRECTA)…» o «Imposible acceder al clima. Conexión con OpenWeather no disponible (CONNECTION_ERROR).».
