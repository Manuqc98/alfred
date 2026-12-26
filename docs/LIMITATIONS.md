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

### D. Finanzas: solo Folio, datos tan recientes como su última importación
- **Alfred no sincroniza ni importa nada financiero** (ADR-029/030): las herramientas financieras legadas se eliminaron de `segundo-cerebro` y de `config/permissions.yaml`. Folio extrae y sincroniza; Alfred solo lee sus vistas (`ledger_*`). Si Folio no responde, no hay otra fuente.
- **Informe de los viernes (`ibkr_weekly`)**: muestra el valor de mercado y el peso de cada posición al último precio que conoce Folio, y por proveedor (IBKR, Trade Republic) posiciones, efectivo o margen, neto y variación semanal.
  - Folio no guarda el coste de compra: **ya no hay rentabilidad latente** (P&L) por activo ni «las que más ganan / pierden».
  - `ledger_positions` no indica el proveedor de cada posición: la lista es de toda la cartera.
- **Cuentas de ING fuera de PSD2** (Cuenta Naranja, Plan de Pensiones, Préstamo Personal): solo entran en Folio a mano. El vigilante `ing_manual_extracts` lo recuerda el primer domingo de cada mes a las 18:00; hasta que las cargues, su saldo en Folio es el del último extracto.
- El botón «📊 Actualizar patrimonio» ya no importa los extractos guardados con `#extracto`: solo lee de Folio. Importarlos sigue siendo un paso en Folio.

- **Google Drive (ADR-034):**
  - `drive_search` no lee el contenido de los ficheros ni busca dentro de ellos, solo por nombre.
  - `drive_upload` solo escribe en la carpeta «Alfred», no en cualquier carpeta de tu Drive. Puedes moverla o renombrarla: Alfred la reconoce por una marca propia.
  - Máximo 20 MB por fichero. Los adjuntos con `#extracto` o `#resumen` se suben desde su ruta del vault.
  - Si la ruta de un fichero del vault contiene un DNI o un IBAN, el modelo la ve enmascarada y la subida falla con «no existe»: envía el fichero por Telegram.
  - Una subida que pase de 5 minutos se da por no confirmada, aunque puede acabar completándose.
- **Folio (`ledger_*`, ADR-028):**
  - Cubre IBKR, ING (5 cuentas), Kutxabank, N26 y Trade Republic: es la única fuente del patrimonio consolidado (ADR-029).
  - Sus datos son tan recientes como la última sincronización de Folio (`ledger_import_status` lo dice). Folio reintenta solo a los proveedores que fallan (por defecto a los 15, 60 y 180 minutos); si uno lleva 2 días o más sin sincronizar, el vigilante `folio_consents` avisa, pero no sabe la causa: `ledger_consents` no la trae.
  - Alfred no renueva consentimientos: solo indica cómo. La URL del banco se pide a Folio y hay que abrirla en el portátil, porque la redirección vuelve a `localhost`.
  - Si Folio no estaba en marcha cuando arrancó Alfred, cada turno intenta conectarlo (`ensure_http_servers`) y `/status` ofrece «🔌 Reconectar Folio» (ADR-042). Las reconexiones automáticas de un mismo servidor esperan 5 minutos entre sí.
  - Al reconectar, la sesión vieja se cierra desde otra tarea: anyio puede dejar un error de cierre, que se ignora (solo queda su tipo en el log).
  - Si falta `~/.config/folio/token`, Folio se omite al arrancar (aviso en el log).
  - El vigilante de consentimientos no borra eventos: si renuevas antes de tiempo, el evento se mueve a la nueva fecha; si caduca y Folio lo marca `expired`, solo avisa por Telegram y el evento antiguo queda en el calendario. Un evento movido o duplicado a mano no se detecta salvo por su marcador.
  - Una conexión HTTP abierta en caliente desde el vigilante se cierra al apagar Alfred desde otra tarea; anyio puede dejar un aviso en el log (`debug`) al cerrar, sin efecto en los datos.

### E. Vencimientos, vigilante del PC y «Casa y día»
- El vigilante del PC y los vencimientos solo funcionan con Alfred y el portátil en marcha: no pueden avisar de su propia caída ni de lo que pase con el portátil apagado. Al volver, los vencimientos avisan solo del umbral más cercano que se haya cruzado.
- En horario de silencio no avisan de nada: lo pendiente llega al terminar.
- Las reglas `fresh_files` no saben de temporadas: si un cron deja de ejecutarse a propósito (por ejemplo, el informe SM1 fuera de temporada), avisan una vez y la incidencia queda activa hasta quitar la regla.
- Cambiar el título o la fecha de un vencimiento lo convierte en otro: sus avisos empiezan de cero.
- El tiempo no aparece en el briefing hasta definir `WEATHER_LATITUDE` y `WEATHER_LONGITUDE`.
- El aviso de sesión de Tradeando del briefing no conoce los festivos de EE. UU.
- `timers` del vigilante del PC: un timer que nunca se ha disparado no se puede evaluar. La presión de memoria solo existe con PSI en el kernel (`/proc/pressure/memory`); sin ella, esa comprobación se omite.
- «🔁 Reiniciar un servicio» solo cubre servicios `--user` listados; una unidad cuyo `callback_data` supere los 64 bytes de Telegram no aparece en el menú.
- Duchas del termo tras un entreno (ADR-020): solo cuentan los eventos con hora que lleven una de las palabras de `TERMO_SKIP_SHOWER_KEYWORDS` en el título. Un entreno añadido después de las 11:45 no quita la ducha ese día, y uno cancelado después de las 07:45 no la devuelve: hay que pedírselo a Alfred.

### F. Datos del reloj (app «Alfred Salud», ADR-019)
- Solo llegan con el móvil en el Wi-Fi de casa. Fuera, la app reintenta y, al volver, envía todo lo pendiente (hasta 30 días).
- Dependen de que Zepp haya sincronizado el reloj con el móvil. A las 07:30 puede faltar todavía el sueño de anoche, y el briefing lo dice.
- Solo están los tipos que Zepp escribe en Health Connect, con sus valores (pasos, fases del sueño, HRV); Alfred no los recalcula.
  - Los pasos son solo los del reloj: los que se den sin él no cuentan, aunque el móvil los registre.
  - Zepp solo escribe calorías activas durante los entrenos: el briefing las da junto a los entrenos, no como gasto del día.
  - Si Zepp aún no ha pasado a Health Connect lo último del reloj, la cifra queda por debajo de la que muestra Zepp hasta el siguiente envío.
  - Zepp tiene permiso para escribir la HRV, pero en la primera carga (noviembre de 2026) no había ninguna. Sin HRV, los resúmenes omiten esa línea.
  - Sin dormir con el reloj no hay sueño nocturno: solo llegan las siestas, y el briefing no habla de la noche.
  - Zepp escribe a veces la misma siesta dos veces, una hora desplazada. Los resúmenes la cuentan una vez y toman la primera, que puede no ser la hora buena.
  - Los entrenos de Hevy no aparecen en «Entrenos registrados por el reloj»: la revisión del viernes ya los lee de la API de Hevy.
- La IP del portátil va en el certificado y en la app: si cambia, hay que regenerar el certificado y recompilar la app.
- La app se instala a mano, fuera de Google Play. Google prevé exigir la verificación de los desarrolladores para ese tipo de instalaciones; si llega a España, habrá que registrarse o instalar por ADB.

### G. Cuotas de la SM1 (ADR-021)
- El aviso llega cuando OddsPapi recoge las cuotas, más lo que falte para la siguiente revisión (hasta 60 minutos al principio de la ventana y 15 en las últimas 6 horas). No es la hora exacta en que la casa las publica.
- Las webs de Winamax y 1xBet no se leen: bloquean a los clientes que no son un navegador. Si OddsPapi deja de cubrir una casa o la SM1, el vigilante no avisa de ella y sigue consultándola hasta el primer partido.
  - En la J5 de 2026/27 OddsPapi no tenía cuotas de 1xBet para la SM1, y su `1xbet` es la web internacional, que puede no coincidir con 1xbet.es.
  - OddsPapi no da el enlace del partido en Winamax: el aviso enlaza a la portada de apuestas, o a la página de `SM1_ODDS_LINKS`.
- El plan gratuito tiene 250 peticiones al mes. Una jornada en la que ninguna casa publique gasta 36 revisiones por casa; si se acaba la cuota, no hay avisos hasta el día 1.
- Solo revisa con Alfred y el portátil en marcha y fuera del horario de silencio.
- La ventana depende del calendario de la RFEVB, que se relee cada 3 horas: un cambio de horario tarda hasta 3 horas en notarse. Los partidos que se juegan fuera de la fecha de su jornada no cuentan para la ventana.
- El grupo de la SM1 en la RFEVB cambia cada temporada (`SM1_RFEVB_GROUP_ID`).
- Pase del sábado (ADR-032): cada casa se fotografía una sola vez por jornada, cuando se detecta que publica algún partido. Si publica el resto más tarde, la instantánea no los incluye y el bot no los ve hasta que publique la otra casa. Los movimientos de cuota posteriores tampoco quedan registrados.
- Si el bot cambia su salida sin respetar el contrato v1, Alfred solo avisa de que no es válida.

### H. Planificador de gimnasio (ADR-022)
- La cuenta gratuita de Hevy admite 4 rutinas (`HEVY_MAX_ROUTINES`). Si las rutinas fuera de la semana que se planifica ya las ocupan, el planificador avisa y no crea nada. Pidiendo la semana siguiente a mitad de semana, las rutinas de la actual siguen ocupando sitio hasta el viernes.
- La base de datos de Hevy no guarda el `template_id` de cada ejercicio, solo su título en inglés: el planificador lo cruza con el catálogo (`hevy_exercise_catalog`). Un ejercicio personalizado renombrado deja de casar con su historial.
- Lo que no tiene ejercicio en el catálogo (pliometría, isométricos sueltos, movilidad) va en las notas de la sesión o del primer ejercicio, no como ejercicio.
- La validación comprueba forma, volumen, cargas y calendario, no la calidad deportiva del plan: eso depende del modelo y de las notas del vault.
- Los eventos de gimnasio que no creó el planificador cuentan como cualquier otro evento: si chocan con el hueco habitual, el plan buscará otra hora.
- Cada plan cuesta unos 0,3–0,6 $ con Argon, más si necesita la ronda de corrección.

---

## 3. Gotchas Técnicos y Consideraciones

### A. Versión de PyAV (`av`)
- La librería `faster-whisper` tiene una incompatibilidad conocida con `av>=19.0.0` (error `metadata_errors` en `av.open`). Se debe mantener fijada `av==14.2.0` hasta que upstream publique una versión corregida.

### B. Consumo en Hibernación
- Al ejecutar `/sleep`, el proceso libera el modelo Whisper de memoria, reduciendo el consumo de RAM en varios cientos de megabytes y manteniendo el uso de CPU en ~0.0%.
- El proceso principal de Python sigue vivo en segundo plano escuchando el canal de Long Polling de Telegram para permitir el despertar inmediato con cualquier mensaje. Si se desea un apagado con consumo cero absoluto de RAM, debe usarse `/shutdown`.

- **Archivar en Drive (`#archivar`, ADR-035):**
  - El nombre y la carpeta los propone Alfred y no se pueden editar en la propuesta: si no convencen, se cancela y se sube a mano.
  - Los datos salen de un LLM: el emisor, la fecha o el importe pueden estar mal. Por eso se muestran antes de subir.
  - Un PDF escaneado o una imagen de más de 8 MB no se lee: se propone el nombre original en «Otros». Lo mismo si falla la conversión a texto.
  - Tras subirlo, Alfred no recuerda el nombre del fichero en la conversación: solo la carpeta.
  - La propuesta se pierde si Alfred se reinicia o pasan 10 minutos; el adjunto sigue 24 horas en la bandeja de Drive.
  - Solo se detecta un vencimiento por documento, y no se marca como anual.
- **GitHub (ADR-036):**
  - Solo mira las 40 ejecuciones más recientes y los 30 pull requests abiertos más recientes de cada repo, y hasta 30 repos.
  - Un fallo que se arregla entre dos revisiones no se avisa.
  - No avisa de comentarios, revisiones ni cambios en un pull request ya visto.
  - No avisa del CI de los pull requests que vienen de un fork.
  - Un dominio de latido con caracteres no ASCII o con un dominio de primer nivel internacional no se acepta.
  - Los avisos de la noche llegan al terminar el horario de silencio.
- **Latido externo (ADR-036):**
  - Depende de un servicio de terceros y de que el usuario configure allí cómo quiere que le avise.
  - No distingue entre Alfred caído, portátil apagado y falta de red.
  - Si el portátil se apaga cada noche, la comprobación necesita un horario o un margen que lo tenga en cuenta.
- **Extractos hacia Folio:** el tipo de cuenta de un PDF de ING lo detecta Folio. Si no lo reconoce, lo rechaza y hay que convertirlo a mano con su herramienta.

### I. Integraciones de 2026-12-26 (ADR-037 a ADR-042)
- **stocks200WMA:** solo el esquema v2 del bot. Si el bot cambia su base, Alfred deja de leerla («esquema no compatible») hasta adaptar el código. Los datos son tan recientes como el último ciclo del bot.
- **Cierre de la SM1:** depende del modo `--cierre-jornada` del bot y de su contrato v1; viene apagado hasta probarlo. Si el bot no conoce resultados o cuotas de cierre, lo indica en sus avisos.
- **Watchlist en streaming:** TMDB identifica por título y año exactos (±1 año); los títulos traducidos de forma distinta salen «sin identificar» durante 30 días. Las plataformas se casan por nombre con una tabla cerrada: una plataforma nueva o renombrada no aparece hasta añadirla. Con muchas películas sin caché, la primera consulta deja algunas «sin comprobar todavía» (25 s de plazo).
- **Adjuntos de Gmail:** solo en el camino de la checklist de correo del heartbeat, hasta 3 botones. El adjunto queda dos veces en `DRIVE_OUTBOX_DIR` (la copia de Gmail y la de la propuesta) hasta la purga de 24 h.
- **Pull requests parados:** se mide por `updated_at`, que cambia con cualquier comentario o etiqueta.
