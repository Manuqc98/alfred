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
- **Coste y cuota de la API**: cada iteración del bucle de herramientas es una petición de ~33.000 tokens.
  - En el free tier (20 peticiones/día por modelo) un día normal agota el modelo principal; por eso Alfred usa el nivel de pago (ADR-013).
  - En el nivel de pago el gasto ronda los 8–13 $/mes con `gemini-3.5-flash-lite`. Más de la mitad de cada petición es historial con resultados de herramientas antiguos.
  - Si se agota la cuota de un modelo, la cadena de respaldo lo cubre con otros de calidad algo distinta hasta el reinicio de las 09:00 (hora de Madrid).
- **`/pensar` depende de Antigravity**:
  - Tarda 1–3 minutos.
  - Gasta la cuota de Antigravity que compartes con el IDE.
  - Si se usara desde otra aplicación de forma masiva o programada, Google podría considerarlo un uso no soportado de un plan de consumo; por eso solo se lanza a petición tuya (ADR-015).
  - Argon no consulta herramientas por sí mismo: solo razona sobre el dossier que prepara Flash-Lite.
- **El gasto de `/consumo` es una estimación**: usa la tabla de precios de `llm/pricing.py`, que hay que actualizar si Google cambia las tarifas. Los Flash completos se estiman con la tarifa de 2027 (más cara).
- **Historial recortado**: los resultados de herramientas anteriores a los 2 últimos intercambios llegan al LLM recortados a 500 caracteres. Si se pregunta por un detalle de una lista antigua, Alfred tiene que volver a consultarla.
- **Caché implícita de Gemini**: es automática y no está garantizada. Para aprovecharla, el system prompt no lleva la hora (va en el último mensaje del usuario); cualquier dato que cambie en cada petición rompería el ahorro si se añade al principio del prompt.

### B. Dependencia del Entorno Gráfico para Obsidian UI
- Las herramientas de lectura/escritura en ficheros markdown del Vault acceden directamente al sistema de archivos local (`~/SegundoCerebro`).
- Sin embargo, las herramientas de interfaz gráfica (como `obsidian_open_in_ui` para abrir una nota en la pantalla) requieren que la aplicación Obsidian esté en ejecución sobre el servidor gráfico local (`DISPLAY=:0`). Si el equipo está bloqueado sin sesión gráfica o en modo headless, estas llamadas fallarán gracefully.

### C. Límites de la Plataforma Telegram
- **Longitud máxima por mensaje**: Telegram impone un límite estricto de 4096 caracteres por mensaje. Alfred divide los mensajes extensos en bloques de 3500 caracteres respetando párrafos, pero respuestas extremadamente masivas pueden generar varios mensajes consecutivos.
- **Long Polling**: Alfred utiliza Long Polling en lugar de Webhooks. Esto simplifica el despliegue al no requerir IP pública, puertos abiertos ni certificados SSL, pero introduce una latencia intrínseca de entre 200ms y 500ms en la recepción de mensajes.

### D. Finanzas: datos solo tan recientes como la última importación
- Las herramientas `finance_get_summary` y `finance_list_positions` **leen `finance.sqlite`**: no sincronizan nada. Sin una sincronización previa, devuelven lo último importado.
- **Plataformas sin API oficial.**
  - `broker_live_sync` usa una librería no oficial de cliente web en `segundo-cerebro`.
  - Su sesión web caduca, y volver a entrar exige confirmar en el móvil o un código 2FA (`broker_live_login`, en `deny` para Alfred).
  - Puede romperse con cualquier cambio del proveedor.
  - La vía fiable es manual: el CSV de transacciones o los PDF de extractos que importa `finance_sync`.
- **Interactive Brokers** (`broker_sync`, Flex Web Service oficial) y **los bancos** (`openbanking_sync`, PSD2) sí se pueden sincronizar sin intervención. En PSD2 hay que renovar el consentimiento en el banco cada 90–180 días.
- Por todo esto se retiró el resumen financiero semanal automático. Para consultar las finanzas, primero hay que sincronizar.
- **IBKR se sincroniza cada viernes a las 15:00** (`ibkr_weekly`), antes de que abra Wall Street, así que el informe refleja el cierre del día hábil anterior.
  - La rentabilidad por activo va en la divisa de cada valor: no incluye el efecto del tipo de cambio en las acciones en USD.
  - El token de Flex caduca (lo fijas al crearlo, hasta un año). Cuando caduque, el informe avisará del error.
- **Patrimonio completo, una vez al trimestre:** el primer domingo de enero, abril, julio y octubre a las 17:00 tienes un evento en Google Calendar. Ese día:
  1. Descargas los PDF de tus entidades financieras.
  2. Se los reenvías a Alfred con `#extracto`.
  3. Pulsas «📊 Actualizar patrimonio».

### E. Vencimientos, vigilante del PC y «Casa y día»
- El vigilante del PC y los vencimientos solo funcionan con Alfred y el portátil en marcha: no pueden avisar de su propia caída ni de lo que pase con el portátil apagado. Al volver, los vencimientos avisan solo del umbral más cercano que se haya cruzado.
- En horario de silencio no avisan de nada: lo pendiente llega al terminar.
- Las reglas `fresh_files` no saben de temporadas: si un cron deja de ejecutarse a propósito (por ejemplo, el informe SM1 fuera de temporada), avisan una vez y la incidencia queda activa hasta quitar la regla.
- Cambiar el título o la fecha de un vencimiento lo convierte en otro: sus avisos empiezan de cero.
- El tiempo no aparece en el briefing hasta definir `WEATHER_LATITUDE` y `WEATHER_LONGITUDE`.
- El aviso de sesión de Tradeando del briefing no conoce los festivos de EE. UU.

---

## 3. Gotchas Técnicos y Consideraciones

### A. Versión de PyAV (`av`)
- La librería `faster-whisper` tiene una incompatibilidad conocida con `av>=19.0.0` (error `metadata_errors` en `av.open`). Se debe mantener fijada `av==14.2.0` hasta que upstream publique una versión corregida.

### B. Consumo en Hibernación
- Al ejecutar `/sleep`, el proceso libera el modelo Whisper de memoria, reduciendo el consumo de RAM en varios cientos de megabytes y manteniendo el uso de CPU en ~0.0%.
- El proceso principal de Python sigue vivo en segundo plano escuchando el canal de Long Polling de Telegram para permitir el despertar inmediato con cualquier mensaje. Si se desea un apagado con consumo cero absoluto de RAM, debe usarse `/shutdown`.
