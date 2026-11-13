# 🛠️ Guía de Operaciones de Alfred

Este documento describe la operación, monitorización, arranque, parada y solución de problemas de Alfred en un sistema Linux.

---

## 1. Arquitectura de Despliegue

Alfred se ejecuta como un **servicio de usuario de systemd** (`systemd --user`). Esto significa:
- No requiere privilegios de `root` ni `sudo`.
- Se inicia automáticamente al iniciar la sesión gráfica/usuario del sistema (`WantedBy=default.target`).
- Gestiona automáticamente reinicios ante caídas no controladas (`Restart=on-failure`).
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
- Gracias a la configuración `SuccessExitStatus=1 130 143` en la unidad systemd, systemd interpreta este apagado como voluntario y **no** relanza el proceso en bucle.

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
- Qué vigila está en `config/pc_watch.yaml`, que se relee en cada revisión: los cambios se aplican sin reiniciar.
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
