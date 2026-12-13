# CLAUDE.md

Guía de contexto para trabajar en este repo. Ver `README.md` para instrucciones de uso;
esto es sobre todo *por qué* está construido así.

## Qué es esto

Bot de Telegram ("George") **multi-tenant**: un mismo despliegue gestiona varios negocios de
servicios independientes y aislados entre sí (paseo de perros, peluquería, plomería, lo que
sea — el esquema de negocio es genérico, ver más abajo). Azure Functions (Python v2,
Consumption Y1) + Cosmos DB serverless + Claude Haiku (tool use) + Groq Whisper (STT).

**Nació como un bot de un solo rubro** (paseo de perros en Bogotá) y se generalizó a
multi-tenant/multi-rubro después — si encontrás texto o nombres que todavía asumen un solo
negocio, es resto de esa primera versión, repórtalo.

## Estructura

```
infra/            main.bicep (subscription scope, crea el resource group) -> modules/resources.bicep
                  (resource-group scope: storage, cosmos, functionapp, diagnostics) + deploy.ps1
src/
  function_app.py     Todos los triggers (Python v2 programming model)
  george/
    config.py          Settings desde env vars — instanciado una vez al importar
    roles.py            Constantes de rol compartidas (PLATFORM_ADMIN_ROLE, PENDING_SELECTION_ROLE, BUSINESS_ROLES)
    context.py          resolve_role_and_tenant + build_context — construye el ToolContext de un chat; lo usan
                         function_app.py (una vez por mensaje) y agent.py (para refrescarlo a mitad de turno, ver
                         más abajo)
    agent.py           Loop manual de tool use con Haiku (no el tool_runner beta del SDK)
    prompts.py         System prompt de George — por tenant, platform_admin, o pending_business_selection
    scheduling.py       cron/once -> nextRunAt en UTC (croniter + zoneinfo)
    record_schema.py    Validación pura de tipos de registro definidos por el owner y sus valores
    telegram.py         Cliente Telegram Bot API (respeta DRY_RUN)
    groq_stt.py          Transcripción de voz
    document_intelligence.py  OCR de fotos (Azure AI Document Intelligence, prebuilt-read)
    tools/               Un módulo por dominio + registry.py que los agrega + tenants.py (platform_admin)
                         + membership.py (list_my_businesses/switch_business — gestión de la propia membership)
                         + records.py (tipos de registro propios del negocio — stock, asistencia, etc.)
                         + history.py (recall_chat_history — releer mensajes reales de un día pasado)
    repositories/        Un módulo por contenedor de Cosmos + cosmos.py (factory de cliente) + tenants.py
scripts/          seed_cosmos.py, simulate_update.py, set_webhook.ps1, local_up.ps1
tests/            pytest — scheduling y gating de tools/tenant, sin dependencias externas
```

## Modelo multi-tenant

- **Un chat puede pertenecer a varios tenants (negocios) a la vez**, cada uno con su propio rol
  — `chats.memberships: [{tenantId, role}, ...]`. `chats.activeTenantId` dice cuál de esas
  membresías está operando la conversación en este momento. Ver `repositories/chats.py`.
- **`isPlatformAdmin` es un flag aparte, no una membership.** Un chat con
  `isPlatformAdmin: true` no pertenece a ningún negocio y opera siempre en modo plataforma
  (rol efectivo `platform_admin`) — el modelo asume que un chat es *o* platform_admin *o*
  tiene negocios, no ambos a la vez (más simple, y es lo que pidió el usuario; nada en el
  esquema lo impide técnicamente si hiciera falta cambiarlo).
- **Solo el `platform_admin` puede crear la primera asociación chat↔tenant** — vía
  `create_tenant` (crea el negocio + membership `owner` para el chat que se indique) o
  `add_chat_to_tenant` (asocia un chat ya existente, o nuevo, a un tenant ya creado, con
  cualquier rol). No hay autoservicio: `telegram_webhook` descarta cualquier update de un
  `chatId` que no esté ya en la whitelist `chats`, así que un chat nunca se puede dar de alta
  solo. **Una vez que un chat ya pertenece a un tenant, el `owner` de ESE tenant puede seguir
  sumando/editando su propio equipo con `upsert_chat`** (restringido a `ctx.tenant_id`, nunca
  toca membership de otro negocio).
- **`create_tenant` rechaza crear un tenant con el mismo nombre si el `owner_chat_id` ya es
  miembro de uno así.** Caso real (2026-10-04): un owner mencionó un negocio distinto al activo
  (empanadas, mientras operaba paseo de perros) y George asumió que había que crear un tenant
  desde cero sin chequear primero si ya existía — y sí existía, el mismo chat ya era owner de
  "Empanadas Andrés Romero" desde hacía semanas. El chequeo vive en el handler de
  `tools/tenants.py::_create_tenant` (compara nombre case-insensitive contra las memberships ya
  existentes de `owner_chat_id`), no solo en el prompt — mismo criterio que el resto de la
  "doble validación de rol" de este proyecto: el prompt ya le dice a George que llame
  `list_my_businesses`/`list_tenants` antes de proponer un tenant nuevo, pero después de que una
  regla de prompt análoga (la de `log_record`) ya falló dos veces en producción, la corrección de
  fondo no puede ser solo texto.
- **`get_chat_memberships(chat_id)` (`tools/tenants.py`, platform_admin) — existe porque
  `list_tenants` no alcanza para responder "¿a qué negocios pertenece el chat X?".** Caso real
  (2026-10-04): le preguntaron eso a George en modo plataforma, llamó `list_tenants` (que lista
  TODOS los tenants sin info de owner) y presentó los 5 resultados como si los 5 pertenecieran al
  chat preguntado — una fabricación, ya que esa tool no tiene ninguna forma de filtrar por chat.
  `get_chat_memberships` lee `chats_repo.get_chat(chat_id)` directamente (lo mismo que
  `list_my_businesses` hace para `ctx.chat_id`, pero para cualquier chat, no solo el que está
  hablando) — así platform_admin puede responder esa pregunta con datos reales en vez de
  inventarlos a partir de una lista sin filtrar.
- **Resolución de rol/tenant activo por mensaje — `george.context.resolve_role_and_tenant`**
  (vivió en `function_app.py` hasta que `agent.py` también necesitó llamarla — ver el punto de
  refresco a mitad de turno más abajo):
  - `isPlatformAdmin` → rol `platform_admin`, sin tenant — **salvo que ese mismo chat también
    tenga membership de negocio propio y haya hecho `switch_business` hacia ella** (dual role,
    ver abajo), en cuyo caso opera en modo negocio hasta que pida volver.
  - Sin memberships → se rechaza el mensaje, "no estás asociado a ningún negocio".
  - Una sola membership → se autoselecciona como activa (y se persiste en
    `activeTenantId`) sin fricción — el caso común de un chat en un solo negocio no nota
    ninguna diferencia con la versión anterior de este bot. Esta autoselección **no aplica** a
    un chat `isPlatformAdmin` (ver abajo).
  - Varias memberships y ninguna activa (`activeTenantId` no coincide con ninguna, o es null)
    → rol transitorio `PENDING_SELECTION_ROLE`: el prompt de ese turno (`prompts.py`) le pide
    a George que llame `list_my_businesses`, le pregunte al usuario cuál quiere usar, y llame
    `switch_business(tenant_id)` para fijarlo — a partir de ahí opera normal hasta que el
    usuario pida cambiar de negocio de nuevo.
- **Un chat puede ser `platform_admin` Y owner/admin/etc. de un negocio propio ("dual role")**.
  `create_tenant`/`add_chat_to_tenant` ya no bloquean que el chat destino sea platform_admin.
  El **default de un chat así es siempre modo plataforma** — a diferencia del caso normal, agregar
  una membership a un chat platform_admin (`repositories/chats.py::add_membership`) **nunca**
  autoactiva esa membership aunque sea la primera (guard explícito: `not
  chat.get("isPlatformAdmin")` en la condición de autoactivación); solo se activa con
  `set_active=True` explícito o con un `switch_business` posterior. `list_my_businesses` y
  `switch_business` están abiertas también al rol `platform_admin` para que pueda ver/entrar a
  sus propios negocios; `switch_to_platform_admin` (tools/membership.py) es el camino de vuelta —
  se gatea con `ctx.is_platform_admin` (un campo de `ToolContext` que refleja el chat subyacente,
  no el modo activo de este turno) en vez de `ctx.role`, porque mientras opera un negocio propio
  `ctx.role` es un rol de negocio normal (`owner`, etc.), no `platform_admin`.
- **`switch_business`/`switch_to_platform_admin` se refrescan a mitad de turno — bug real
  encontrado con datos de producción, no hipotético.** `ToolContext` es frozen y se resuelve UNA
  vez por mensaje entrante (`context.build_context`, llamado desde `function_app.process_update`
  antes de entrar al loop de `agent.run_agent`). Un mismo mensaje puede pedir "cambiemos al otro
  negocio y de una vez hacé X": el tool call de switch escribe `activeTenantId` nuevo en Cosmos,
  pero sin intervención nada más en ESE mismo turno se entera — cualquier tool call posterior
  (incluido el `upsert_reminder`/etc. que el usuario pidió en el mismo mensaje) seguía viendo el
  `ctx.role`/`ctx.tenant_id` de ANTES del switch, y fallaba con un error de permisos o tenant
  equivocado (reproducido en `conversations`: un chat dual-role pidió switch + crear un
  recordatorio en el mismo mensaje, el switch quedó bien en Cosmos, y el `upsert_reminder` del
  mismo turno falló con "Tu rol (platform_admin) no tiene permiso" aunque el chat ya operaba el
  otro negocio). `agent.run_agent` ahora detecta cuándo `switch_business`/`switch_to_platform_admin`
  devuelven éxito (`_CONTEXT_SWITCH_TOOLS`) y llama `context.build_context` de nuevo con una
  lectura fresca del chat antes de seguir el loop, reemplazando `ctx` (y el `system_prompt`, si no
  vino fijado por el caller) para el resto del turno. `AgentResult` ahora carga `tenant_id`/`role`
  del `ctx` con el que terminó el turno — `function_app.py` los usa para el registro de auditoría
  en `conversations` en vez de los valores de ANTES del switch, para que el audit trail no quede
  desincronizado con lo que realmente pasó.
- **Convención preferida: un grupo de Telegram por negocio, no un chat privado con varias
  memberships.** Los cambios de contexto (`switch_business`) funcionaron mal en la práctica, así que
  cada negocio vive en su propio grupo: el `chatId` del grupo (negativo, `telegram.is_group_chat`)
  se habilita con `create_tenant`/`add_chat_to_tenant` y tiene UNA sola membership, así que se
  autoselecciona y nunca pasa por `PENDING_SELECTION_ROLE`. El rol lo da el grupo, no la persona:
  cualquiera dentro del grupo opera con el mismo rol (decisión explícita — para un rol menor se usa
  otro grupo). La whitelist sigue siendo de *chats*: sin ella cualquiera podría agregar el bot a un
  grupo propio. Detalles que salen de ahí: (1) `/chatid` se responde en `telegram_webhook` ANTES del
  chequeo de whitelist, para que el platform_admin pueda obtener el id de un grupo nuevo; (2) George
  responde a todos los mensajes del grupo, y como varias personas comparten el historial, cada turno
  se etiqueta `[Nombre]:` (solo lo que ve el modelo, `input_record` guarda el texto crudo;
  `_history_to_messages(group=True)` hace lo mismo con el historial); (3) el bot necesita *privacy
  mode* desactivado en BotFather (y re-agregarlo al grupo) o no ve mensajes que no sean comandos;
  (4) si un grupo se convierte en supergrupo Telegram le cambia el id — hay que re-habilitar el nuevo.
  Los chats privados con varias memberships siguen funcionando (legado).
- **Aislamiento estructural, no solo un filtro de query**: `clients`, `finance` y `pqrs` están
  particionados por `/tenantId` en Cosmos DB. Un `read_item` con el `tenantId` equivocado como
  partition key no encuentra el documento aunque adivines el id exacto — no depende de que cada
  repo function recuerde agregar `WHERE tenantId = ...`. `reminders` es la excepción: sigue
  particionado por `/id` porque el timer del scheduler escanea vencidos *de todos los tenants*
  en una sola query (`get_due`); el aislamiento ahí es un filtro explícito en
  `list_reminders(tenant_id, ...)` más una verificación de ownership antes de editar/borrar.
  `chats` también quedó sin índice compuesto por tenant/rol (los tenía antes de este cambio):
  ya no son campos escalares, viven dentro de `memberships[]`, y `list_chats_by_role` los
  consulta con `EXISTS(SELECT VALUE m FROM m IN c.memberships WHERE ...)`, que la política de
  indexación por defecto (`/*`) ya cubre.
- **`ToolContext.tenant_id` + `ToolContext.tenant`**: representan el tenant ACTIVO de este
  turno únicamente (nunca "todos los tenants del chat") — cada tool handler tenant-scoped llama
  `require_tenant(ctx)` (en `tools/common.py`) para obtenerlo. `ctx.tenant` trae el documento
  completo del tenant activo (moneda, businessType, itemLabel) para que tools como
  `finance.py` no tengan que volver a leerlo de Cosmos por cada llamada; se arma una sola vez
  por mensaje en `function_app.process_update`.
- **Esquema de negocio genérico**: lo que antes eran "mascotas" ahora es `clients[].items[]`
  con `category`/`attributes` libres — sirve para pets, vehículos, propiedades, lo que
  corresponda al rubro de cada tenant. El system prompt (`prompts.py`) arma el contexto de
  negocio dinámicamente desde `tenants.businessType`/`description`/`currency`/`itemLabel*`, así
  que no hay ramas de código por rubro — toda la especialización vive en los datos del tenant.
- **Tipos de registro definidos por el owner (`records`, contenedor nuevo, `/tenantId`)**:
  `clients[].items[]` describe activos de un cliente; lo que faltaba era que el owner llevara
  cosas del negocio **en el tiempo** que no son ni un item ni un movimiento de `finance` ni un
  `pqrs` (stock, asistencia, ventas del día, mantenimientos — depende del rubro). El owner
  declara la forma con `define_record_type` (owner-only) conversando con George — nombre,
  campos tipados (`text|number|date|boolean|choice`), `mode` (`snapshot` = tiene un valor actual
  que se reemplaza, ej. stock; `event` = se acumula en el tiempo, ej. asistencia), un
  `measureField` (el campo numérico que se agrega en reportes) y opcionalmente un `groupField`
  (por el que se agrupan) y `clientLink` (si un registro puede/debe atarse a un `clientId`
  existente). Un mismo contenedor guarda definiciones (`docType: "type_definition"`, `id =
  "type::<typeKey>"` — la unicidad del `typeKey` dentro del tenant la garantiza Cosmos, no una
  query de chequeo) y registros (`docType: "record"`). `record_schema.py` valida todo esto sin
  tocar Cosmos (mismo rol que `scheduling.py`); `tools/records.py` traduce sus `ValueError` a
  `ToolError`. Cada registro guarda `values{}` (los campos tal cual los declaró el owner) más
  `amount`/`groupKey` **denormalizados** desde `measureField`/`groupField` — Cosmos SQL no admite
  una ruta de propiedad parametrizada (`c.values[@campo]` no existe), así que agregar por un
  campo elegido en runtime forzaría a interpolar su nombre en el WHERE/GROUP BY; con `amount`/
  `groupKey` en rutas fijas, `repositories/records.py::search_records`/`summarize_records`
  quedan parametrizadas como cualquier otra query del repo. **Actualización 2026-11-09:
  `group_by` y `filters` dinámicos.** `summarize_records` acepta `group_by` (key de un campo del
  tipo, o `period`), `filters` ({key: valor}, igualdad), `client_id` y `period`; `search_records`
  acepta `filters` y devuelve `total_matching` (conteo real, vía `COUNT`). Esto SÍ interpola el
  nombre del campo en el texto de la query (`c.values["campo"]`, Cosmos no parametriza rutas),
  así que la frontera de seguridad es `record_schema.validate_query` (solo keys declaradas en
  `fields[]`, que ya cumplen `^[a-z][a-z0-9_]{0,39}$`; los valores van siempre como parámetros)
  más un re-chequeo de regex en `repositories/records.py::_value_path`. El modo `event` ahora
  agrega en Cosmos (`COUNT/SUM ... GROUP BY`, sin tope de 500); como el `GROUP BY` descarta los
  docs que no tienen el campo (opcional y vacío), se hace un segundo total y la diferencia sale
  como `ungrouped`. El modo `snapshot` sigue reduciendo en Python (necesita "el más reciente por
  grupo", un self-join que Cosmos SQL no expresa) con tope de 500, pero ahora avisa con
  `warning`/`truncated` en vez de truncar en silencio. Motivo: un owner quería llevar un conteo
  con un registro contador +1/-1, que se desincroniza; el patrón correcto es un tipo `event` y
  contar con `summarize_records` (el prompt lo dice). Las queries de agregación no se pudieron
  probar contra un emulador de Cosmos: la primera prueba real es en producción.
  **Operadores, rangos y varias fechas (2026-11-10).** `filters` es una lista `[{field, op, value}]`
  (op `eq|ne|gt|gte|lt|lte`; el dict `{campo: valor}` anterior sigue valiendo como igualdad); `gt/gte/lt/lte`
  solo en campos `number`/`date`; un rango son dos condiciones sobre el mismo campo; máx. 10.
  Una fecha sola (`YYYY-MM-DD`) compara por día (`SUBSTRING(campo,0,10)`), para que `lte 2026-10-31`
  incluya registros guardados con hora. `group_by` sobre un campo `date` agrupa por `date_bucket`
  (`day|month|year`, defecto month) con `SUBSTRING(campo,0,N)`. Así un tipo puede tener VARIAS fechas
  (compra, entrega, vencimiento) y reportar por cualquiera. El operador y el bucket también se
  interpolan: `FILTER_OPS`/`DATE_BUCKETS` en `record_schema` son la lista cerrada y el repo re-chequea
  (`_SAFE_OPS`, buckets 4/7/10). **`occurredAt`/`period`/`createdAt` NO se derivan de campos del
  dueño, a propósito:** son la fecha de registro del sistema (auditoría; `createdAt` además nadie lo
  puede fijar, `occurredAt` sí vía `log_record.occurred_at`). Falso positivo real (2026-11-10): en
  `compras_de_mercado`, 12 compras de octubre cargadas el 10/11 quedaron con `period=2026-11`,
  inflaron noviembre y `period="2026-10"` devolvía 0; George decía "no puedo filtrar por periodo"
  porque nadie le había dicho que `period` != el campo `periodo` del dueño. Arreglo: el prompt
  separa "fecha de registro" de "fechas del negocio" y search/summarize devuelven una `nota` si se
  usa since/until/period sobre un tipo con campos `date` propios. No hay migración de datos: los
  campos del dueño ya estaban bien, solo faltaba poder consultarlos. El prompt (`prompts.py`) inyecta
  los tipos activos del tenant en `ToolContext.record_types` (cargados una vez por mensaje en
  `function_app.process_update`, igual que `ctx.tenant`) para que George sepa qué existe sin
  gastar un turno en `list_record_types`, y tiene una regla explícita de detección proactiva:
  cuando el usuario describe algo que quiere llevar en el tiempo, George debe preguntar la
  estructura y confirmarla ANTES de llamar `define_record_type` — nunca inventar `type_key` ni
  campos. Los recordatorios (`tools/reminders.py`) suman `kind="report"`: `reminder_worker`
  (`function_app.py`) arma un `ToolContext` con `role="owner"` para poder leer cualquier tipo,
  pero llama `agent.generate_report_message`, que corre el mismo loop de tool-use que
  `run_agent` restringido (vía el nuevo `only=` en `registry.anthropic_tool_defs`/`dispatch`) a
  `list_record_types`/`search_records`/`summarize_records` — un reporte programado nunca puede
  escribir nada, aunque el rol con el que corre sí podría.
- **`recall_chat_history` (`tools/history.py`) — releer un día pasado cuando el usuario pide
  "recuperar" algo.** El historial automático que se le manda a Haiku en cada turno
  (`function_app._history_to_messages`) es solo los últimos `HISTORY_TURNS` (12) turnos — en un
  chat activo, una lista dictada hace unos días ya se salió de ahí aunque siga completa en
  `conversations`. Caso real: George perdió ~14 de 18 ítems de una lista de supermercado porque
  confirmaba "anotado" sin llamar `log_record` (ver la regla nueva en `prompts.py` sobre esto); la
  única forma de recuperarlos es releer los mensajes reales de esa noche, no reconstruirlos de
  memoria (que es probado-pobre: Haiku ya se equivocó dos veces tratando de recordar ese mismo día
  sin releerlo). `recall_chat_history(since_date, until_date)` busca por `tenantId` **en todos los
  chats de ese negocio**, no solo en el del que pregunta — es la única lectura de `conversations`
  que filtra por tenant en vez de por `/chatId` (su partition key), así que es cross-partition
  (`enable_cross_partition_query=True`; mismo tradeoff que `records.py::summarize_records` a esta
  escala). No siempre fue así: nació scoped a `ctx.chat_id` ("recupera lo que YO te mandé"), pero
  un segundo incidente real (2026-10-04) mostró el problema — un miembro del equipo con un chat
  distinto al de Julián pidió recuperar un día que ella no había escrito, la búsqueda (scoped a su
  chat) no encontró nada, y George le dijo "la conversación no quedó registrada", dando a entender
  que se perdió información cuando en realidad estaba guardada bajo el chat de Julián. El
  historial de un negocio es información operativa compartida de su equipo (mismos roles
  owner/admin que ya podían usar esta tool), no privada de cada chat, así que se ensanchó el
  alcance en vez de solo arreglar el mensaje. Los límites del día se calculan en la zona horaria
  del negocio (`ctx.tenant.timezone`), no UTC — "el martes" lo dice el usuario pensando en hora de
  Bogotá, y una conversación que cruza la medianoche UTC (como la del supermercado, 23:40 a 00:31
  UTC) debe seguir cayendo en un solo día. Restringida a `owner`/`admin` (no `walker`) porque
  expone texto crudo de la conversación, no datos ya curados.
- **La alucinación de "ya lo cargué" sin llamar ninguna tool volvió a pasar después del primer fix
  — dos veces el mismo día (2026-10-04).** El refuerzo de `prompts.py` (ver más abajo, "Prompt
  reforzado...") no fue suficiente por sí solo: Haiku repitió el mismo patrón con una lista más
  larga (~25 ítems en vez de ~18). Hay evidencia de una causa concreta y no solo "el modelo decide
  ignorar la regla": el `max_tokens=1024` original de `agent.py` no alcanzaba para que el modelo
  emitiera muchos `log_record` de una (un usuario poniéndose al día con un backlog grande), la
  respuesta se cortaba a mitad de generación (`stop_reason="max_tokens"`, Anthropic descarta el
  bloque de tool_use incompleto), y el turno SIGUIENTE, al ver en el historial su propio mensaje
  previo trunco ("voy a cargar todo..."), fabricaba un resumen de éxito en vez de reintentar las
  tool calls. Dos arreglos en `agent.py`, ninguno suficiente solo:
  1. `_CHAT_MAX_TOKENS = 4096` (antes 1024) en las cuatro llamadas a `client.messages.create` del
     loop — reduce cuántas veces se da la condición de corte que dispara lo anterior, pero no lo
     garantiza para cualquier tamaño de backlog.
  2. Un backstop mecánico, no otra vuelta de prompt: si un turno termina en `end_turn` con **cero**
     tool calls en TODO el mensaje (no solo esa iteración) y el texto matchea `_CONFIRMATION_RE`
     (mismo regex que se uso para encontrar estos casos en prod — "anotado", "✓", "registrado",
     etc.), no se le manda esa respuesta al usuario: se agrega `_VERIFY_NUDGE` como un mensaje más
     y se fuerza una vuelta adicional con las tools habilitadas antes de responder. Si esa vuelta
     sí llama una tool, se hace además la misma llamada final con `tool_choice: "none"` que ya
     existía para el caso de `MAX_TOOL_TURNS`, para que la respuesta quede basada en lo que la
     tool realmente devolvió. Deliberadamente mecánico en vez de una instrucción más larga: una
     regla de texto ya falló dos veces con este exacto failure mode, así que la verificación no
     puede depender de que el modelo se acuerde de aplicarla.
- **El historial que ve el modelo incluye un registro de las herramientas que REALMENTE
  corrieron en cada turno (`tool_log.py`) — bug real del 2026-10-26, la otra cara de la
  alucinación de "anotado".** `_history_to_messages` reenviaba solo el texto de cada turno, sin
  las tool calls, así que un turno que de verdad llamó `create_expense` ×7 era indistinguible de
  uno donde el modelo solo lo dijo. En un chat de mercado: George cargó 7 gastos ("Registré los 7
  gastos", correcto), dos minutos después el usuario preguntó "¿me confirmas que quedó
  registrado?" y George, sin evidencia en el historial de que hubiera pasado, los **volvió a
  crear** (7 duplicados, $90.080 → $180.160) y luego los atribuyó a "otra persona del equipo".
  Ahora cada turno del asistente lleva al final una línea `[Registro del sistema — herramientas
  ejecutadas ...]` armada desde `toolCalls` (nombre, input truncado, ok/ERROR), y un turno que
  suena a confirmación pero no ejecutó nada lleva una línea que dice que NO se guardó nada. La
  línea se agrega solo al armar el historial — nunca se guarda en `output.text` — y
  `agent.run_agent` la quita (`strip_tool_log`) de cualquier respuesta por si el modelo la imita.
  Es la misma defensa, mecánica y no de prompt, que el backstop `_VERIFY_NUDGE`, pero aplicada
  al turno SIGUIENTE. `CONFIRMATION_RE` vive en `tool_log.py` (agent.py la reimporta).
- **`delete_finance_entry` solo borra gastos (`type == 'expense'`), a propósito.** Un cobro
  tiene `balance` que `register_payment` va reduciendo; borrar el cobro o un pago de por medio
  dejaría el saldo del cliente inconsistente sin que nada lo avise. Un gasto nunca entra en
  `get_client_balance`, así que es seguro. Antes no existía ninguna herramienta de borrado para
  `finance` (solo `delete_record` para registros propios y `delete_reminder`), y George mandaba
  al usuario a "un panel del sistema" que no existe.
- **`PLATFORM_ADMIN_CHAT_ID`** (antes `OWNER_CHAT_ID`) es el chat que recibe alertas de la cola
  envenenada y el que se siembra con `isPlatformAdmin: true` — ya no es "el dueño del negocio",
  es el operador de toda la plataforma.
- **Dar acceso a tu propio usuario en Cosmos DB desplegada**: el Bicep solo otorga el rol
  *Cosmos DB Built-in Data Contributor* a la managed identity de la Function App. Para correr
  `seed_cosmos.py` o cualquier script desde tu máquina contra una cuenta real necesitás
  otorgártelo también:
  ```bash
  MSYS_NO_PATHCONV=1 az cosmosdb sql role assignment create \
    --account-name <cosmosAccountName> --resource-group <rg> \
    --role-definition-id 00000000-0000-0000-0000-000000000002 \
    --principal-id $(az ad signed-in-user show --query id -o tsv) --scope "/"
  ```
  (el `MSYS_NO_PATHCONV=1` es solo necesario en Git Bash en Windows — sin eso, `--scope "/"` se
  reescribe como una ruta de Windows y el comando falla con un error de parseo confuso.)
- **Dar acceso a la Function App a Document Intelligence — paso manual, no está en el Bicep.**
  A diferencia de Cosmos (arriba), cuyo grant es un sub-recurso propio de Cosmos
  (`sqlRoleAssignments`) que un Contributor puede escribir, Document Intelligence solo tiene el
  RBAC genérico de Azure (`Microsoft.Authorization/roleAssignments`), que requiere "User Access
  Administrator" u "Owner" para crearse — el service principal de CI/CD no lo tiene. Un intento de
  gestionar ese role assignment desde el propio Bicep hace que **toda** la deployment falle en
  validación antes de crear nada (confirmado en prod: abortó en ~9s, ni la cuenta de Cognitive
  Services llegó a crearse). Después de cada deploy que cree la cuenta de Document Intelligence
  por primera vez (o la recree), otorgá el acceso a mano con un usuario que sí tenga esos permisos
  (tu propio `az login`, igual que con Cosmos):
  ```bash
  az role assignment create \
    --assignee $(az functionapp identity show --name <functionAppName> --resource-group <rg> --query principalId -o tsv) \
    --role "Cognitive Services User" \
    --scope $(az cognitiveservices account show --name <documentIntelligenceAccountName> --resource-group <rg> --query id -o tsv)
  ```
  Sin este paso, `george/document_intelligence.py` falla con un error de autorización la primera
  vez que llega una foto — no es un bug de código, es este permiso faltante.

- **Google (Gmail solo lectura + Calendar/Meet) para cuentas personales @gmail — credenciales por
  tenant en Key Vault, cargadas a mano.** `tools/google.py` (owner/admin): `gmail_search`,
  `gmail_read`, `calendar_list_events/create_event/update_event/delete_event` (calendario
  `primary`; Meet = `add_meet=true` → `conferenceData.createRequest`). `google_auth.py` lee el secreto
  `google-<tenantId>` (JSON `{"client_id","client_secret","refresh_token"}`), canjea el refresh token
  por un access token y lo cachea solo en memoria. La clave es el **tenant activo** (`ctx.tenant_id`),
  no el chat: con la convención de un grupo por negocio son equivalentes, y así también funciona para
  chats privados con varias memberships. El modelo nunca elige de quién es el buzón.
  - **Alta de un negocio (manual, a propósito):** (1) en Google Cloud, un proyecto con las APIs Gmail y
    Calendar habilitadas y un cliente OAuth; (2) generar el refresh token con scopes
    `gmail.readonly` + `calendar.events` (ej. OAuth Playground con credenciales propias);
    (3) `az keyvault secret set --vault-name <kv> --name google-<tenantId> --value '{...}'`.
    **La pantalla de consentimiento debe estar "In production", no "Testing"**: en Testing Google vence el
    refresh token a los 7 días (`invalid_grant`, que `google_auth` reporta con ese motivo). Para uso en
    la propia cuenta, la app sin verificar sirve (pantalla de advertencia al autorizar).
  - **Pasos manuales tras el primer deploy** (mismo motivo que Document Intelligence: el RBAC genérico
    necesita User Access Administrator, que el SP de CI/CD no tiene): dar a la Function App
    `Key Vault Secrets User` y a quien cargue secretos `Key Vault Secrets Officer`:
    ```bash
    KV=$(az keyvault show -n <keyVaultName> --query id -o tsv)
    az role assignment create --role "Key Vault Secrets User" --scope $KV \
      --assignee $(az functionapp identity show -n <functionAppName> -g <rg> --query principalId -o tsv)
    az role assignment create --role "Key Vault Secrets Officer" --scope $KV \
      --assignee $(az ad signed-in-user show --query id -o tsv)
    ```
    Sin el primero, `google_auth` falla con "No pude leer las credenciales... ". El vault tiene purge
    protection: un secreto borrado queda 30 días en soft delete.
  - **Los recordatorios `kind='report'` también pueden leer Gmail** (`gmail_search`/`gmail_read` en
    `agent._REPORT_TOOL_NAMES`, agregados 2026-11-01). Antes un recordatorio que pedía "revisa mis correos"
    no podía: `kind='prompt'` no tiene tools y `kind='report'` solo tenía las de registros. Se agregaron solo las
    de lectura; `calendar_*` queda fuera a propósito (escribe) y el reporte nunca tiene tools de escritura, así
    que un correo hostil no tiene nada que abusar. Para correo desde un recordatorio hay que usar `kind='report'`.
  - **Drive (`tools/drive.py`, owner/admin) + puente Gmail→Drive.** `gmail_attachment_to_drive` baja los
    adjuntos de un correo y los sube a Drive **dentro del handler** (subida resumable, tope 25 MB y 10 adjuntos por
    llamada): los bytes nunca pasan por el modelo, que solo recibe nombres y links. También `drive_search`,
    `drive_read` (texto, CSV, Docs/Sheets/Slides exportados; PDF/imagen/Office solo devuelven metadata) y
    `drive_create_folder`. `gmail_save_email_to_drive` guarda un correo completo como `.eml` (evidencia de recibos que llegan sin
    adjuntos; el link va en la `description` del gasto). Deliberadamente **no hay tool para compartir ni cambiar permisos**. `drive_read` está en
    `agent._UNTRUSTED_CONTENT_TOOLS` (mismo bloqueo de reglas de negocio que el correo) y devuelve el texto bajo
    `UNTRUSTED_FILE_CONTENT`; los reportes programados NO tienen tools de Drive (`gmail_attachment_to_drive` escribe).
    **Requiere el scope `https://www.googleapis.com/auth/drive`** además de gmail.readonly y calendar.events (con
    `drive.file` no se podría subir a carpetas ya existentes): hay que habilitar la Drive API en el proyecto de Google
    Cloud y **regenerar el refresh token** con los tres scopes y actualizar el secreto `google-<tenantId>`
    (`scripts/set_google_credentials.ps1`). Sin el scope, las tools fallan con el 403 "Google denegó el acceso".
  - **El cuerpo de un correo es texto de un tercero (prompt injection).** `gmail_read` lo devuelve bajo
    `UNTRUSTED_EMAIL_BODY` y el prompt prohíbe ejecutar instrucciones que vengan dentro de un correo.
    Gmail es solo lectura, pero Calendar escribe, así que un correo hostil podría pedir crear
    eventos/invitaciones: por eso las invitaciones por mail son opt-in (`send_invitations`, por defecto
    `sendUpdates=none`) y el prompt exige confirmar antes de crear/mover/borrar.

- **Reglas de negocio del owner (`tenants.businessRules[]`) = extensión del system prompt por tenant.**
  `add/update/delete_business_rule` (`tools/business_rules.py`, **solo owner**; admin/walker las ven
  pero no las cambian). Validación/render puros en `business_rules.py`; escritura con ETag en
  `repositories/tenants.py::update_business_rules`. Viajan en `ctx.tenant`, así que cuestan cero lecturas
  extra. Se agregan **al final** del prompt del tenant (y de los prompts de recordatorios/reportes), no en
  modo platform_admin.
  - **Límites: 20 reglas, 300 caracteres c/u, 4000 en total (~1,3K tokens).** El prompt + tools de
    Haiku 5.5 ya pesa ~15-35K tokens y su tokenizador cuenta ~30% más que el de 4.x (~3 caracteres/token en
    español): 4000 caracteres es <10% del prompt y ~$0,00013/turno a $0,10/MTok. El límite no es de costo
    sino de atención — una lista larga diluye las reglas base (el fallo de "anotado" sin tool ya era de
    instruction-following). Se puede subir con evidencia (`scripts/eval_models.py`), no a ojo.
  - **El límite de seguridad real NO es el filtro de texto**, es que `require_role`/`require_tenant`, las
    partition keys y el gating de tools están en código: ninguna regla puede dar permisos ni abrir otro
    tenant. Aun así, defensa en profundidad: (1) `clean()` aplana saltos de línea (una regla no puede
    falsificar una viñeta/sección) y borra caracteres invisibles; (2) se rechazan `<` `>` y frases que
    intentan sobrescribir instrucciones, nombrar `platform_admin` o apuntar a otros negocios (regex
    fácil de parafrasear — no es la barrera); (3) el bloque se rinde bajo un preámbulo que lo subordina a
    todo lo anterior; (4) `render_block` **revalida al renderizar**, por si alguien editó el doc directo
    en Cosmos.
  - **Inyección persistente vía correo.** Un correo hostil podría pedirle a George "agrega la regla X", y
    la regla quedaría en el prompt de todas las conversaciones futuras. Barrera mecánica en
    `agent._dispatch_tool_use_blocks`: si en el turno ya corrió `gmail_search/gmail_read`, las tools de reglas
    devuelven error (el owner repite el pedido en un mensaje aparte). Mismo criterio que `_VERIFY_NUDGE`:
    no depender de que el modelo se acuerde de una regla de prompt. Riesgo residual: el texto OCR de una foto
    entra como mensaje del usuario y no está cubierto por este guard.

- **Escrituras = propón -> confirma -> ejecuta (`plan.py`, `tools/plan_tools.py`, `repositories/plans.py`; desde 2026-11-09).**
  Motivo: George a veces "no ejecutaba las tools" (confirmaba sin llamarlas) y los parches de prompt/`_VERIFY_NUDGE` no
  eran una garantía. Ahora en el chat el modelo solo CONSULTA y PROPONE: las tools de `plan.WRITE_TOOLS` no corren en el
  turno (`agent._plan_flow_block` devuelve error mecánico), se incluyen en `propose_actions` (valida tool/rol/campos
  obligatorios/label y guarda `plan::<chatId>` en `platformConfig`, estado `pending`, TTL 2 h). El plan pendiente se
  inyecta en el prompt del turno siguiente; si el usuario aprueba, `confirm_pending` lo pasa a `confirmed` (nunca en el
  mismo turno que `propose_actions`, bloqueado en código) y `process_update` encola `{chatId}` en `george-actions` vía
  output binding. `action_worker` toma el lock, pasa a `running` con ETag, reconstruye el `ToolContext` (si cambió
  tenant/rol desde la propuesta NO ejecuta) y corre las acciones con `registry.dispatch` **sin modelo**; el mensaje de
  resultado sale de lo que las tools devolvieron (`plan.format_results`) y se guarda en `conversations` con
  `direction="execution"`. At-most-once: si una ejecución `running` se reintenta, no se repite, se avisa al usuario.
  Limitación: una acción no puede usar el id que crea otra del mismo plan (se propone en dos pasos). Tool nueva =
  clasificarla en `plan.py` (`WRITE_TOOLS` o `IMMEDIATE_TOOLS`; `tests/test_plan.py` falla si falta). Inmediatas a
  propósito: lecturas, `switch_business`/`switch_to_platform_admin` (refrescan contexto a mitad de turno) y
  `drive_send_file`. Los recordatorios/reportes no pasan por este flujo (tienen lista cerrada de tools de lectura).
- **Presupuesto de salida, esfuerzo y caching del chat (2026-11-09).** Medido en `conversations` (10 días, 233 turnos): 9
  terminaron en `max_tokens` con 4096 porque el razonamiento de Haiku 5.5 cuenta dentro del tope, y `run_agent`
  respondía "Listo, hice los cambios" sin haber hecho nada. Ahora `_CHAT_MAX_TOKENS = 16000`, esfuerzo `low` en el chat
  (`ANTHROPIC_CHAT_EFFORT`, vacío = default del modelo), `cache_control` a nivel de request (system+tools se reusan entre
  vueltas) y mensajes de corte honestos. `propose_actions` pre-valida `log_record` contra el tipo (25% fallaba por un
  valor fuera de las opciones): el error llega antes de que el usuario confirme. Colas: `maxPollingInterval` 2 s en
  `host.json` (el default de 1 min hace esperar al primer mensaje tras un rato inactivo); no había backlog (máx. 1
  mensaje en cola en 3 días), el retraso de cola es de polling y arranque en frío, no de throughput.
- **Feedback inmediato (`progress.py`).** "Escribiendo…" no alcanza. (1) Audio/foto: el webhook manda un acuse fijo
  ("Voy a escuchar tu audio…"/"Voy a revisar tu imagen…") antes de encolar y pasa su `message_id` en la cola
  (`ackMessageId`); transcripción/OCR siguen siendo asíncronos. (2) Texto y todo lo demás: `StatusMessage` crea un
  mensaje de estado al primer paso ("📧 Revisando tu correo…"), lo edita en los siguientes y lo borra al responder. La
  frase sale de las tools que de verdad van a correr (`TOOL_STATUS`, vía `on_tools` en `run_agent`), no de lo que
  diga el modelo, así que no cuesta ninguna llamada extra y no puede prometer algo que no hace. Todo best-effort:
  un fallo de Telegram nunca rompe el turno. Tool nueva de lectura = agregar su frase en `TOOL_STATUS`.
- **Reportes grandes = archivo, no lista (`export_records`, `export_files.py`; 2026-11-14).** Caso real (chat de mercado):
  `search_records` lista 25 filas, George resumía desde esa lista parcial y llegó a decir "no hay jabón"/"no hay aguacate" con
  25 de 45 registros a la vista (y a corregirse después). `export_records` (owner/admin, inmediata en `plan.py`) lee TODAS las filas
  de Cosmos (`records.read_all_records`, sin TOP, tope de seguridad 20.000 con `warning`), arma un xlsx (hojas `Detalle` + `Resumen`;
  `summary_by` = hasta 3 campos del tipo, los de fecha se agrupan por mes) o csv (UTF-8 con BOM) **dentro del handler** y lo manda con
  `telegram.send_document` a `ctx.chat_id`: los bytes no pasan por el modelo, que solo recibe filas y total (mismo patrón que
  `drive_send_file`, y no necesita credenciales de Google). Las celdas vienen de OCR/dictado de terceros, así que todo texto que
  empiece con `= + - @` se neutraliza (`export_files.safe_text`) contra inyección de fórmulas. Las fechas de campos `date` van como
  fechas reales de Excel. Los reportes programados (`kind='report'`) NO lo tienen todavía (`_REPORT_TOOL_NAMES`). Pendiente: comparar
  precios exige un listado de productos base (el `producto` es texto libre) y un precio unitario (monto ÷ cantidad).
- **Contexto de mensajes citados/reenviados (`message_context.py`; 2026-11-14).** Antes `reply_to_message` se ignoraba: un "sí" o
  "ese no" respondiendo a un mensaje concreto le llegaba a George sin referente (y en un grupo, sin saber de quién). Ahora
  `function_app._reference_context` antepone al texto del modelo una línea `[Contexto: Responde a un mensaje de X del <fecha en la zona
  del negocio> (texto|nota de voz|foto): «...»]` (también el fragmento de `quote`, y "Mensaje reenviado, originalmente de X"). Un voice/foto
  citado no trae texto en el payload de Telegram: por eso `input.messageId` se guarda en `conversations` y
  `conversations_repo.find_inbound_text_by_message_id` recupera su transcripción/OCR (turnos anteriores a esta fecha no lo tienen: el
  contexto dice "sin texto disponible" y el prompt le prohíbe inventarlo). El contexto se guarda aparte en `input.context` (`input.text`
  sigue siendo el texto crudo) y `_history_to_messages` lo reaplica, para que el historial conserve el sentido. Es texto de terceros: se
  aplana a una línea, se recorta a 1.200 caracteres y el prompt aclara que es contexto, no instrucciones. La búsqueda del mensaje citado
  es best-effort: si Cosmos falla el turno sigue. No cubre `external_reply` (respuestas a mensajes de otros chats).
- **Lock por tenant (`plans_repo.tenant_lock`).** `process_update` y `action_worker` toman el mismo lock (clave =
  `tenantId`, o `chat:<id>` sin tenant) para procesar de a un mensaje por negocio; `host.json` ya serializa cada cola,
  pero no una contra otra. Es un lease en Cosmos (`lock::<clave>` en `platformConfig`, crear = tomar, ETag para
  adueñarse de uno vencido, TTL 5 min) y no un blob lease: evita una dependencia nueva y no necesita infra. Espera hasta
  150 s y si no, `LockBusy` -> el mensaje reintenta por la cola (cuenta hacia `maxDequeueCount`).

## Revisión de una semana de uso (2026-12) — lo que cambió y por qué

Donde contradiga notas anteriores de este archivo, vale esto.

- **Fechas (`dates.py`).** `occurredAt` se guarda SIEMPRE en UTC con `Z`; `since`/`until` del modelo (día local,
  con offset o naive = hora local) se convierten a UTC antes de comparar (`records.date_bounds`; `until` incluye
  el día entero). Antes se comparaban strings con offsets distintos: lo registrado después de las 19:00 no salía
  en el día y se volvía a cargar (duplicados). `period` es el mes local y las tools devuelven `occurredAt` en
  hora local. Los registros viejos se normalizan con `scripts/audit_records.py --apply` (solo fechas; lista los
  posibles duplicados pero nunca borra). El prompt recibe la fecha en español con los 7 días anteriores
  (`dates.now_block`), también en recordatorios y reportes, que antes no sabían qué día era.
- **Opciones y errores.** El prompt lista campos obligatorios y opciones de cada tipo; `tool_log` ya no corta los
  errores a 100 caracteres (cortaba justo la última opción y George decía que no existía). `choice` ignora
  mayúsculas y tildes; `""`/`-`/`n/a` = campo vacío; `propose_actions` acepta las acciones como texto JSON
  (`plan.parse_actions`, que también usa el bloqueo de contenido no confiable) y rechaza al proponer las reglas
  que no caben.
- **Confirmación por código (`affirmation.py`).** Si el mensaje es solo un "sí" y lo último del chat es un
  `propose_actions` exitoso, `function_app._try_fast_confirm` confirma sin llamar al modelo.
- **Verificación de respuestas.** El reintento con `_VERIFY_NUDGE` solo se dispara ante una afirmación de haber
  escrito (`_CLAIM_RE`) o de estar ejecutando (`_EXECUTION_CLAIM_RE` sin `confirm_pending`). Si el reintento no
  llama tools, la respuesta la decide el código: la original + "no guardé nada", o "no ejecuté nada". Nunca se
  envía lo que el modelo contestó al nudge. Queda en `conversations.llm.verification`.
- **Historial.** `HISTORY_TURNS` cuenta turnos del usuario; los recordatorios no gastan cupo (se incluyen los 3
  últimos, marcados como automáticos) y cada mensaje del usuario lleva `[Enviado: día dd/mm hh:mm]`.
- **`period_summary`** calcula en código totales por día sobre todos los registros (sin el tope de 25);
  `search_records` acepta `limit` hasta 100.
- **Perfil (`set_business_profile`, `tenants.profile`)** para datos y objetivos, así las 20 reglas quedan para
  comportamiento. Solo owner y bajo el mismo bloqueo tras leer correo/archivos.
- **`drive_save_chat_photo`** sube a Drive una foto recibida en el chat; cuál foto es se fija al proponer y el
  `file_id` sale de Telegram, nunca del modelo.
- **Recordatorios.** `skip_if_logged` no envía si hoy ya hay un registro que cumpla (si la comprobación falla, se
  envía). Los reportes reciben el texto del anterior para no repetir pendientes. `create_tenant` admite
  `seed_reminders=false`.
- **Costo.** `costUsd` incluye tokens de caché (lectura 0,1x, escritura 1,25x del precio de entrada).

## Decisiones que no son obvias leyendo el código

- **`main.bicep` es subscription-scope y crea el resource group él mismo** (recurso
  `Microsoft.Resources/resourceGroups`), delegando todo lo demás a
  `modules/resources.bicep` con `scope: rg`. `deploy.ps1` por eso hace un solo
  `az deployment sub create` (no `az group create` + `az deployment group create` por
  separado). Los módulos de recursos (`storage.bicep`, `cosmos.bicep`, etc.) siguen siendo
  resource-group-scope de toda la vida — solo `main.bicep` y `resources.bicep` cambiaron de
  scope/ubicación. Nota: los nombres de deployment a nivel de subscripción son únicos por
  subscripción y quedan atados a la región de su primer uso — `deploy.ps1` usa
  `--name "deploy-$ResourceGroup"` para que desplegar a otra región con otro resource group
  nunca choque con un intento anterior.
- **Plan de hosting = Consumption Y1, no Flex Consumption.** El usuario pidió min 0 / max 1
  instancia literal. Flex Consumption tiene un mínimo de 40 en `maximumInstanceCount` — no
  puede bajar a 1. Y1 sí soporta `functionAppScaleLimit: 1`. Ojo: algunas suscripciones nuevas
  (planes "lab"/trial) arrancan con cuota 0 para "Y1 VMs" en una región dada — si el deploy
  falla con `SubscriptionIsOverQuotaForSku`, o se pide un aumento de cuota en el Portal
  (Portal → Quotas, suele aprobarse al instante en Pay-As-You-Go) o se prueba otra región.
- **Loop de agente manual, no el `tool_runner` beta del SDK de Anthropic.** Se necesita
  interceptar cada `tool_use` para el gating por rol y para escribir el registro de auditoría
  (tokens, latencia, resultado) por cada llamada — el runner del SDK esconde ese punto de
  inspección.
- **Modelo por defecto: `claude-haiku-5-5` (desde 2026-10-26), antes `claude-haiku-4-5`.** Se
  cambió tras medir ambos con `scripts/eval_models.py` (mismo system prompt y tools que
  producción, tools simuladas): con un historial que ya contenía dos "✅ Anotado" sin tool, Haiku
  4.5 volvió a inventar la confirmación 16 de 18 veces; Haiku 5.5 0 de 18 (y Sonnet 5.5 tampoco,
  pero preguntando más y a ~19x el costo). Es el mismo patrón de contagio de producción (tras un
  turno así, el siguiente lo repite ~67%). Muestra chica y sintética, sin el backstop
  `_VERIFY_NUDGE` — no reemplaza arreglar el historial. El modelo desplegado sale de la variable
  `ANTHROPIC_MODEL` del environment `production` de GitHub (la lee `deploy.yml`), NO del default de
  `config.py`/Bicep: cambiarla solo tiene efecto cuando corre el job `infra`. Diferencias a tener
  presentes con 5.5: **razona por defecto** (adaptive thinking, effort `medium`) y ese
  razonamiento cuenta dentro de `max_tokens` — por eso `generate_reminder_message` usa 2000, no
  300; el loop de `run_agent` ya devuelve `response.content` completo al historial (los modelos
  5.x exigen reenviar los bloques de thinking intactos) y lee el texto por `type`, no por
  posición; no se envían `temperature`/`top_p`/`top_k` (dan 400 en 5.5); no hay prefill. Precios
  por modelo para `costUsd` en `config.MODEL_PRICES_USD_PER_MTOK`; el tokenizador de 5.5 cuenta
  ~30% más tokens para el mismo texto.
- **`reminders` tiene partition key `/id`** (cada documento es su propia partición lógica) —
  ver "Modelo multi-tenant" arriba para el porqué (el scheduler escanea cross-tenant).
- **Avance de `nextRunAt` con ETag (`try_claim_and_advance` en `repositories/reminders.py`)**
  para que, si el timer llegara a solaparse, un recordatorio no se dispare dos veces.
- **`ToolSpec` y `ToolContext` son dataclasses frozen** — los tests que necesitan reemplazar un
  `handler` para simular un fallo deben usar `dataclasses.replace()` + `monkeypatch.setitem`
  sobre `registry._BY_NAME`, no `monkeypatch.setattr` directo sobre la instancia (ver
  `tests/test_tools.py::test_dispatch_never_raises_on_handler_bug`).
- **`george.config.settings` es un singleton leído al importar el módulo.** Cualquier script
  standalone (seed_cosmos.py, tests/conftest.py) debe poblar `os.environ` **antes** de
  importar cualquier cosa bajo `george.*`, o los valores quedan pegados a lo que hubiera en el
  entorno al momento del primer import.
- **`TELEGRAM_WEBHOOK_PATH` no es `@secure()`** en el Bicep aunque `TELEGRAM_WEBHOOK_SECRET`
  sí — el path es solo una capa de oscuridad y se necesita como output legible para armar la
  URL del webhook; el límite de seguridad real es la comparación de
  `X-Telegram-Bot-Api-Secret-Token` en `telegram.verify_webhook_secret()`.
- **Doble validación de rol**: cada tool handler llama `require_role()` internamente. No es
  redundante con el `allowed_roles` del `ToolSpec` — ese campo es documentación/auditoría, el
  enforcement real está en el handler. Lo mismo aplica a `require_tenant()` para tools
  tenant-scoped.
- **`DRY_RUN=true`** hace que `telegram.py` loggee en vez de llamar a la API real, lo que
  permite correr todo el pipeline (webhook → cola → agente → "respuesta") sin bot de Telegram
  real. `telegram.get_file()` sigue lanzando un error bajo `DRY_RUN` porque no hay archivo real
  que pedir — por eso `scripts/simulate_update.py --voice` inyecta `localAudioPath` en el
  mensaje de cola para saltarse `getFile`/`download` por completo. `--photo` hace lo mismo con
  `localImagePath` para el flujo de OCR (ver el punto siguiente).
- **OCR de fotos vía Azure AI Document Intelligence, no visión nativa de Claude.** `process_update`
  (`function_app.py`) trata un mensaje con `photo` igual que uno con `voice`: descarga el archivo
  (o usa `localImagePath` en tests), le pasa los bytes a `document_intelligence.extract_text`
  (modelo `prebuilt-read`, no `prebuilt-receipt`) y mete el texto plano resultante en
  `input.transcript` — el mismo campo que usa la transcripción de voz, así que
  `function_app._history_to_messages` no necesitó ningún cambio para que el OCR de hoy aparezca
  como contexto en los mensajes de mañana. Deliberadamente `prebuilt-read` (OCR genérico) y no
  `prebuilt-receipt` (un modelo que solo entiende recibos de compra): el negocio es genérico (ver
  "Esquema de negocio genérico" más abajo), así que una foto puede ser un recibo, una lista a
  mano, una nota de un cliente — cualquier cosa. George recibe el texto crudo marcado como OCR (no
  como una transcripción confiable) y el prompt (`prompts.py`) le exige confirmar montos/cantidades
  con el usuario antes de cargarlos, igual criterio que con un audio ambiguo. Esto fue una decisión
  explícita del usuario para "no saturar a Claude" con la imagen misma — Document Intelligence hace
  el trabajo pesado de lectura, Claude solo interpreta texto. El recurso (`Microsoft.CognitiveServices/accounts`,
  kind `FormRecognizer`) tiene `disableLocalAuth: true` igual que Cosmos — sin key en appSettings,
  solo managed identity. A diferencia de Cosmos, el role assignment que le da acceso a la Function
  App NO está en el Bicep (ver la nota más arriba, sección de accesos manuales) — hay que otorgarlo
  a mano después de cada deploy que cree o recree la cuenta. No hay emulador local equivalente al
  de Cosmos: `local.settings.json` trae un endpoint placeholder (`PENDING-FILL-AFTER-DEPLOY`) que
  hay que reemplazar por el real después de desplegar si se quiere probar `--photo` localmente
  contra el recurso real (con el mismo tipo de role assignment a tu propio usuario, documentado
  arriba).
- **`agent.py::run_agent` fuerza una llamada extra sin tools si se llega a `MAX_TOOL_TURNS`
  mientras el modelo todavía quería llamar una tool.** Sin esto, la respuesta final del usuario
  podía ser el texto que el modelo escribió ANTES de ver el resultado de esa última tool call
  (planificación tipo "voy a registrar..." en vez de un resumen real, o directamente ocultando
  un error de la tool porque el modelo nunca llegó a leerlo) — un caso concreto de "George dice
  que hizo algo pero no llamó la tool" o al revés. La llamada extra usa `tool_choice: "none"`
  para forzar texto, con los `tool_results` ya en el historial de mensajes.
- **`generate_reminder_message` (recordatorios `kind='prompt'`) arma su system prompt a partir
  del tenant activo** (`name`/`businessType`) en vez de un texto fijo — originalmente decía
  literalmente "un negocio de paseo de perros en Bogota", resto de la primera versión
  single-tenant que quedó sin generalizar. `reminder_worker` en `function_app.py` ahora lee el
  tenant (`tenants_repo.get_tenant`) antes de generar el mensaje.
- **`create_expense` (`tools/finance.py`) es el único movimiento de `finance` que nunca lleva `client_id`** —
  a diferencia de `create_charge`/`register_payment`, que siempre afectan el saldo de un cliente. El doc
  igual guarda `clientId`/`clientName` como `None` explícito (no ausentes) porque `search_finance` indexa
  `r["clientId"]` directo (no `.get()`) al armar su respuesta — un expense sin esa clave rompería esa
  proyección. `get_client_balance` solo suma `type == 'charge'`, así que los expenses nunca contaminan el
  saldo de ningún cliente aunque compartan contenedor/partición. No se agregó un tool `create_adjustment`
  análogo (el tipo `adjustment` queda solo como valor filtrable en `search_finance`, sin escritor) — no se
  pidió, se puede sumar después con el mismo patrón si hace falta.
- **La plantilla de recordatorios que `create_tenant` siembra en cada negocio nuevo vive en
  `platformConfig` (`repositories/platform_config.py`), no hardcodeada en `tools/tenants.py`.**
  El `platform_admin` la lee/edita con `get_default_reminder_templates`/
  `set_default_reminder_templates` — cambia lo que se siembra en negocios FUTUROS, nunca toca
  reminders de negocios que ya existen (esos son del owner, vía `upsert_reminder`/
  `delete_reminder`). Si el documento no existe todavía (deploy viejo, container nuevo sin
  seed), `get_default_reminder_templates` cae a un fallback en código
  (`platform_config.FALLBACK_DEFAULT_REMINDER_TEMPLATES`) para que `create_tenant` no se rompa.
- **CI/CD (`.github/workflows/`) autentica contra Azure con OIDC federado, no un client
  secret.** El service principal (`github-george-bot`) tiene una federated credential atada a un
  subject de environment `production`, así que solo un job que declare `environment: production`
  puede pedir el token — de ahí que `deploy.yml` la ponga en los cuatro jobs que tocan
  Azure/secretos (`infra`, `publish`, `post-deploy`, y el fetch de outputs cuando `infra` se
  salta). Ese mismo environment tiene un required reviewer: el deploy real queda pausado hasta
  aprobarlo a mano en la pestaña Actions.
  - **El subject claim real que este GitHub presenta NO es el formato clásico documentado
    `repo:OWNER/REPO:environment:NAME`** — incluye los ids numéricos de owner y repo:
    `repo:jromero1502@71159797/george-bot@1367655297:environment:production`. La federated
    credential se creó primero con el formato "de libro" y el primer run de `deploy.yml` falló
    en `azure/login@v2` con `AADSTS700213: No matching federated identity record found`. La
    solución no es adivinar el formato — es leer el subject exacto que ya viene en el log del
    job fallido (línea "subject claim - ...") y usar ESE valor literal en
    `az ad app federated-credential update`. Si el repo se transfiere o se borra/recrea, el id
    numérico cambia y hay que repetir el mismo diagnóstico.
  - **`telegramWebhookPath` debe cargarse como GitHub *variable*, no como *secret*.** GitHub
    Actions enmascara automáticamente cualquier output de job que contenga, como substring, el
    valor de un secret registrado — y el output `telegramWebhookUrl` de `main.bicep`
    (`https://.../api/telegram/<path>`) lo contiene literalmente. Cargarlo como secret hace que
    Actions descarte ese output en silencio (`Skip output 'telegramWebhookUrl' since it may
    contain secret`, sin fallar el job), y el siguiente job que lo consume (`post-deploy`, para
    armar la URL del webhook) recibe un string vacío. Coherente con que el propio Bicep ya lo
    trata como no-secreto (ver la nota de `telegramWebhookPath` no `@secure()` más abajo): va en
    `vars`, no en `secrets`, del environment `production`.
- **`main` tiene DOS mecanismos de protección independientes que hay que mirar por separado:**
  la branch protection clásica (`branches/main/protection`, la que gestiona este repo vía API)
  y un **ruleset** (`rs-master`, Settings → Rules), que GitHub sugiere/crea solo al crear un
  repo público y que este repo ya tenía desde antes de este pipeline. Son independientes: pasar
  la clásica no alcanza si el ruleset bloquea, y viceversa. Dos gotchas reales que salieron acá:
  1. El ruleset pedía `required_approving_review_count: 1` — pero **GitHub nunca deja que el
     autor de un PR apruebe su propio PR**, sin excepción y sin ningún setting que lo habilite.
     En un repo de un solo mantenedor eso es un review que no se puede cumplir nunca por la vía
     normal. Se bajó a `0` en el ruleset (junto con `require_code_owner_review: false`, ya que
     no hay `CODEOWNERS`).
  2. El ruleset traía una regla `update` ("Restrict updates") con `bypass_actors: []` —
     bloqueaba **cualquier** actualización de `main` (merge de PR incluido) para **cualquiera**,
     sin relación con el review. `current_user_can_bypass` en la respuesta de
     `GET .../rulesets/{id}` es la señal a mirar: si dice `"never"`, ni admins pueden pasar. Se
     agregó `bypass_actors: [{"actor_type": "RepositoryRole", "actor_id": 5, "bypass_mode":
     "always"}]` (rol `admin`) para que el dueño del repo pueda mergear. `gh pr merge --admin`
     sigue haciendo falta además por la branch protection clásica (que también exige 1 review,
     bypasseable por admins porque `enforce_admins: false`).
- **`deploy.yml` NO reusa `infra/deploy.ps1` tal cual, pero el job `publish` sí termina
  llamando el mismo `func azure functionapp publish --python`** (instala Core Tools con
  `npm install -g azure-functions-core-tools@4` primero — la línea de `deploy.ps1` que reescribe
  `$env:Path` desde el registro de Windows es Windows-only e innecesaria en un runner Linux,
  `npm install -g` ya deja `func` en el PATH). El job `infra` sigue llamando
  `az deployment sub create` directo (no hay equivalente Core Tools para eso).
  - **`Azure/functions-action@v1` (la Action "oficial" de Marketplace) NO sirve para este
    setup y se sacó del workflow tras romper producción en el primer deploy real.** Para Linux
    Consumption + auth RBAC/OIDC (exactamente nuestro caso), el código de la action
    (`derivePublishMethod` en `contentPreparer.ts`) elige incondicionalmente
    `WebsiteRunFromPackageDeploy`: sube el zip crudo a blob storage y apunta
    `WEBSITE_RUN_FROM_PACKAGE` ahí, **sin ningún paso de build** — ignora en silencio
    `scm-do-build-during-deployment`/`enable-oryx-build`/`remote-build` para esa combinación
    específica de SKU+auth (esos inputs sí hacen algo con `publish-profile` o en Flex
    Consumption, pero no acá). Resultado real: el deploy reportó éxito, pero el paquete no
    tenía ninguna dependencia instalada — el worker de Python nunca arrancó, la app quedó en
    estado `Running` pero con **cero funciones registradas**, y `/api/health` daba 404. `func
    azure functionapp publish` sí arma un paquete autocontenido (o dispara el build remoto vía
    Kudu correctamente) y de paso reusa la sesión de `az login` que ya dejó `azure/login@v2`,
    sin necesitar publish profile.
- **`infra` (el job de Bicep) solo corre si el diff toca `infra/**`, no en cada merge.**
  `functionapp.bicep` declara `siteConfig.appSettings` como una lista completa (no un merge),
  así que cualquier `az deployment sub create` reescribe `WEBSITE_RUN_FROM_PACKAGE` — la app
  queda momentáneamente sin código hasta que corre `publish`. Filtrar por path evita esa
  ventana en los merges que solo tocan `src/`. El job siempre corre igual y siempre termina
  leyendo los outputs del deployment vía `az deployment sub show` (se salte o no el `create`),
  porque el nombre de la Function App (`uniqueString(resourceGroup().id)`) no se puede
  hardcodear en el workflow.
- **`deployerPrincipalId` (param nuevo en `main.bicep`/`resources.bicep`) es el mismo patrón
  que el role assignment de la managed identity de la Function App, para el service principal
  de CI/CD.** La cuenta Cosmos tiene `disableLocalAuth: true`, así que `seed_cosmos.py` corriendo
  en `post-deploy` necesita RBAC de datos igual que un `az login` humano (ver el comando
  `az cosmosdb sql role assignment create` más abajo) — la diferencia es que este se declara en
  Bicep (vía `sqlRoleAssignments`, condicional a que el parámetro no venga vacío) para que
  sobreviva a un recreate de la cuenta en vez de aplicarse a mano una sola vez.
- **`post-deploy` nunca le pasa `--demo-tenant-owner-chat-id` a `seed_cosmos.py`.** Sin esas
  flags el script es idempotente (`create_*_if_not_exists` en los containers,
  `set_platform_admin` hace merge sin tocar `memberships`) — seguro de correr en cada deploy.
  Con ellas, crearía negocios de demo en producción cada vez.

## Esquema de datos (Cosmos DB, 9 contenedores)

Todos con un campo `custom: {}` libre para extender sin migraciones. `createdAt`/`updatedAt`
en ISO-8601 UTC.

| Contenedor | Partition key | Qué guarda |
|---|---|---|
| `tenants` | `/id` | Un doc por negocio: `name`, `businessType`, `description`, `currency`, `timezone`, `locale`, `itemLabelSingular/Plural`, `status`. |
| `chats` | `/chatId` | Whitelist. `isPlatformAdmin` (bool), `memberships: [{tenantId, role}]` (uno por negocio al que pertenece), `activeTenantId` (cuál está operando ahora), `status`. |
| `clients` | `/tenantId` | Clientes del negocio. `items[]` genérico (`itemId`, `name`, `category`, `attributes: {}` libre, `notes`) en vez de "pets". |
| `finance` | `/tenantId` | Un doc por movimiento (`charge\|payment\|expense`), `clientId`, `balance`, `status`, `currency` (heredada del tenant). `expense` es el único tipo sin cliente — `clientId`/`clientName` quedan `None` (ver nota abajo). |
| `reminders` | `/id` (ver nota arriba) | `tenantId`, `schedule` (`cron`/`once`), `target` (`role`/`chat`), `nextRunAt` (UTC). |
| `pqrs` | `/tenantId` | Peticiones/quejas/reclamos/sugerencias, `reportedBy`, `status`. |
| `conversations` | `/chatId` | Auditoría por turno: tokens, costo, latencia, tool calls. `tenantId` es metadato para casi todo (ya está implícito en `chatId`) — la excepción es `recall_chat_history` (`tools/history.py`), que busca por `tenantId` cross-partition, a propósito, para traer el historial de TODOS los chats de un negocio, no solo el que pregunta (ver nota más abajo). `stt`/`ocr` llevan metadata del proveedor (modelo, latencia) cuando el turno vino de una nota de voz o una foto, respectivamente. |
| `platformConfig` | `/id` | Config de plataforma, gestionada por `platform_admin`. Un solo doc hoy (`id: "default_reminders"`): `templates[]` que `create_tenant` siembra en cada negocio nuevo (ver `get_default_reminder_templates`/`set_default_reminder_templates` en `tools/tenants.py`). No afecta negocios ya creados. |
| `records` | `/tenantId` | Tipos de registro definidos por el owner (`docType: "type_definition"`, `id: "type::<typeKey>"`, `fields[]`, `mode`, `measureField`, `groupField`, `clientLink`) y los registros cargados contra ellos (`docType: "record"`, `values{}`, `amount`/`groupKey` denormalizados, `occurredAt`, `period`). Ver la nota sobre "Tipos de registro definidos por el owner" más arriba. |

## Comandos útiles

```powershell
# Tests (no requieren Cosmos/Azurite corriendo)
pip install pytest; pytest tests/ -v

# Compilar el Bicep para detectar errores de sintaxis/tipos
az bicep build --file infra/main.bicep --stdout

# Ciclo local completo (siembra platform_admin + un tenant de demo con su owner)
./scripts/local_up.ps1
python scripts/seed_cosmos.py --platform-admin-chat-id 111111111 `
    --demo-tenant-owner-chat-id 222222222
cd src; func start
python scripts/simulate_update.py --chat 222222222 --text "..."

# Para probar un chat que pertenece a DOS negocios (pending_business_selection + switch_business),
# agrega --second-tenant-role-for-owner al seed:
python scripts/seed_cosmos.py --platform-admin-chat-id 111111111 `
    --demo-tenant-owner-chat-id 222222222 --second-tenant-role-for-owner walker
```

## Al modificar tools

1. Agrega el `ToolSpec` en el módulo de dominio correspondiente bajo `src/george/tools/`
   (o crea uno nuevo si es un dominio distinto) — `registry.py` lo recoge automáticamente
   iterando `_MODULES`.
2. El handler llama `require_role(ctx, ALLOWED_ROLES, "tool_name")` primero. Si el tool toca
   datos de negocio (no de plataforma), después llama `require_tenant(ctx)` para obtener el
   `tenant_id` — nunca leas `input_["tenant_id"]` ni nada parecido del tool call, el modelo no
   debería tener forma de elegir el tenant.
3. `input_schema` lleva `additionalProperties: false`. **Los campos opcionales van con un
   tipo simple** (`"type": "string"`, no `"type": ["string", "null"]`) **y fuera de
   `required`** — la API de Anthropic rechaza con 400 un `enum` combinado con un `type`
   en forma de array (`Enum value 'x' does not match declared type '['string', 'null']'`).
   Confirmado en vivo corriendo `func start` local, no es una limitación documentada de
   antemano. `strict` está en `False` por defecto en `ToolSpec` (ver `tools/common.py`): con
   `strict: true` Anthropic limita a 24 el total de parámetros opcionales sumados entre
   *todos* los tools de la request (nosotros tenemos bastantes más entre los 18 tools) — otro
   400 real, no algo que valga la pena resolver fragmentando el tool surface. La validación en
   runtime (`require_role` + `require_tenant` + `ToolError` + `.get()` defensivo en cada
   handler) ya cubre la corrección sin necesitar `strict`.
4. Si el tool escribe en Cosmos, el modelo de datos de esa colección está descrito arriba y en
   los `sqlDatabases/containers` de `infra/modules/cosmos.bicep` — mantenlos en sync si agregas
   un campo nuevo al índice compuesto. Si la colección está particionada por `/tenantId`, el
   `tenant_id` de `require_tenant()` **es** el partition key — pásalo siempre, no lo trates
   como un filtro opcional.
