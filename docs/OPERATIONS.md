# 🛠️ Guía de Operaciones de Alfred

Este documento describe la operación, monitorización, arranque, parada y solución de problemas de Alfred en un sistema Linux.

---

## 1. Arquitectura de Despliegue

Alfred se ejecuta como un **servicio de usuario de systemd** (`systemd --user`). Esto significa:
- No requiere privilegios de `root` ni `sudo`.
- Se inicia automáticamente al iniciar la sesión gráfica/usuario del sistema (`WantedBy=default.target`).
- Se relanza solo tras cualquier cierre, también si earlyoom lo para por falta de memoria (`Restart=always`, `RestartSec=10`), salvo tras `/shutdown`, que sale con el código 3 (`RestartPreventExitStatus=3`, `SuccessExitStatus=3`; ADR-026). `systemctl --user stop alfred` tampoco se relanza.
- Aplica aislamiento básico (`UMask=0077`, `NoNewPrivileges=yes`, `PrivateTmp=yes`).

---

## 2. Comandos Canónicos de Systemd

| Acción | Comando |
|---|---|
| **Iniciar servicio** | `systemctl --user start alfred.service` |
| **Detener servicio** | `systemctl --user stop alfred.service` |
| **Reiniciar servicio** | `systemctl --user restart alfred.service` |
| **Consultar estado** | `systemctl --user status alfred.service` |
| **Habilitar arranque con sesión** | `systemctl --user enable alfred.service` |
| **Deshabilitar arranque con sesión** | `systemctl --user disable alfred.service` |
| **Ver logs en tiempo real** | `journalctl --user -u alfred.service -f` |
| **Ver últimos 100 logs** | `journalctl --user -u alfred.service -n 100 --no-pager` |

---

## 3. Scripts Auxiliares Locales (`bin/`)

En el repositorio se incluyen tres scripts rápidos ejecutables (ignorados en git por `.gitignore`):
- `bin/alfred-start`: Arranca el servicio de systemd y muestra su estado.
- `bin/alfred-stop`: Detiene el servicio y confirma la liberación de recursos.
- `bin/alfred-status`: Muestra el estado activo, uso de memoria y PID.

---

## 4. Control Remoto desde Telegram

Alfred permite el control total de su ciclo de vida directamente desde el chat privado:

### `/sleep` — Modo Hibernación
- **Qué hace**: Pone a Alfred en estado de reposo profundo.
  - Descarga completamente el modelo Faster-Whisper de la memoria RAM/VRAM (`transcriber.unload_model()`).
  - Fuerza recolección de basura con `gc.collect()`.
  - Reduce el consumo a ~0.0% CPU y uso de memoria base de Python.
- **Wake-on-Message**: Alfred despierta de forma transparente y automática en cuanto el usuario envía un nuevo mensaje de texto o una nota de voz, sin necesidad de comandos especiales.

### `/wake` — Despertar Explícito
- Reactiva el bot si se encuentra en modo reposo.

### `/shutdown` — Apagado Total del Proceso
- Solicita confirmación en dos pasos mediante un teclado interactivo en Telegram.
- Tras la confirmación, cierra ordenadamente las sesiones MCP, la conexión con SQLite y finaliza el proceso de sistema (`SIGINT`).
- Sale con el código 3 (`SHUTDOWN_EXIT_CODE`): la unidad lo declara en `RestartPreventExitStatus=3`, así que systemd **no** lo relanza. Cualquier otro cierre sí se relanza (ADR-026).

---

## 5. Solución de Problemas (Troubleshooting)

### A. Fallo de validación al arrancar (`ValidationError`)
- **Síntoma**: El servicio se detiene inmediatamente indicando variables requeridas no encontradas.
- **Solución**: Comprueba que el archivo `.env` exista en la raíz del proyecto y tenga permisos `chmod 600 .env`. Verifica que `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_USER_ID` y `GEMINI_API_KEY` estén definidos.

### B. Obsidian Local REST API no responde
- **Síntoma**: Errores al invocar herramientas de Obsidian (`Connection refused` en `127.0.0.1:27124`).
- **Solución**: Alfred incluye la herramienta `start_obsidian` para lanzar Flatpak en `DISPLAY=:0`. Si estás en Wayland/X11 y la pantalla gráfica no está activa, abre Obsidian manualmente una vez en el escritorio.

### C. Fallo de librerías CUDA en Whisper
- **Síntoma**: `Could not load library libcublas.so.12`.
- **Solución**: Alfred cuenta con un mecanismo de fallback automático: si CUDA falla en el arranque o durante la transcripción, reintenta inmediatamente en CPU con cuantización `int8`. Para forzar CPU de forma permanente, define `WHISPER_DEVICE="cpu"` en `.env`.

### D. Rate Limit de Gemini (429 / 503)
- **Síntoma**: `429 RESOURCE_EXHAUSTED` en el log. Si el mensaje incluye `generate_content_free_tier_requests` y "requests per day", la cuota diaria gratuita del modelo está agotada: la API ha vuelto al free tier (20 peticiones/día en `gemini-2.5-flash`). Se reinicia a medianoche del Pacífico, las 09:00 en Madrid.
- **Comportamiento**: `GeminiProvider` salta al siguiente modelo de la cadena (`LLM_MODEL` → `LLM_FALLBACK_MODEL` → `gemini-3.5-flash-lite` → `gemini-3.1-flash-lite` → `gemini-flash-lite-latest` → `gemini-3.8-flash`) y aparta el modelo agotado hasta el reinicio de la cuota. Si fallan todos, el usuario recibe un aviso legible con la hora de reinicio, no el JSON del error.
- **Solución**: comprueba que el proyecto de la clave de API sigue con facturación activa en AI Studio y que los créditos de Google AI Pro no se han agotado (ADR-013). Comprueba también que `LLM_FALLBACK_MODEL` sea distinto de `LLM_MODEL`; si no, el respaldo no sirve.

### E. Respuestas que parecen cortadas
- **Síntoma**: un mensaje termina en "…:" o a media frase.
- **Causas**:
  - Si en el log aparece `Gemini (<modelo>) cortó la respuesta por 'MAX_TOKENS'` (o `SAFETY`, `RECITATION`…), el corte lo hizo el modelo.
  - Si no aparece, el texto suele ser el anuncio de una acción que necesita confirmación. Desde ADR-012 ese anuncio va en el mismo mensaje que la tarjeta de botones.
- **Ojo**: el texto que el modelo escribe junto a una llamada a herramienta `auto` no se envía; solo llega la respuesta final.

### F. Gasto y saldo de la API de Gemini
- **Consultar el gasto**: `/consumo` en Telegram. Es una estimación de Alfred (tokens que devuelve Gemini × tabla de `llm/pricing.py`); la factura real está en AI Studio → *Dashboard → Usage*.
- **Avisos**: Alfred escribe al cruzar el 50, 80 y 100 % de `LLM_MONTHLY_BUDGET_USD` (10 $ por defecto; 0 los desactiva).
- **Tope real de gasto**: AI Studio → *Spend* → *Monthly spend cap* (experimental, por proyecto). Puede excederse unos 10 minutos de uso.
- **Facturación de prepago** (la del usuario):
  - Hay que comprar saldo en AI Studio → *Billing* → *Buy credits* (mínimo 5 $). Los créditos de Google Cloud de Google AI Pro solo se aplican cuando hay saldo activo, y entonces se gastan primero.
  - Con el saldo a 0, **todas** las peticiones fallan con `402 ... prepayment credits are depleted`: no es un fallo del código ni se arregla cambiando de modelo.
  - El usuario recibe un aviso legible en el chat, y las tareas de fondo lo avisan una vez al día.
  - Conviene activar la recarga automática (*auto-reload*) con un límite mensual.
- **Revisar el ahorro**: la línea `Uso LLM (...)` del log muestra por petición los tokens de entrada, los servidos desde caché, la salida y el pensamiento.

### G. `/pensar` responde con la API en vez de Antigravity
El pie del mensaje dice "Antigravity no disponible" y el log `alfred.agent.deep_think` da el motivo (sin contenido):
- **agy no encontrado**: el servicio de systemd no tiene `~/.local/bin` en el `PATH`. Alfred lo busca allí igualmente; si está en otro sitio, define `AGY_PATH` en `.env`.
- **"código N" o respuesta vacía**: prueba a mano `cd $(mktemp -d) && agy -p "hola" --output-format json --sandbox`. Si pide iniciar sesión, abre Antigravity y vuelve a entrar con tu cuenta.
- **"auto-aprueba herramientas"**: has añadido reglas `permissions.allow` en `~/.gemini/antigravity-cli/settings.json`. Alfred no usa agy mientras existan, porque también valdrían para él.
- **"sin respuesta en N s"**: Argon tardó más de `DEEP_THINK_TIMEOUT_SECONDS`. Súbelo o usa `DEEP_THINK_MODEL=gemini-4-argon-medium`.
- **Cuota de Antigravity agotada**: se renueva cada 5 horas hasta el límite semanal de tu plan, y es la misma que usas en el IDE.

### H. Ajustar el vigilante del PC
- Qué vigila está en `config/pc_watch.yaml`, que se relee en cada revisión: los cambios se aplican sin reiniciar. Es local y no se versiona, porque lleva rutas y discos reales; se crea desde la plantilla con `cp config/pc_watch.example.yaml config/pc_watch.yaml`. Sin él, no se vigila nada.
- Para silenciar una regla, quítala del fichero o añade el servicio a `systemd.ignore`. Si tenía una incidencia activa, en la siguiente revisión llega su «✅ Resuelto».
- Fuera de temporada, la regla del informe SM1 avisa una vez: quítala hasta que vuelvan los informes.
- `PC_WATCH_INTERVAL_MINUTES=0` en `.env` lo desactiva (requiere reinicio). El estado está en `kv_state` (`pc_watch_state`).
- `Vigilante del PC: no se pudo revisar (…)` en el log: falló una comprobación inesperadamente; el estado no cambia y se reintenta en la siguiente revisión.

### I. Vencimientos
- Se editan en `VENCIMIENTOS.md` (`ALFRED_VAULT_DIR`), con el formato de `PROACTIVITY_ENGINE.md` §11. Alfred relee la nota en cada revisión, sin reiniciar.
- `Vencimientos: N líneas de la nota no se entienden.` en el log: revisa el formato (fecha, `|` entre campos, `avisar` con números).
- Para dejar de recibir avisos de una fecha, pulsa «✅ Hecho» o márcala `[x]` en la nota.

### J. El briefing no trae el tiempo
- Define `WEATHER_LATITUDE` y `WEATHER_LONGITUDE` en `.env` (con punto decimal) y reinicia Alfred.
- Con las coordenadas definidas, `Briefing: previsión del tiempo no disponible (…)` en el log indica que Open-Meteo falló o tardó más de 10 s: el briefing sale sin el tiempo.

### K. «Error no capturado» en el log
- Lo escribe el manejador de errores de Telegram, con la traza completa. El usuario recibe un aviso de error interno.
- `Otro proceso está usando el token del bot (409 Conflict).`: hay otra instancia en marcha (por ejemplo, `uv run alfred` con el servicio activo). Para una de las dos.
- `Fallo de red con Telegram (…)`: cortes de red. El long polling se reconecta solo.

### L. Certificado, token y firewall del receptor de salud
- **Certificado** (5 años; la IP del portátil debe ser fija, con una reserva DHCP en el router):
  ```bash
  TLS=~/.config/alfred/health-tls
  (umask 077 && mkdir -p "$TLS" && openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
    -keyout "$TLS/key.pem" -out "$TLS/cert.pem" -days 1825 -subj "/CN=Alfred salud" \
    -addext "subjectAltName=IP:<IP del portátil>,IP:127.0.0.1")
  ```
- **`.env`**: `HEALTH_RECEIVER_PORT=8790`, `HEALTH_TLS_DIR` apuntando a esa carpeta y `HEALTH_WEBHOOK_TOKEN` generado con `uv run python -c "import secrets; print(secrets.token_urlsafe(32))"`.
- **Firewall**: ufw viene apagado en Linux Mint, y `systemctl is-active ufw` dice `active` aunque no filtre nada. Compruébalo con `sudo ufw status` («Estado: activo»). Para activarlo dejando abierto solo el receptor a la red de casa:
  ```bash
  sudo ufw default deny incoming
  sudo ufw default allow outgoing
  sudo ufw allow from <subred de casa, p. ej. 192.168.50.0/24> to any port 8790 proto tcp
  sudo ufw allow proto udp from <subred de casa> port 38899 to any
  sudo ufw enable
  ```
  `sudo ufw status verbose` debe listar las dos reglas. Las respuestas a lo que sale del portátil (Telegram, Gemini, las órdenes al enchufe del termo) y el mDNS pasan sin regla. La del 38899 es para el termo: cuando el enchufe deja de responder, `wiz-termo-pvpc` lo busca por su MAC con un broadcast, y ufw descarta la respuesta (llega desde la IP del enchufe, no desde la del broadcast). Sin ella no lo encuentra si el router le cambia la IP; reservarle la IP en el router lo evita igualmente.
- **Red de casa en Alfred**: la misma subred en `HEALTH_ALLOWED_NETWORKS` (`.env`). Con ella, el receptor rechaza los envíos desde otras redes aunque sean privadas.
- **Cambiar el token o el certificado** (o la IP del portátil): actualizar `.env` o regenerar, reiniciar Alfred y **recompilar e instalar la app**, que lleva ambos dentro.

### M. No llegan datos del reloj
- `/status` muestra «Salud: Últimos datos del reloj hace…». Con más de 36 h sale ⚠️.
- Al arrancar, el log debe decir `Receptor de salud escuchando en 0.0.0.0:8790 (HTTPS).` Si no, busca `Receptor de salud desactivado: …` o `No se pudo arrancar el receptor de salud`, por ejemplo si el puerto ya está en uso.
- `Salud: envío rechazado por token incorrecto.`: el token de la app no coincide con `.env`. Hay que recompilar la app.
- `Salud: datos rechazados (errores de formato: N).`: la app envía otro formato. Revisa el contrato v1 (`INTEGRATIONS.md` §7).
- Ninguna línea `Salud:`: el móvil no llega. Puede estar fuera de casa, faltar la regla de ufw o haber cambiado la IP del portátil.
- **Prueba local**, que no guarda nada: `curl --cacert ~/.config/alfred/health-tls/cert.pem -X POST https://127.0.0.1:8790/health/v1` debe responder `{"ok": false, "error": "unauthorized"}`.

### N. Compilar e instalar la app «Alfred Salud»
- **Requisitos en el portátil**:
  - JDK 21: `sudo apt install openjdk-21-jdk-headless`.
  - Las command-line tools del SDK de Android en `~/Android/Sdk/cmdline-tools/latest`.
  - Aceptar sus licencias, que lo hace el usuario: `~/Android/Sdk/cmdline-tools/latest/bin/sdkmanager --licenses`.
  - Instalar `sdkmanager "platforms;android-36" "build-tools;36.0.0" "platform-tools"`.
- **Secretos** en `android/local-secrets.properties` (0600, fuera de git):
  - `alfred.url`: `https://<IP del portátil>:8790/health/v1`.
  - `alfred.token`: el `HEALTH_WEBHOOK_TOKEN` de `.env`.
  - `alfred.certPath`: el `cert.pem` de `HEALTH_TLS_DIR`.
  - `signing.*`: el almacén de claves `~/.config/alfred-salud/release.jks` (0600) y su contraseña.
  - Si se pierde el almacén de claves, la nueva versión no se puede instalar encima: hay que desinstalar la app antes.
- **Compilar**: `cd android && umask 077 && ./gradlew test assembleRelease` (y `./gradlew lintRelease`, que debe quedar sin avisos). La primera vez tarda unos 5 minutos. El APK queda en `android/app/build/outputs/apk/release/app-release.apk` y lleva el token y el certificado dentro: no se comparte.
- **Instalar**:
  - Activar la depuración USB del móvil y conectarlo.
  - `~/Android/Sdk/platform-tools/adb install -r android/app/build/outputs/apk/release/app-release.apk`.
  - Desactivar de nuevo la depuración USB.
- **En el móvil**: abrir «Alfred Salud», pulsar «Conceder permisos» (también la lectura en segundo plano) y luego «Sincronizar ahora». La primera vez envía los últimos 30 días.
- **Estado**: la pantalla de la app muestra los permisos, si el móvil permite leer en segundo plano y el resultado del último envío. En Alfred, `/status` y el log (§5.M).

### O. Cuotas de la SM1 (ADR-021)
- **Activarlo**: `ODDSPAPI_API_KEY` en `.env` (la cuenta gratuita de oddspapi.io la crea el usuario) y reiniciar Alfred. Sin clave, o con `SM1_ODDS_BOOKMAKERS` vacío, el job no se registra.
- **Log**:
  - `SM1: winamax.es publica cuotas de N partidos de la jornada X.`: aviso enviado.
  - `SM1: calendario de la RFEVB no disponible (…)`: sigue con el calendario guardado, si lo hay.
  - `SM1: OddsPapi no responde (…)`: se reintenta en la siguiente revisión.
  - `SM1: no se pueden revisar las cuotas (REQUEST_LIMIT_EXCEEDED | HTTP_401 …)`: cuota agotada o clave rechazada; el usuario recibe un aviso por jornada.
- **Cuota restante** (no gasta peticiones ni muestra la clave):
  ```bash
  uv run python -c "
  import asyncio, httpx
  from alfred.config import Settings
  from alfred.proactivity.sm1_odds import fetch_remaining_requests
  async def main():
      async with httpx.AsyncClient(timeout=15) as client:
          print(await fetch_remaining_requests(client, Settings().oddspapi_api_key.get_secret_value()))
  asyncio.run(main())"
  ```
- **Estado**: `uv run python -c "import sqlite3; print(sqlite3.connect('alfred.db').execute(\"SELECT value FROM kv_state WHERE key='sm1_odds_watch'\").fetchone())"`. Borrar esa fila hace que la jornada se vuelva a vigilar desde cero.
- **Nueva temporada**: el grupo de la SM1 en la RFEVB cambia (`SM1_RFEVB_GROUP_ID`; el informe SM1 de los viernes lo tiene en `superliga_bot/league/teams_catalog.py`). El torneo de OddsPapi (`SM1_ODDSPAPI_TOURNAMENT_ID=1480`) no debería cambiar; se comprueba con `/v4/tournaments?sportId=23`, que gasta 1 petición.
- Fuera de temporada no hay jornada próxima y no se gasta ninguna petición.
- **Pase del sábado (ADR-032)**: `SM1_PREMATCH_DIR` (ruta absoluta; Alfred la crea `0700`) y `SM1_BOT_DIR` (el repo del bot con su `.venv`) en `.env`, y reiniciar Alfred. Log:
  - `SM1: instantánea de cuotas guardada (casa, N partidos).`
  - `SM1: pase del sábado con N apuestas.` / `Pase del sábado: las apuestas no cambian; no se repite el aviso.`
  - `SM1: el pase del sábado terminó con el código N.` / `… superó 180 s …` / `… no cumple el contrato v1.` / `no encuentro el bot de apuestas …`: el usuario recibe un aviso corto. Para ver qué falla, ejecuta el bot a mano: `cd "$SM1_BOT_DIR" && SM1_PREMATCH_DIR=… .venv/bin/python main.py --pase-sabado`.
  - Las instantáneas no se borran solas: ocupan unos pocos KB por jornada.

### P. Planificador de gimnasio (ADR-022)
- **Lanzarlo a mano**: `/rutinas` (semana siguiente), `/rutinas actual` o `/rutinas sin pierna pesada, rodilla cargada`. El botón «🔁 Rehacer» del mensaje sustituye esa semana.
- **Log** (solo recuentos y tipos de error, nunca el plan):
  - `Planificador: el plan tiene N errores (intento 1).`: el modelo recibe los errores y corrige una vez.
  - `Planificador: semana AAAA-MM-DD planificada (N sesiones, M avisos).`: creado; los avisos son piezas que fallaron (rutina, evento o nota) y salen en el mensaje.
  - `Planificador: no se pudieron reunir los datos (PlannerError | …)`: falta una herramienta. Si es `hevy_exercise_catalog`, segundo-cerebro no la tiene o no arrancó.
  - `Planificador: el modelo falló (…)`: Argon y su respaldo no respondieron; el mensaje dice por qué (cuota, saldo…).
- **Hevy lleno**: «Hevy ya tiene N rutinas de 4» quiere decir que las rutinas fuera de esa semana ocupan las 4 plazas del plan gratuito. Borre alguna o espere a la revisión del viernes.
- **Qué creó en cada semana**: `uv run python -c "import sqlite3; print(sqlite3.connect('alfred.db').execute(\"SELECT key, value FROM kv_state WHERE key LIKE 'gym_plan:%'\").fetchall())"`.
- **Coste**: en `/consumo`, tarea «Planificación de gimnasio» (unos 0,3–0,6 $ por plan con Argon).
- **Notas que lee**: `GYM_PLANNER_NOTES` en `.env` (rutas del vault separadas por comas; `nota.md#Título` lee solo esa sección), más las dos últimas `Planificacion_Semana_…` de `GYM_PLAN_DIR`. Cambiarlas exige reiniciar Alfred.

### Q. Alfred o el termo se paran por falta de memoria (earlyoom)
- **Síntoma**: `journalctl --since "1 hour ago" | grep earlyoom` muestra `sending SIGTERM to process … "alfred"` o `"wiz-termo-pvpc"`. El termo deja el enchufe encendido al parar («Termo encendido por seguridad»).
- **Desde el 23/11/2026** los dos se relanzan solos (Alfred a los 10 s, el termo a los 30 s; ADR-026). Si no vuelven, `systemctl --user status alfred wiz-termo-pvpc`.
- **Que earlyoom no los elija** (lo ejecuta el usuario, necesita sudo):
  ```bash
  sudo sed -i 's/^EARLYOOM_ARGS=.*/EARLYOOM_ARGS="-r 3600 --avoid (^|\/)(alfred|wiz-termo-pvpc)$ --prefer (^|\/)(java)$"/' /etc/default/earlyoom
  sudo systemctl restart earlyoom
  ```
- Las compilaciones de Android con Gradle son lo que más memoria usa: `./gradlew --stop` al acabar libera su demonio.

### R. Vigilante de GitHub (ADR-036)
- **Activarlo:** crea un token «fine-grained» en GitHub (Settings → Developer settings → Fine-grained tokens) con acceso a tus repos y los permisos **Actions**, **Metadata** y **Pull requests** en solo lectura. Ponlo en `GITHUB_TOKEN` del `.env` y reinicia Alfred.
- **Repos:** sin `GITHUB_WATCH_REPOS` vigila tus repos con actividad en los últimos 30 días. Para una lista fija: `GITHUB_WATCH_REPOS="usuario/repo1,usuario/repo2"`.
- **«El token de GitHub no es válido o ha caducado»:** crea otro y reinicia. Los tokens «fine-grained» caducan en la fecha que se eligió al crearlos.
- **No avisa de nada:** la primera revisión de cada repo es silenciosa salvo fallos de las últimas 24 horas. Estado: clave `github_watch_state` de `kv_state`.

### S. Latido externo (ADR-036)
- **Activarlo:** crea una comprobación en Healthchecks.io (u otro servicio compatible), copia su URL de ping en `DEADMAN_PING_URL` del `.env` y reinicia Alfred.
- **Horario:** si el portátil se apaga por la noche, da a la comprobación un horario (por ejemplo, un cron `*/5 9-23 * * *` con tu zona horaria) o un margen de varias horas. Si no, avisará cada noche.
- **Canal del aviso:** se elige en el servicio (correo, Telegram, etc.). Alfred no interviene.
- **Comprobar que sale:** el panel del servicio muestra la hora del último ping. En el log de Alfred solo aparece si falla: `Latido externo: …`, sin la URL.

### T. Archivar en Drive con `#archivar` (ADR-035)
- **«Google Drive no está disponible»:** la herramienta `drive_upload` no está cargada. Comprueba que `segundo-cerebro` arrancó y que Google está autorizado con los permisos de Drive (§9 de `AGENTS.md`).
- **«No pude leer sus datos»:** el LLM falló o el fichero no tiene texto y supera los 8 MB. Se puede subir igualmente con el nombre original.
- **Cambiar las subcarpetas:** `CATEGORIES` en `src/alfred/vault/archive.py`. Solo letras, números, espacios, puntos y guiones.

