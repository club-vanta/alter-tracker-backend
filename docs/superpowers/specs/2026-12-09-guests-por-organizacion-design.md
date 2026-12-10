# Guests por organización

**Fecha:** 2026-12-09
**Estado:** revisado por un agente el 2026-12-09 y corregido; decisiones del usuario cerradas. Listo para plan.
**Cambio 2026-12-09 (ejecución):** `event_log.org_id NOT NULL` en vez de los `CHECK`; filtro `include_object` en `alembic/env.py` para las FKs de DDL crudo.

## Objetivo

Hoy la tabla `guests` es una sola para toda la base. Las rutas de `/guests` (`app/routers/guests.py`) piden solo `get_approved_user`, así que cualquier usuario aprobado de cualquier org puede listar todos los guests, ver su historial de nombres, su Instagram y su perfil de mazmo, crearlos, editarlos y vincularlos a mazmo. Una org ve a la gente que va a los alters de otra. Para un club BDSM, eso puede exponer a alguien.

Este cambio hace que **cada org tenga sus propios guests**. La misma persona en dos orgs son dos guests distintos, y ninguna org ve los de otra. La privacidad queda en el modelo de datos, no en filtros que cada endpoint tiene que acordarse de aplicar.

También es la base del registro sin mazmo (`club-vanta-com/docs/superpowers/specs/2026-12-08-registro-sin-mazmo-design.md`): con guests por org, el teléfono y el alias van directo en el guest, y la fusión de guests queda dentro de una org. Ese spec se reescribe después de este.

## No objetivos

- No hay vista de una persona a través de varias orgs para STAFF ni ADMIN de una org. Si algún día hace falta (por ejemplo, avisar de un ban en otra org), es una función aparte que las orgs aceptan de forma explícita.
- No se construye ahora la vista entre orgs para SITE_ADMIN, pero el diseño la deja posible (ver "SITE_ADMIN"). No se va a poder mover un guest de una org a otra: el usuario no lo necesita.
- No cambia el endpoint público de alters: no expone guests.

## Anti-objetivos (fracaso aunque funcione)

- Que un endpoint, un evento, una estadística, una fecha o un mensaje de error muestre a una org un guest, un nombre, un ban, un staff o actividad de otra.
- Que la migración pierda o mezcle RSVPs, check-ins, pagos, bans o historial.
- Que un RSVP, un ban o un evento apunte a un guest de otra org. Se garantiza en la base, no solo en el código.

## Despliegue

Un solo corte, con Velvet en mantenimiento (decisión del usuario: no hace falta evitar que Velvet falle un rato; se avisa a los usuarios).

1. Avisar a los usuarios de Velvet la ventana de mantenimiento. Que nadie cree guests durante la ventana.
2. Backup manual probado (ver "Migración", paso 1).
3. Mergear el backend: despliega y corre la migración.
4. Mergear Velvet: Cloudflare Pages despliega solo al mergear a `main` (`velvet/infra/cloudflare.tf:11-21`).
5. Probar Velvet con una cuenta de cada org y cerrar el mantenimiento.

No se hace el día de un alter ni en las horas previas. Hasta este corte, la filtración actual sigue abierta.

## Modelo

### `guests`

- Nueva columna `org_id` (FK a `organizations`, `NOT NULL`, con índice).
- Se borra el índice único global `ix_guests_mazmo_user_id` (`alembic/versions/0016_guest_identity_mazmo_optional.py:52`) y se reemplaza por `UNIQUE (org_id, mazmo_user_id)`.
- `UNIQUE (id, org_id)`, para que otras tablas apunten con FK compuesta.
- `displayname`, `instagram_username` y `mazmo_handle` quedan como están: ahora son datos de la org.

### Integridad entre orgs

FKs compuestas, para que ningún bug pueda cruzar orgs:

- `meetups`: `UNIQUE (id, org_id)`.
- `meetup_rsvps`: nueva columna `org_id NOT NULL`, rellenada desde `meetups.org_id`. FK `(meetup_id, org_id)` a `meetups (id, org_id)` y FK `(guest_id, org_id)` a `guests (id, org_id)`.
- `organization_bans`: FK `(guest_id, org_id)` a `guests (id, org_id)`.
- `event_log`:
  - FK `(guest_id, org_id)` a `guests (id, org_id)` con `ON DELETE SET NULL (guest_id)`, para que borrar un guest no borre también el `org_id` del evento (hoy la FK es `ON DELETE SET NULL`, `0016:153`; la sintaxis por columna existe desde PostgreSQL 15 y producción usa 18).
  - FK `(meetup_id, org_id)` a `meetups (id, org_id)`, igual.
  - `org_id` pasa a `NOT NULL`: con `MATCH SIMPLE`, una FK compuesta con `org_id` nulo no se verifica, y con `NOT NULL` no hace falta ningún `CHECK`.
  - Las dos FKs se crean con DDL crudo (SQLAlchemy no acepta `SET NULL (columna)`), así que no están en la metadata: `alembic/env.py` las excluye con `include_object` para que `--autogenerate` no proponga borrarlas.
- Las FKs no son `DEFERRABLE`: nada en el uso normal lo necesita.
- Los errores de integridad se distinguen por nombre de constraint. Hoy `meetups.py:622-631` toma cualquier `IntegrityError` como "ya tiene RSVP" y muestra el `displayname`; con las FKs nuevas, una violación de FK no puede caer ahí.

### Perfil de mazmo: global por cuenta

El perfil de mazmo (avatar, edad, género, pronombre, `mazmo_suspended`, `mazmo_banned`, `mazmo_deleted`) es público en mazmo:

- Tabla nueva `mazmo_profiles`, con PK `mazmo_user_id`. Se elimina `guest_mazmo_profile`.
- La relación `Guest.mazmo_profile` (`models.py:464`) se une por `mazmo_user_id`, con `primaryjoin` y `foreign()`, `viewonly`. La usan `guests.py:79,280,374`, `organizations.py:404` y `meetups.py:429`.
- Las estadísticas que hoy unen el perfil por `guest_id` pasan a unirlo por `guests.mazmo_user_id`: `stats/demographics.py:161`, `stats/segments.py:292`, `stats/retention.py:285,401,438,482`.
- `link-mazmo` y `POST .../guests/mazmo` (`guests.py:179`, `509`) hacen upsert en `mazmo_profiles`.
- `unlink-mazmo` (`guests.py:633-636`) ya **no borra** el perfil: es de la cuenta y lo usan otras orgs.
- **`synced_at` sale de las respuestas** (`GuestMazmoProfilePublic`, `app/schemas/guests.py:47`): con el perfil global, una org vería cuándo otra sincronizó un alter con esa persona.
- Los upserts en lote se ordenan por `mazmo_user_id`, para que dos sincronizaciones de orgs distintas no se bloqueen entre sí.

### Historial de nombres y nombre del guest

`guest_displayname_history` sigue colgado del guest, así que es por org. **La sincronización toca solo los guests de su org**: no propaga nombres a otras orgs. Si propagara, la sincronización de B pisaría un nombre que A editó a mano y dejaría en el log de A la hora en que B sincronizó.

### `event_log`

- Hoy los eventos de guests (`GUEST_CREATED`, `GUEST_MAZMO_LINKED`, `GUEST_MAZMO_UNLINKED`, `GUEST_DISPLAYNAME_CHANGED`) se graban con `org_id = NULL` (`guests.py:496`, `guests.py:710`), y `_org_scope` (`events.py:91`) los muestra a toda org relacionada.
- Desde la migración, todo evento de guest lleva el `org_id` del guest y `_org_scope` filtra solo por `org_id`.
- Si después de la migración no queda ningún evento con `org_id` nulo, la columna pasa a `NOT NULL`.

## API

### Rutas

| Hoy | Después |
| --- | --- |
| `GET /guests/` | `GET /organizations/{org_id}/guests/` |
| `GET /guests/{guest_id}` | `GET /organizations/{org_id}/guests/{guest_id}` |
| `GET /guests/by-mazmo-handle/{h}` | `GET /organizations/{org_id}/guests/by-mazmo-handle/{h}` |
| `POST /guests/mazmo` | `POST /organizations/{org_id}/guests/mazmo` |
| `POST /guests/manual` | `POST /organizations/{org_id}/guests/manual` |
| `PATCH /guests/{guest_id}` | `PATCH /organizations/{org_id}/guests/{guest_id}` |
| `PATCH /guests/{guest_id}/link-mazmo` | `PATCH /organizations/{org_id}/guests/{guest_id}/link-mazmo` |
| `PATCH /guests/{guest_id}/unlink-mazmo` | `PATCH /organizations/{org_id}/guests/{guest_id}/unlink-mazmo` |
| `GET /guests/{guest_id}/displayname-history` | `GET /organizations/{org_id}/guests/{guest_id}/displayname-history` |
| `POST /guests/refresh-mazmo` | `POST /organizations/{org_id}/guests/refresh-mazmo` (solo los guests de la org) |

Todas con `get_org_member` (o `get_org_admin` donde hoy se pide admin). Se verifica que la org exista antes de crear nada: para un SITE_ADMIN, un `org_id` inexistente hoy daría 500 por la FK.

### Un solo punto de acceso al guest

Un helper `get_guest_in_org_or_404(session, org_id, guest_id)`. Un guest de otra org responde **404**, igual que uno que no existe; nunca 403, que confirmaría que existe. Lo usan también las rutas que hoy resuelven el guest sin mirar la org: `organizations.py:442,496,576`, `events.py:340` y `meetups.py:176,580`.

### Reglas que cambian

- **`link-mazmo`:** el 409 "esa cuenta ya es de otro guest" mira solo la org.
- **`unlink-mazmo`:** hoy bloquea si hay un ban en *cualquier* org y el mensaje muestra el `org_id` y el motivo (`guests.py:599-619`). Pasa a bloquear solo por un ban en la propia org, sin datos de otra.
- **Walk-in, alta manual y alta desde mazmo:** el guest se crea en la org de la ruta.
- **Mensajes de error y ejemplos de OpenAPI:** se actualizan las rutas citadas (`guests.py:86,151,433`, `events.py:347`) y los ejemplos que dicen "global" (`app/openapi_examples/guests_examples.py:114,128`).

### SITE_ADMIN

`get_org_member` y `get_org_admin` dejan pasar a SITE_ADMIN en cualquier org (`app/core/deps.py:95`). Se mantiene: un SITE_ADMIN ve los guests de una org eligiendo esa org.

**A futuro, el SITE_ADMIN tiene que poder trabajar entre orgs** (pedido del usuario, que es SITE_ADMIN). Las FKs compuestas no lo impiden para leer ni para relacionar. Lo que entra a futuro:

- **Ver a la misma persona en varias orgs:** endpoints bajo `/admin/...` con `get_site_admin` que consultan `guests` sin filtrar por org (por ejemplo, por `mazmo_user_id`).
- **Marcar que dos guests de orgs distintas son la misma persona** cuando no hay mazmo que lo diga: una tabla `persons` (`guest_id` a `person_id`) que solo usa SITE_ADMIN.

Nada de esto se construye ahora.

## Sincronización con mazmo (`app/services/sync.py`)

Todo por la org del meetup, sin tocar otras orgs:

- `_upsert_guests`: `index_elements=["org_id", "mazmo_user_id"]` (hoy `["mazmo_user_id"]`, líneas 389 y 409) y el `org_id` del meetup en cada fila.
- `_fetch_guest_id_map` (línea 211) y `_restore_names_hidden_by_hash` (líneas 456-458) filtran por la org.
- Los RSVPs se insertan con `org_id` (línea 237).
- `refresh_mazmo_guests` (línea 557) recibe la org, arma su mapa solo con los guests de esa org (hoy el dict por `mazmo_user_id`, líneas 569-571, se quedaría con un guest por cuenta) y construye los `Guest` con `org_id` (línea 578). Actualiza `mazmo_profiles` para esas cuentas.

## Migración de datos

**0. Reporte (script en `scripts/`, sin escribir)** contra una copia restaurada de producción: guests por cantidad de orgs, huérfanos (los que se van a borrar), eventos con `org_id` nulo, y eventos cuyo `org_id` no coincide con la org de su `meetup_id` (para verificar el backfill de `0012:62-73`).

**1. Antes de migrar:** backup manual además del automático (`docs/superpowers/specs/2026-04-12-db-backup-design.md`), restaurado de prueba con `scripts/restore_backup.sh` en una base aparte. No hay runbook de backups en `docs/runbooks/`: el plan suma uno. Se avisa al staff que no cree guests durante la ventana.

**2. Orden dentro de la migración** (una sola transacción):
1. Agregar `guests.org_id` y `meetup_rsvps.org_id` nullable. Borrar el índice único global de `mazmo_user_id`.
2. Rellenar `meetup_rsvps.org_id` desde `meetups.org_id`.
3. Guardar el estado de antes en tablas de auditoría: cada RSVP `(meetup_id, guest_id, has_arrived, arrival_order, has_paid, guest_type, is_walkin, cancelled_rsvp)`, cada ban, y los conteos de eventos e historial por guest.
4. Calcular las orgs de cada guest (RSVPs, bans, eventos con `org_id`).
5. **Huérfanos:** son solo los guests sin ningún RSVP, ban ni evento de org. **Quien se anotó a un alter y no fue no es huérfano:** su RSVP (cancelado o sin check-in) sigue en `meetup_rsvps`, porque la app nunca borra RSVPs, y lo asigna a la org del alter con todo su historial, incluido el ausente (`NO_SHOW`). **Los huérfanos se borran** (decisión del usuario), junto con su historial de nombres, su perfil de mazmo (antes de la migración `mazmo_user_id` es único, así que ningún otro guest usa esa cuenta), y sus eventos con `org_id` nulo. El reporte del paso 0 los lista antes, y la tabla de auditoría guarda sus ids y nombres. La regla se evalúa dentro de la migración, así que un huérfano creado después del reporte también se borra, sin abortar: `migrate` tiene `restart: on-failure` (`docker-compose.yml:51`) y una migración que aborta se reinicia sin parar.
6. **Un guest por org:** la org con la referencia más antigua se queda con la fila original (mismo `id`, así no cambian sus links en Velvet). Para cada otra org, una copia con `id` nuevo y los mismos `displayname`, `mazmo_user_id`, `mazmo_handle` e `instagram_username`. Se registra el mapeo `(guest_id viejo, org_id) -> guest_id nuevo` en una tabla de auditoría que queda.
7. Repuntar a la copia los RSVPs de meetups de esa org, los bans de esa org y los eventos con ese `org_id`.
8. **Eventos con `org_id` nulo:** van a la org del actor (la org del guest donde el actor es miembro) y, si no tiene, a la org de la fila original. Ninguna org hereda acciones del staff de otra: en los eventos que tenían `org_id` nulo y quedan en la org original, y en las filas `MANUAL_EDIT`/`MAZMO_LINK` del historial de la fila original, un actor que es miembro de otra org del guest y no de la original queda como `actor_id` nulo. Cada copia recibe un único `GUEST_CREATED` con `actor_id` nulo y razón "separación por organización". No se copian eventos con actores de otra org. Los eventos que ya tenían org (check-ins, pagos, bans) conservan su actor aunque hoy sea miembro de otra org.
9. **Historial:** la fila original lo conserva. Cada copia recibe solo las filas `SYNC` y `BACKFILL`, con `actor_id` nulo; las de `MANUAL_EDIT` y `MAZMO_LINK` son decisiones de otra org y no se copian.
10. `guest_mazmo_profile` a `mazmo_profiles` por `mazmo_user_id`, descartando perfiles de guests sin `mazmo_user_id`. Borrar la tabla vieja.
11. Aplicar `NOT NULL`, las UNIQUE, las FKs compuestas y los CHECK.
12. **Verificación:** comparar fila por fila, a través del mapeo del paso 6, cada RSVP y cada ban con las tablas de auditoría del paso 3, y los conteos esperados de eventos e historial. Si algo no coincide, la transacción se revierte (con el reinicio infinito como síntoma visible en el deploy; el runbook lo explica).

**Vuelta atrás:** el `downgrade` no puede volver a unir guests. La vuelta atrás es restaurar el backup del paso 1, y se pierde todo lo escrito después. El runbook lo dice.

## Velvet

- Las rutas `/guests` y `/guests/:guestId` (`src/app/App.tsx:52-53`) usan la org activa. Las llamadas de `src/features/guests/api/` pasan a `/organizations/{org_id}/guests/...`.
- Las query keys llevan la org: hoy `allGuestsKey = ["guests"]` y `guestKey(guestId)` (`src/api/queryKeys.ts:24,28`) no la llevan, y al cambiar de org el selector de walk-in mostraría guests en caché de la otra.
- Al cambiar de org en la página de un guest, se vuelve a la lista: ese `guestId` no existe en la otra org. Lo mismo para los links `/guests/${id}` desde eventos (`EventRow.tsx:50`) y estadísticas.
- `src/api/types.ts` se regenera del `openapi.json` nuevo.

## Pruebas

- **Migración:** base de prueba con un guest en una sola org; uno que se anotó y no fue (RSVP sin check-in en un meetup finalizado, y otro cancelado), que tiene que seguir apareciendo como `NO_SHOW` y `CANCELLED`; uno en dos orgs con RSVPs, check-in, pago, ban, ediciones manuales de nombre y eventos en cada una; un huérfano con cuenta de mazmo (se borra, con su historial, su perfil y sus eventos); eventos con `org_id` nulo. Se verifica fila por fila, incluido que `arrival_order` no cambia al repuntar (el trigger `trg_set_arrival_order` solo actúa cuando `has_arrived` pasa a verdadero, `0002:79`).
- **Aislamiento:** para cada ruta de guests y cada ruta que recibe un `guest_id`, un usuario de la org B pide un guest de la org A y recibe 404 sin datos.
- **FKs compuestas:** insertar un RSVP, un ban o un evento que cruce orgs falla en la base, y la API responde un error que no muestra datos.
- **Sincronización:** la misma cuenta en alters de dos orgs crea dos guests; una sincronización de B no cambia el guest, el historial ni los eventos de A.
- **Estadísticas:** sus tests con el perfil unido por `mazmo_user_id`.
- **Fixtures:** `tests/conftest.py:285,340,377` y `scripts/seed_e2e.py:116,155` crean RSVPs con `org_id`. Unas 290 llamadas a `/guests` en 11 archivos de tests pasan a las rutas nuevas.

## Decisiones pendientes del usuario

Ninguna.
