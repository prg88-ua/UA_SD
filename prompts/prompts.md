# Registro de Prompts - WaterManagement

## Registro de Consultas y Diseño de Arquitectura

### 1. Análisis de la Release 2 y evolución desde la Release 1 (`contracts/release2.md`)
* **Contexto:** Comprensión de los nuevos módulos exigidos en la Release 2 (API REST, meteorología y seguridad) y planificación de cómo integrarlos sobre la base existente sin romper la funcionalidad de la Release 1.
* **Prompts:**
  1. > *"nos han pasado ya el enunciado de la release 2 de watermanagement con seguridad, api rest, openweather, registry y front separado. explicame como encajan todos los modulos nuevos con lo que ya teniamos de la release 1 sin tocar codigo todavia"*
  2. > *"como nos repartimos los nuevos modulos (WM_Registry, API_Central, WM_Dashboard, WM_W y el cifrado entre central y ws) para trabajar los dos en paralelo por github sin pisarnos?"*

### 2. Estructura del repositorio y protección de secretos (`.gitignore` / `.env.example`)
* **Contexto:** Organización de las nuevas carpetas del proyecto exigidas por la guía de corrección y configuración para evitar subir claves privadas, certificados generados (`.wm-private/`) o la API key de OpenWeather a GitHub.
* **Prompts:**
  1. > *"en la guia de correccion pone que las claves de cifrado no pueden estar en el codigo y que la api key de openweather se pasa por archivo o menu. como organizamos las carpetas nuevas, `.env.example` y el `.gitignore` para no subir nunca `.wm-private`, las claves privadas, los certificados ni la api key al repo?"*

### 3. Diseño del módulo `WM_Registry` y su API REST (`WM_Registry/__main__.py`)
* **Contexto:** Definición de los endpoints REST para alta (`POST /stations`), consulta (`GET /stations`), renovación de token (`POST /stations/<id>/token`) y baja (`DELETE /stations/<id>`), asegurando autenticación por credencial de instalación (`Bearer`) y consumo desde el Monitor o Postman.
* **Prompts:**
  1. > *"para el modulo `WM_Registry/__main__.py` que endpoints rest tiene mas sentido montar (GET, POST, DELETE) para dar de alta una ws con su id y localizacion, renovar su token, darla de baja y poder probarlo tambien desde postman?"*
  2. > *"si una ws intenta conectarse a central sin haberse dado de alta antes en el registry o con una credencial de instalacion invalida, como verificamos eso con `station_registrations` en sqlite para devolver 401/404 y denegarle el acceso?"*

### 4. Generación de certificados y canal seguro HTTPS/TLS (`tools/bootstrap_demo.py` / `wm_security.py`)
* **Contexto:** Protección del canal de registro (`WM_Registry` en puerto `5444`) y de sockets (`WM_Central` en puerto `6000`) generando la CA y los certificados autofirmados con la librería `cryptography` de Python, haciendo el handshake TLS en el hilo propio de cada conexión (`serve_tls`) y validando la CA en los clientes `urllib.request`.
* **Prompts:**
  1. > *"en vez de pelearnos con openssl en windows, como podemos hacer un script `tools/bootstrap_demo.py` con la libreria `cryptography` de python que genere nuestra CA, los certificados autofirmados (`central.crt`, `registry.crt`) y los secretos iniciales en `.wm-private/`?"*
  2. > *"al conectar por https con `urllib.request` al registry me falla la verificacion del certificado autofirmado. como configuramos `ssl.create_default_context(cafile=...)` y `NoRedirect` en `wm_security.py` para validar nuestra CA y no filtrar nunca el token en redirecciones?"*
  3. > *"si envolvemos directamente el socket de escucha de flask con `ssl_context`, un cliente lento nos bloquea `accept()`. como hacemos `serve_tls` en `wm_security.py` para hacer el `wrap_socket` dentro del hilo de cada peticion con timeout?"*

### 5. Emisión, resumen y caducidad de tokens en `WM_Registry` (`WM_Registry/__main__.py` / `wm_security.py`)
* **Contexto:** Generación de tokens caducables (`secrets.token_urlsafe(32)`) con TTL configurable (`WM_TOKEN_TTL`), almacenando únicamente su hash SHA-256 (`token_digest`) en SQLite y enviando `Cache-Control: no-store`.
* **Prompts:**
  1. > *"para el token caducable que devuelve WM_Registry al monitor, es mejor guardar el token tal cual en sqlite o generar un `secrets.token_urlsafe(32)`, devolverlo una sola vez y guardar solo su hash sha256 con `token_expires_at` para validarlo en central con `hmac.compare_digest`?"*

### 6. Menú interactivo de registro y autenticación en el Monitor (`WM_WS/WM_WS_M/WM_WS_M.py`)
* **Contexto:** Incorporación de un menú en tiempo de ejecución en `WM_WS_M` para gestionar el alta/baja en `WM_Registry`, la autenticación en `WM_Central` y la renovación de claves sin reiniciar el proceso.
* **Prompts:**
  1. > *"en la release 1 el monitor arrancaba y se conectaba directo a central. ahora tiene que tener un menu para registrarse en el registry, darse de baja o volver a autenticarse en central si nos revocan las claves. como metemos ese menu sin bloquear los hilos del heartbeat con el engine y el socket con central?"*

### 7. Autenticación por sockets seguros TLS entre `WM_WS_M` y `WM_Central` (`WM_Central/station_security.py` / `WM_WS_M.py`)
* **Contexto:** Actualización del servidor y cliente de sockets TCP (puerto `6000`) de la Release 1 para envolver las conexiones con TLS 1.2+ y autenticar a cada estación con su token antes de entregarle la clave simétrica.
* **Prompts:**
  1. > *"como envolvemos el servidor de sockets concurrente que ya teniamos en WM_Central (puerto 6000) con el modulo `ssl` de python (`TLSv1_2` minimo) para que el intercambio del token y la clave simetrica con WM_WS_M vaya cifrado?"*
  2. > *"no me modifiques los archivos, solo explicame el flujo paso a paso desde que el monitor manda el token por socket seguro hasta que central (`station_security.py`) lo valida contra sqlite, genera la clave simetrica unica para esa ws y se la devuelve"*

### 8. Selección del algoritmo y cifrado simétrico por estación (`wm_security.py` / `WM_Central.py` / `WM_WS_E.py`)
* **Contexto:** Implementación del cifrado simétrico autenticado único por WS (`AESGCM` de 256 bits) en el módulo compartido `wm_security.py` para los mensajes intercambiados por Kafka y sockets, justificando técnicamente el algoritmo elegido para la memoria.
* **Prompts:**
  1. > *"para el cifrado simetrico entre central y cada ws (por kafka y sockets) que algoritmo nos conviene mas en python: AES-256-GCM o Fernet? dame los pros y contras de cada uno para justificar bien la eleccion en la memoria"*
  2. > *"como organizamos el modulo comun `wm_security.py` con `AESGCM` para cifrar y descifrar los payloads json con una clave de 32 bytes distinta por cada ws, y como le pasa el monitor esa clave al engine sin escribirla en el codigo?"*

### 9. Gestión de errores de descifrado y desincronización de claves (`WM_Central/station_security.py` / `WM_WS_E.py`)
* **Contexto:** Captura controlada de `InvalidTag` cuando la clave simétrica difiere en uno de los extremos (simulación de alteración o MITM), mostrando los avisos exigidos y recuperando la comunicación al restaurar la clave.
* **Prompts:**
  1. > *"en la rubrica pone que si cambiamos la clave simetrica en uno de los extremos tiene que salir un aviso tipo 'Mensajes no comprensibles' en central, dashboard y engine, y recuperarse cuando vuelva a coincidir. como capturamos el `InvalidTag` en AES-GCM para no tirar abajo el consumidor de kafka ni perder el estado?"*

### 10. Revocación y restauración de claves desde Central (`WM_Central/station_security.py` / `API_Central/__main__.py`)
* **Contexto:** Mecanismo administrativo (`POST /api/stations/<station>/revoke`) para invalidar las claves de una WS concreta ante sospecha de vulnerabilidad, pasándola a "Fuera de servicio" hasta que el Monitor complete una nueva autenticación.
* **Prompts:**
  1. > *"como planteamos la opcion de 'restaurar/revocar claves' de una ws concreta desde central (`POST /api/stations/<ws>/revoke`)? la idea es borrarle la clave en central, pasar la ws a fuera de servicio (parando el riego si estaba en curso) y que solo vuelva a funcionar cuando el monitor se autentique otra vez desde su menu"*

### 11. Registro estructurado de auditoría en Central (`WM_Central/database.py` / `WM_Central/logs.py`)
* **Contexto:** Diseño del subsistema de auditoría persistente en `database.py` (`audit(...)`) y registro de eventos en `logs.py` con fecha/hora, actor, IP de origen (WS, FO o cliente vía `X-WM-Origin`), tipo de acción y detalles del evento.
* **Prompts:**
  1. > *"necesitamos un registro de auditoria estructurado con fecha/hora, quien y desde que ip (ws o fo), que accion ha hecho y parametros. como registramos la ip real del cliente cuando viene por API_Central (`X-WM-Origin`) y como guardamos la auditoria en `database.py` y `logs.py` para consultarla desde el dashboard?"*

### 12. Desacoplamiento de `API_Central` mediante API interna de Central (`API_Central/__main__.py` / `WM_Central/internal_api.py`)
* **Contexto:** Separación de `API_Central` (puerto `5443`) como fachada HTTP pública que no toca SQLite directamente, sino que valida rutas, gestiona CORS (`WM_FRONT_ORIGINS`) y reenvía las peticiones autenticadas con `internal.token` a la API interna de `WM_Central` (`internal_api.py`, puerto `5001`).
* **Prompts:**
  1. > *"en la release 1 teniamos la web metida dentro de WM_Central, pero ahora el diagrama separa WM_Central, API_Central y el Front. para que API_Central no acceda directamente a sqlite, tiene sentido exponer una api interna en WM_Central (`internal_api.py`, puerto 5001) protegida con un secreto interno (`internal.token`) y que API_Central (puerto 5443) haga de fachada?"*
  2. > *"como validamos en `API_Central/__main__.py` solo las rutas permitidas (`/api/stations`, `/api/operators`, `/api/irrigations`, `/api/weather/<ws>`, `/api/stations/<ws>/<action>`, etc.) y devolvemos un 503 controlado (`CENTRAL_NO_DISPONIBLE`) si Central esta caida?"*

### 13. Módulo `WM_Dashboard` independiente en Python y visualización multi-pantalla (`WM_Dashboard/`)
* **Contexto:** Creación del módulo web desacoplado en Python (`WM_Dashboard/__main__.py`, `index.html`, `dashboard.js`, `dashboard.css` en puerto `5000`, tras valorar Node.js y descartarlo para mantener un único stack Python), consumiendo `API_Central` (`5443`) con CORS habilitado y soportando múltiples navegadores simultáneos.
* **Prompts:**
  1. > *"en el enunciado recomiendan node.js para el Front, pero como todo el proyecto esta en python preferimos hacer `WM_Dashboard/` tambien en python en el puerto 5000. como lo dejamos totalmente desacoplado para que el navegador consulte todo a `API_Central` (puerto 5443) con CORS configurado en `WM_FRONT_ORIGINS` y se pueda abrir desde varias pantallas a la vez?"*
  2. > *"que columnas y paneles nuevos tenemos que añadir en `dashboard.js` e `index.html` respecto a la release 1 para cumplir la rubrica (estado de registro, activacion, token, localizacion, clima y alertas de WM_W, operarios, auditoria y mensajes de error)?"*

### 14. Integración con OpenWeather API en `WM_W` (`WM_W/WM_W.py` / `WM_W/fixture.py`)
* **Contexto:** Implementación del módulo meteorológico (Weather Control Office) consultando `https://api.openweathermap.org/data/2.5/weather` cada 4 segundos (`POLL_SECONDS = 4`), saneando errores para no exponer nunca la `API_KEY` en consola y añadiendo un simulador (`fixture.py`) para pruebas.
* **Prompts:**
  1. > *"ya tenemos la api key gratuita de openweather. en el json de `data/2.5/weather` la temperatura viene en kelvin (`282.55`). es mejor pasarle `units=metric` o convertirlo nosotros, y que campos del array `weather` tenemos que mirar para detectar lluvia?"*
  2. > *"como hacemos en `WM_W/WM_W.py` para consultar cada 4 segundos todas las ciudades sin bloquear el menu, evitar que se imprima la url con la api key si hay un error HTTP y poder probar el clima tambien con un simulador local (`fixture.py`)?"*

### 15. Cambio de ciudades en tiempo real y configuración externa en `WM_W` (`WM_W/WM_W.py` / `weather_cities.json`)
* **Contexto:** Cumplimiento del requisito de evaluación que permite al profesor cambiar la ciudad de cualquier WS en caliente desde un menú o archivo (`weather_cities.json`) sin reiniciar ningún módulo.
* **Prompts:**
  1. > *"en la correccion el profesor nos va a pedir cambiar la ciudad de una ws en caliente (por ejemplo ponerle una ciudad donde este helando o lloviendo) sin reiniciar nada. como hacemos en WM_W un menu en consola que actualice `weather_cities.json` de forma atomica mientras el hilo de polling sigue consultando cada 4 segundos?"*

### 16. Lógica de alertas climáticas y parada limpia del riego (`WM_Central/weather.py` / `WM_W/WM_W.py`)
* **Contexto:** Coordinación de la alerta por helada (< 0 ºC) o lluvia mediante `PUT /api/weather/<station>`, respetando la regla de que un riego en curso debe finalizar con normalidad antes de pasar la estación a "Fuera de servicio".
* **Prompts:**
  1. > *"he leido con cuidado la guia de correccion y hay un matiz importante: si baja de 0 grados o llueve y la ws esta regando, NO se corta de golpe como en una fuga, sino que el riego termina con normalidad y DESPUES pasa a fuera de servicio. como implementamos esa logica en `WM_Central/weather.py`?"*
  2. > *"cuando el clima vuelve a ser bueno y WM_W cancela la alerta, como nos aseguramos de que central restaure la ws a disponible solo si estaba fuera de servicio por clima, y no si estaba en fuga, bloqueada manualmente o con las claves revocadas?"*

### 17. Pruebas de los endpoints REST y seguridad con Postman (`WM_Registry` / `API_Central`)
* **Contexto:** Verificación independiente de las APIs REST exigida en la rúbrica, comprobando altas, bajas, autenticación `Bearer` sobre HTTPS y códigos de error HTTP.
* **Prompts:**
  1. > *"la guia dice que el api del registry se tiene que poder consumir tambien desde postman. que coleccion de pruebas basicas deberiamos preparar en postman (alta con Bearer, consulta, alta duplicada 409, renovacion de token, baja y peticion sin autorizar 401) y como configuramos nuestro certificado autofirmado en postman para probar https en el 5444?"*

### 18. Resiliencia ante caídas de los nuevos módulos (`wm_messages.py` / `WM_Dashboard` / `API_Central` / `WM_W` / `WM_Registry`)
* **Contexto:** Aislamiento de fallos para garantizar que la caída de cualquiera de los módulos de la Release 2 no interrumpa los riegos activos ni tumbe el resto del ecosistema, mostrando mensajes claros y de restauración mediante `wm_messages.py`.
* **Prompts:**
  1. > *"estamos probando a matar uno por uno los modulos nuevos con ctrl+c (WM_Dashboard, API_Central, WM_W y WM_Registry) mientras hay un riego en marcha. si se cae API_Central o WM_Registry el riego sigue bien, pero como gestionamos en `wm_messages.py` y en WM_W los reintentos y los mensajes de caida y restauracion?"*
  2. > *"como hacemos para que si cae OpenWeather o API_Central, tanto WM_Central como WM_Dashboard muestren mensajes controlados tipo 'Imposible acceder al clima. Conexion con OpenWeather no disponible.' sin que la tabla del panel se quede en blanco?"*

### 19. Contenerización y despliegue en AWS EC2 de la arquitectura completa (`docker-compose.yml` / AWS Security Group)
* **Contexto:** Ampliación del despliegue en la nube en AWS EC2 para levantar los 5 servicios en Docker (`broker`, `central`, `registry`, `api_central`, `front`) compartiendo los volúmenes persistentes (`sqlite_data`, `kafka_data`) y el directorio `.wm-private` montado en solo lectura.
* **Prompts:**
  1. > *"en aws ahora tenemos 5 servicios en el `docker-compose.yml` (`broker`, `central`, `registry`, `api_central` y `front`), con sqlite en el volumen `sqlite_data`. como montamos los certificados y el `internal.token` desde `.wm-private` en solo lectura (`:ro`) en cada contenedor que los necesita?"*
  2. > *"que puertos nuevos tenemos que abrir en el security group de aws respecto a la release 1 para que desde los dos pcs del laboratorio lleguemos a WM_Dashboard (5000), a API_Central (5443), a WM_Registry HTTPS (5444), a Central TLS (6000) y a Kafka (9092)?"*

### 20. Escenario distribuido en laboratorio y pruebas automatizadas (`WaterManagement.bat` / `tests/` / `tools/simulacro.py`)
* **Contexto:** Adaptación del despliegue Docker en laboratorio (PC 1 con `WM_FO` y `WM_W`; PC 2 con `WM_WS_M` y `WM_WS_E`) y verificación integral con `tests/` (`test_security.py`, `test_weather.py`, `test_front.py`) y `tools/simulacro.py`.
* **Prompts:**
  1. > *"en el laboratorio ahora en el PC 1 van los operarios (WM_FO) junto con WM_W, y en el PC 2 las estaciones (WM_WS_M y WM_WS_E), todo en docker. como adaptamos `WaterManagement.bat` y `tools/local_lab.ps1` para levantar el escenario completo y probar caidas sin tocar codigo?"*
  2. > *"como estructuramos los tests en `tests/` (`test_security.py`, `test_weather.py`, `test_front.py`) y un script `tools/simulacro.py` para validar en automatico el alta en registry, el cifrado AES-GCM, el fallo de clave, la revocacion y las alertas climaticas antes de la defensa?"*

### 21. Mejoras opcionales de seguridad (Certificados y seguridad en Kafka)
* **Contexto:** Análisis de los aspectos técnicos opcionales valorados positivamente en la guía de corrección para decidir alcance y viabilidad antes de la entrega.
* **Prompts:**
  1. > *"en la guia salen como puntos extra identificar cada ws ante el registry con un certificado autofirmado o meter SSL/SASL en kafka. como ya ciframos los mensajes de las estaciones con AES-GCM a nivel de aplicacion, cuanto complica el despliegue en aws meter SSL/SASL en kafka? nos conviene dejar kafka en plaintext con cifrado en aplicacion o cambiarlo?"*

### 22. Auditoría final contra la Guía de Corrección y preparación de la defensa
* **Contexto:** Revisión exhaustiva de cada apartado de la rúbrica de Release 2 y preparación del guion de pruebas en vivo y de la memoria técnica.
* **Prompts:**
  1. > *"revisa punto por punto la guia de correccion de la release 2 frente a lo que tenemos montado para ver si nos falta algun detalle, mensaje de error o caso de resiliencia antes de cerrar el repo"*
  2. > *"que pasos exactos tenemos que poner en la guia de despliegue de la memoria y que orden de arranque de contenedores seguimos el dia de la defensa para probar clima, revocacion de claves, fallo de clave simetrica y caidas sin liarnos?"*
