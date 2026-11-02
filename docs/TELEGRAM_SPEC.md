# Especificación de Interfaz de Telegram

Este documento define los canales de interacción, comandos, experiencia de usuario (UX) y políticas de seguridad para el bot de Telegram de Norberto.

---

## 1. Seguridad y Autenticación (Whitelist Estricta)

Norberto es un asistente privado con acceso a datos financieros, calendarios, notas personales y salud. La seguridad de acceso es prioritaria y no negociable.

```mermaid
flowchart TD
    Update[Mensaje / Audio / Callback entrante de Telegram] --> CheckUser{¿update.effective_user.id == TELEGRAM_ALLOWED_USER_ID?}
    CheckUser -- No --> SilentDrop[Ignorar silenciosamente / Log de advertencia local]
    CheckUser -- Sí --> Process[Procesar mensaje en Norberto Core]
```

### Reglas de Seguridad
1. **Filtro estricto de User ID:**
   - La variable de entorno `TELEGRAM_ALLOWED_USER_ID` contiene tu ID numérico único de Telegram.
   - Cualquier petición originada por otro usuario es descartada inmediatamente a nivel de middleware en el gateway, sin respuesta alguna, sin generar llamadas al LLM ni revelar la presencia del asistente.
2. **Conexión por Long Polling:**
   - Norberto establece conexiones salientes hacia la API de Telegram. No requiere abrir puertos en el router, ni certificados SSL públicos, ni sufrir riesgos de escaneo de puertos.
3. **Sin comandos públicos:** El bot tiene deshabilitado el modo *Inline Query* abierto a terceros y no se publica en directorios globales.

---

## 2. Tipos de Interacción Soportados

### 2.1. Mensajes de Texto Libre (Conversación Natural)
Puedes hablarle a Norberto en lenguaje natural en cualquier momento:
- *"Norberto, ¿qué tengo hoy en la agenda?"*
- *"Apunta en una nota en Obsidian que debo llamar al fontanero el martes a las 11:00"*
- *"¿Con qué peso hice press militar en la última sesión?"*
- *"¿Cómo va el desglose patrimonial de la cartera?"*

### 2.2. Notas de Voz (Voice-First)
- **Flujo:** Envías una nota de voz desde la aplicación móvil de Telegram.
- **Procesamiento:**
  1. Telegram emite la acción visual `record_voice` o `typing`.
  2. El bot descarga el fichero `.oga`/`.ogg` en memoria temporal.
  3. Pasa por el modelo local `faster-whisper` (privado, ultrarrápido y sin coste de tokens).
  4. La transcripción se inyecta en el orquestador como si fuera un mensaje de texto del usuario.
  5. Norberto procesa la petición y responde con texto formateado.

### 2.3. Comandos Rápidos (`/commands`)

Para consultas recurrentes de alta frecuencia se habilitan comandos directos:

| Comando | Descripción | Nivel de Permiso |
| :--- | :--- | :--- |
| `/start` | Saludo inicial, chequeo de conectividad y estado de servicios. | 🟢 Lectura |
| `/ping` | Comprobación de latencia y estado vivo del proceso. | 🟢 Local |
| `/status` | Estado del daemon (tiempo activo, memoria RAM, CPU, estado MCP y Obsidian). | 🟢 Local |
| `/sleep` | Activa modo hibernación (descarga Whisper de memoria, ~0.0% CPU, wake-on-message). | 🟢 Local |
| `/wake` | Despierta a Norberto del modo hibernación. | 🟢 Local |
| `/shutdown` | Solicita confirmación en dos pasos para apagar el proceso por completo. | 🟡 Control |
| `/clear` | Archiva la sesión activa y limpia el buffer conversacional en memoria. | 🟢 Local |
| `/tone` | Consulta o cambia en caliente el tono conversacional (`jarvis`, `cercano`, `ejecutivo`, `mentor`). | 🟢 Local |
| `/briefing` | Fuerza el envío inmediato del *Morning Briefing* con agenda y notas pendientes. | 🟢 Lectura |
| `/hevy` | Muestra el estado del último entreno registrado, volumen y récords alcanzados. | 🟢 Lectura |
| `/finance` | Resumen rápido de valor total del portfolio, desglose por plataformas y liquidez. | 🟢 Lectura |

*(Nota: La captura de notas en Obsidian no requiere un comando rígido; se realiza en lenguaje natural pasando por el orquestador con confirmación de escritura).*

### 2.4. Teclados Interactivos y Flujos de Confirmación (Permission Gate)

Cuando el agente necesita ejecutar herramientas que alteran datos o implican borrados, la ejecución se pausa y Norberto despacha un teclado inline:

#### 🟡 Flujo 1: Mutaciones y Sincronizaciones (`confirm`)
Ejemplo al solicitar crear una nota o registrar un evento en el calendario:
```text
📝 Propuesta de acción en Obsidian:
• Herramienta: vault_write_note
• Ruta: 00_Inbox/2026-11-02-llamada-fontanero.md
• Vista previa:
  ---
  tags: [inbox, llamada]
  created: 2026-11-02T10:15:00
  ---
  Llamar al fontanero para revisar la caldera.

[ ✅ Aprobar ]  [ ❌ Rechazar ]
```

#### 🟠 Flujo 2: Acciones Destructivas (`confirm_destructive`)
Para eliminación de notas (`obsidian_delete_file`) o rutinas de gimnasio (`hevy_delete_routine`), se exige confirmación destacada en dos pasos:
```text
🚨 ATENCIÓN: SOLICITUD DE BORRADO PERMANENTE
• Herramienta: obsidian_delete_file
• Archivo objetivo: 00_Inbox/borrador_antiguo.md

Esta acción eliminará el archivo del Vault de forma irreversible.
[ 🗑️ Proceder al borrado ]  [ ❌ Cancelar ]
```
Al pulsar el primer botón, el mensaje se actualiza exigiendo confirmación final:
```text
⚠️ ¿Estás absolutamente seguro de eliminar definitivamente 'borrador_antiguo.md'?
[ ⚠️ Confirmar borrado definitivo ]  [ ❌ Cancelar ]
```

---

## 3. Notificaciones Proactivas (Push)

Norberto monitoriza en segundo plano y te contacta de forma autónoma en momentos clave:

1. **Morning Briefing (08:00 Diariamente):**
   - Saludo matutino.
   - Citas y eventos de Google Calendar del día con horarios y ubicaciones.
   - Notas pendientes con prioridad alta en `00_Inbox` del Segundo Cerebro.
   - Comprobación de si hoy toca entrenamiento según histórico o agenda.
2. **Vigilante Post-Entrenamiento (18:00–22:00, cada 30 min):**
   - Comprobación silenciosa (`hevy_check_new_workouts`).
   - Al detectar un entreno finalizado: envía notificación con tonelaje, duración, récords personales (PRs) batidos y botón interactivo para sincronizar la nota en Obsidian.
3. **Resumen Financiero Semanal (Sábados 10:00):**
   - Consolidación del cierre semanal de mercados (incorporando extractos oficiales de inversión y cartera consolidada de activos).
   - Variación porcentual semanal por posición y rentabilidad acumulada contra el precio medio de compra real.
4. **Evening Review (21:30 Diariamente):**
   - Breve balance de compromisos completados en la jornada y primer evento programado para el día siguiente.

---

## 4. Formato de Salida y Presentación

- **Renderizado limpio:** Mensajes estructurados con HTML seguro, iconos moderados y listas claras legibles en pantalla móvil.
- **División inteligente de mensajes:** Los textos que superen el límite técnico de Telegram (4096 caracteres) son troceados automáticamente respetando los saltos de bloque o párrafo para garantizar una lectura fluida.

---

## 5. Metadatos y Perfil del Bot (Configuración en @BotFather)

Para configurar la apariencia oficial de Norberto en Telegram a través de `@BotFather`:

### 5.1. Nombre del Bot (`/setname`)
```text
Alfred 🎩🤖
```

### 5.2. Descripción del Chat (`/setdescription`)
*Texto que visualiza el usuario en la pantalla inicial antes de pulsar "Iniciar" (máx. 512 caracteres):*
```text
¡A sus órdenes! Soy Alfred 🎩🤖, tu asistente personal autónomo y proactivo en Linux (inspirado en Alfred Pennyworth, mayordomo de Batman).

• 🌅 Morning Briefing diario con agenda y notas pendientes.
• 🏋️ Seguimiento de entrenamientos y marcas en Hevy.
• 📈 Control patrimonial y resúmenes semanales de inversión.
• 🧠 Gestión de notas y capturas directas en tu Obsidian Vault.
• 🎙️ Procesamiento local y privado de notas de voz.
Seguridad Zero-Trust y ejecución local soberana.
```

### 5.3. Texto de Información / Bio (`/setabouttext`)
*Texto breve mostrado en la ficha de perfil del bot (máx. 120 caracteres):*
```text
Alfred 🎩🤖 | Asistente personal proactivo 24/7. Integrado con Obsidian, Hevy, Finanzas, Google Calendar y Tasks.
```

### 5.4. Foto de Perfil / Avatar (`/setuserpic`)
- Archivo generado en el proyecto: `assets/alfred_avatar.jpg` (o `assets/alfred_avatar.png`).
- Diseño centrado con el busto de Alfred: mayordomo británico distinguido y sabio con esmoquin tradicional de 3 piezas y sutil monóculo HUD ámbar de alta tecnología.

### 5.5. Menú de Comandos (`/setcommands`)
*Comandos a registrar en BotFather para el autocompletado en la interfaz:*
```text
start - Saludo inicial y bienvenida
ping - Comprobar latencia y conectividad
status - Diagnóstico del daemon, memoria y Obsidian
sleep - Entrar en modo hibernación (standby de bajo consumo)
wake - Despertar del modo hibernación
clear - Reiniciar sesión y archivar contexto activo
shutdown - Apagar completamente el proceso en el PC
briefing - Forzar envío inmediato del Morning Briefing
hevy - Resumen del último entrenamiento y marcas
finance - Estado patrimonial consolidado
```

