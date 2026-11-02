# 🛠️ Guía de Operaciones de Norberto

Este documento describe la operación, monitorización, arranque, parada y solución de problemas de Norberto en un sistema Linux.

---

## 1. Arquitectura de Despliegue

Norberto se ejecuta como un **servicio de usuario de systemd** (`systemd --user`). Esto significa:
- No requiere privilegios de `root` ni `sudo`.
- Se inicia automáticamente al iniciar la sesión gráfica/usuario del sistema (`WantedBy=default.target`).
- Gestiona automáticamente reinicios ante caídas no controladas (`Restart=on-failure`).
- Aplica aislamiento básico (`UMask=0077`, `NoNewPrivileges=yes`, `PrivateTmp=yes`).

---

## 2. Comandos Canónicos de Systemd

| Acción | Comando |
|---|---|
| **Iniciar servicio** | `systemctl --user start norberto.service` |
| **Detener servicio** | `systemctl --user stop norberto.service` |
| **Reiniciar servicio** | `systemctl --user restart norberto.service` |
| **Consultar estado** | `systemctl --user status norberto.service` |
| **Habilitar arranque con sesión** | `systemctl --user enable norberto.service` |
| **Deshabilitar arranque con sesión** | `systemctl --user disable norberto.service` |
| **Ver logs en tiempo real** | `journalctl --user -u norberto.service -f` |
| **Ver últimos 100 logs** | `journalctl --user -u norberto.service -n 100 --no-pager` |

---

## 3. Scripts Auxiliares Locales (`bin/`)

En el repositorio se incluyen tres scripts rápidos ejecutables (ignorados en git por `.gitignore`):
- `bin/norberto-start`: Arranca el servicio de systemd y muestra su estado.
- `bin/norberto-stop`: Detiene el servicio y confirma la liberación de recursos.
- `bin/norberto-status`: Muestra el estado activo, uso de memoria y PID.

---

## 4. Control Remoto desde Telegram

Norberto permite el control total de su ciclo de vida directamente desde el chat privado:

### `/sleep` — Modo Hibernación
- **Qué hace**: Pone a Norberto en estado de reposo profundo.
  - Descarga completamente el modelo Faster-Whisper de la memoria RAM/VRAM (`transcriber.unload_model()`).
  - Fuerza recolección de basura con `gc.collect()`.
  - Reduce el consumo a ~0.0% CPU y uso de memoria base de Python.
- **Wake-on-Message**: Norberto despierta de forma transparente y automática en cuanto el usuario envía un nuevo mensaje de texto o una nota de voz, sin necesidad de comandos especiales.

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
- **Solución**: Norberto incluye la herramienta `start_obsidian` para lanzar Flatpak en `DISPLAY=:0`. Si estás en Wayland/X11 y la pantalla gráfica no está activa, abre Obsidian manualmente una vez en el escritorio.

### C. Fallo de librerías CUDA en Whisper
- **Síntoma**: `Could not load library libcublas.so.12`.
- **Solución**: Norberto cuenta con un mecanismo de fallback automático: si CUDA falla en el arranque o durante la transcripción, reintenta inmediatamente en CPU con cuantización `int8`. Para forzar CPU de forma permanente, define `WHISPER_DEVICE="cpu"` en `.env`.

### D. Rate Limit de Gemini (429 / 503)
- **Síntoma**: Spikes de latencia o avisos en log.
- **Solución**: El adaptador `GeminiProvider` incluye reintentos automáticos con backoff exponencial (1s, 2s, 4s). Si la cuota gratuita se agota, revisa el consumo en Google AI Studio.
