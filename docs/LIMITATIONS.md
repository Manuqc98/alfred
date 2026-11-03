# ⚠️ Limitaciones y Gotchas de Alfred

Este documento recopila las restricciones conocidas, dependencias del entorno y supuestos de diseño del sistema (**"a lo que no se llega"**).

---

## 1. Alcance y Supuestos de Diseño

- **Monousuario Estricto**: Alfred está diseñado como un asistente personal privado para **un único usuario autorizado** (`telegram_allowed_user_id`). No soporta sesiones multiusuario concurrentes ni gestión de permisos por roles diferenciados.
- **Acciones Pendientes Efímeras**: Las propuestas de acción supervisada (`CONFIRM` y `CONFIRM_DESTRUCTIVE`) se almacenan en la memoria RAM del proceso con una expiración de 10 minutos. Si el servicio se reinicia, pasan los 10 minutos o se envía otro mensaje sin pulsar el botón, al pulsarlo responderá que la acción ha expirado.
- **Procesamiento Secuencial**: Las actualizaciones de Telegram se procesan una a una; mientras Alfred ejecuta un turno largo (p. ej. navegación web), los siguientes mensajes esperan.
- **Adjuntos no Persistidos**: Las fotos se envían a Gemini solo en el turno en que llegan; el historial guarda el texto, así que preguntas posteriores sobre la imagen dependen de lo que Alfred respondió. Las imágenes no pasan por la redacción de datos sensibles.
- **Memoria a Largo Plazo Acotada**: `USER.md` y `MEMORY.md` tienen un límite (`LONG_TERM_MEMORY_MAX_CHARS`, 2500 por defecto) para que quepan en cada prompt; al llenarse, Alfred debe consolidar o el usuario editarlos.
- **Fechas Relativas en Recordatorios**: El LLM convierte "en 2 horas" o "el jueves" a fecha ISO usando la hora del system prompt; un cálculo erróneo del modelo produce un recordatorio a destiempo (se puede revisar con `/reminders`).

---

## 2. Fronteras y Dependencias Externas

### A. Dependencia de la API de Google Gemini en la Nube
- Aunque el orquestador, la base de datos, las herramientas MCP y el motor de voz corren localmente en tu ordenador, **el razonamiento del LLM depende de la API de Google Gemini**.
- **No funciona 100% offline**: Si no hay conexión a internet, los comandos locales básicos funcionan, pero no la conversación libre ni el razonamiento de herramientas.
- **Privacidad**: Todos los textos intercambiados viajan a la API de Gemini (con datos bancarios enmascarados previamente mediante `redact_sensitive_data()`).
- **Cuota del free tier**: el límite es de peticiones por día y por modelo (20/día en `gemini-2.5-flash`), y cada iteración del bucle de herramientas cuenta como una petición. Un día de uso normal (briefings, heartbeat, Hevy y conversación) puede agotar el modelo principal. La cadena de respaldo lo cubre con otros modelos de calidad algo distinta hasta el reinicio de las 09:00 (hora de Madrid).

### B. Dependencia del Entorno Gráfico para Obsidian UI
- Las herramientas de lectura/escritura en ficheros markdown del Vault acceden directamente al sistema de archivos local (`~/SegundoCerebro`).
- Sin embargo, las herramientas de interfaz gráfica (como `obsidian_open_in_ui` para abrir una nota en la pantalla) requieren que la aplicación Obsidian esté en ejecución sobre el servidor gráfico local (`DISPLAY=:0`). Si el equipo está bloqueado sin sesión gráfica o en modo headless, estas llamadas fallarán gracefully.

### C. Límites de la Plataforma Telegram
- **Longitud máxima por mensaje**: Telegram impone un límite estricto de 4096 caracteres por mensaje. Alfred divide los mensajes extensos en bloques de 3500 caracteres respetando párrafos, pero respuestas extremadamente masivas pueden generar varios mensajes consecutivos.
- **Long Polling**: Alfred utiliza Long Polling en lugar de Webhooks. Esto simplifica el despliegue al no requerir IP pública, puertos abiertos ni certificados SSL, pero introduce una latencia intrínseca de entre 200ms y 500ms en la recepción de mensajes.

---

## 3. Gotchas Técnicos y Consideraciones

### A. Versión de PyAV (`av`)
- La librería `faster-whisper` tiene una incompatibilidad conocida con `av>=19.0.0` (error `metadata_errors` en `av.open`). Se debe mantener fijada `av==14.2.0` hasta que upstream publique una versión corregida.

### B. Consumo en Hibernación
- Al ejecutar `/sleep`, el proceso libera el modelo Whisper de memoria, reduciendo el consumo de RAM en varios cientos de megabytes y manteniendo el uso de CPU en ~0.0%.
- El proceso principal de Python sigue vivo en segundo plano escuchando el canal de Long Polling de Telegram para permitir el despertar inmediato con cualquier mensaje. Si se desea un apagado con consumo cero absoluto de RAM, debe usarse `/shutdown`.
