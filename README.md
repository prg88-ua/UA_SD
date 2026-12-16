# Water Management Network — Release 2

**Autores:** Pau Sempere Martínez y Pablo Riquelme Gutiérrez (Grupo 40 I2-ADE)  
**Asignatura:** Sistemas Distribuidos · Curso 2026/2027

Red distribuida de supervisión y control de riego en tiempo real desplegada de forma mixta (**Cloud en AWS EC2 + 2 PCs en el laboratorio con Docker**).

### Componentes principales
- **Cloud (AWS EC2):** `WM_Central` (núcleo, TLS `:6000` y API interna `:5001`), `WM_Registry` (alta/baja/renovación por HTTPS `:5444`), `API_Central` (API REST HTTP pública `:5443`), `WM_Dashboard` (Front web HTTP `:5000`), **Apache Kafka** (`:9092`, con `ws_orders`/`ws_events` cifrados con AES-256-GCM) y **SQLite** (modo WAL + auditoría).
- **PC Laboratorio 1 (perfil `fo`):** `WM_FO` (operarios de campo) y `WM_W` (oficina meteorológica con OpenWeather cada 4 s).
- **PC Laboratorio 2 (perfil `ws`):** `WM_WS_M` (Monitor) y `WM_WS_E` (Engine / electroválvula).

---

## 1. Levantar la parte Cloud en AWS

1. **Abrir puertos TCP entrantes en el Security Group:** `22` (SSH), `5000` (Front), `5443` (`API_Central`), `5444` (`WM_Registry`), `6000` (`WM_Central` TLS) y `9092` (Kafka).
2. **Generar certificados y secretos** (fuera del repositorio) y copiar los del servidor a `/home/ubuntu/wm-private` en AWS:
   ```powershell
   python tools/bootstrap_demo.py C:\wm-ca --name <IP_PUBLICA_AWS> --days 120
   ```
3. **Clonar, configurar `.env` y arrancar en la EC2:**
   ```bash
   git clone https://github.com/prg88-ua/UA_SD.git
   cd UA_SD && git checkout develop && cp .env.example .env
   ```
   Asegurar en `.env`: `WM_BIND=0.0.0.0`, `WM_PRIVATE_DIR=/home/ubuntu/wm-private`, `KAFKA_PUBLIC_HOST=<IP_PUBLICA_AWS>`, `WM_PUBLIC_API_URL=http://<IP_PUBLICA_AWS>:5443` y `WM_FRONT_ORIGINS=http://<IP_PUBLICA_AWS>:5000`.
   ```bash
   sudo docker compose up -d --build
   sudo docker compose ps
   ```

Panel web disponible en `http://<IP_PUBLICA_AWS>:5000`.

---

## 2. Uso de `WaterManagement.bat` en el laboratorio

Solo requiere **Docker Desktop** (contenedores Linux) y Windows PowerShell (sin Python ni IDE).

### Carpeta privada `C:\wm-private`
- **PC 1 (`fo`):** `ca.crt` y `openweather.key`.
- **PC 2 (`ws`):** `ca.crt` y `WS-01.token`, `WS-02.token`, etc.

### Arrancar el escenario
Abrir **`WaterManagement.bat`** con doble clic dentro de la carpeta del proyecto e introducir el perfil (`fo` en PC 1, `ws` en PC 2), la IP pública de AWS y la ruta `C:\wm-private`:

- **PC 1 (perfil `fo`):**
  - `W` → arranca `WM_W` (meteorología) y abre su consola.
  - `1` / `2` → da de alta y lanza operarios (`WM_FO`), con menú manual o lote `peticiones.txt`.
- **PC 2 (perfil `ws`):**
  - `1` / `2` → lanza estaciones nuevas (`WM_WS_M` + `WM_WS_E`) con registro automático en `WM_Registry`.
  - `3` → crea una estación concreta o recupera una caída conservando sus volúmenes.
- **Utilidades comunes:** `4` abrir terminales, `5` ver estado, `6` cierre ordenado, `7` simular caída abrupta (`docker kill`), `8` CLEAN (borra contenedores pero conserva volúmenes), `9` preparar imagen, `C` reconfigurar, `P` abrir el panel web.

---

## 3. Teclas y menús de cada consola

- **Monitor (`WM_WS_M`):**
  - `a` = alta en `WM_Registry` · `b` = baja · `n` = renovar token · `t` = reautenticar tras revocación · `e` = estado · `s` = salir.
- **Engine (`WM_WS_E`):**
  - `k` = simular avería/fuga · `r` = reparar · `m` = riego manual · `p` = parar riego · `c` = cambiar clave local (simula discrepancia) · `v` = restaurar clave correcta · `s` = salir.
- **Clima (`WM_W`):**
  - `l` = listar estaciones y ciudades · `c` = cambiar ciudad en caliente · `s` = salir.
- **Operario (`WM_FO`):**
  - `1` = listar estaciones y recuperar servicio pendiente · `2` = riego manual · `3` = ejecutar archivo de lotes (`peticiones.txt`, pausa de 4 s entre peticiones) · `4` = salir.