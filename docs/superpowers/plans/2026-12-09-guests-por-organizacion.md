# Guests por organización: plan de implementación

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Que cada org tenga sus propios guests, con la base impidiendo que un RSVP, un ban o un evento apunte a un guest de otra org, y que Velvet use las rutas nuevas.

**Architecture:** `guests` gana `org_id` y las tablas que apuntan a un guest lo hacen con FK compuesta `(guest_id, org_id)`. El perfil de mazmo pasa a una tabla global `mazmo_profiles` por `mazmo_user_id`. Las rutas de `/guests` se mudan a `/organizations/{org_id}/guests` y todo acceso a un guest pasa por un helper que responde 404 si es de otra org. Una migración (0027) separa en una transacción los guests compartidos y verifica fila por fila. Velvet cambia rutas y query keys, y se despliega en el mismo corte.

**Tech Stack:** FastAPI, SQLModel/SQLAlchemy 2.0.48, Alembic, PostgreSQL 18, pytest con Postgres real. Velvet: React, TanStack Query, openapi-fetch, Vitest, Cypress.

**Spec:** `docs/superpowers/specs/2026-12-09-guests-por-organizacion-design.md` (este repo, misma rama). Leerlo antes de empezar.

**Repos y ramas:**
- Backend: `alter-tracker-backend`, rama `docs/guests-por-organizacion` (ya tiene el spec y este plan). La implementación sigue en esta misma rama; el PR se abre al final de la tarea 8 y **no se mergea** hasta el corte (tarea 12).
- Velvet: `velvet`, rama nueva `feat/guests-por-organizacion` desde `main`. Mergear Velvet despliega (Cloudflare Pages), así que tampoco se mergea antes del corte.

## Global Constraints

- Código, comentarios y mensajes del backend en inglés y solo ASCII (regla del `CLAUDE.md` del backend). Docs en castellano. Sin rayas largas en ningún lado.
- Un guest de otra org responde **404**, con el mismo texto que uno inexistente. Nunca 403.
- Ningún mensaje de error, ejemplo de OpenAPI ni evento menciona un `org_id`, nombre, ban o motivo de otra org.
- `ON DELETE` se conserva como está en producción: `meetup_rsvps` y `organization_bans` en `CASCADE` (0016:77-97), `event_log.guest_id` y `event_log.meetup_id` en `SET NULL` solo de esa columna.
- La migración corre en una sola transacción y **nunca aborta por un huérfano**; sí aborta si la verificación del paso final no coincide.
- Los upserts en lote sobre `mazmo_profiles` y `guests` se ordenan por `mazmo_user_id`.
- `synced_at` no sale en ninguna respuesta de la API.
- Antes de cada commit del backend: `uv run ruff format`, `uv run ruff check`, `uv run basedpyright`, y los tests que nombra la tarea. Velvet: `npm run check` y los tests que nombra la tarea.

## Decisiones de este plan (lo que el spec deja abierto)

1. **`event_log.org_id` pasa a `NOT NULL` sin condición**, en vez de los `CHECK (... OR org_id IS NOT NULL)` del spec. Los únicos eventos con `org_id` nulo son los 4 de guests (`models.py:688-690`), y la migración les asigna org. Con `NOT NULL`, el problema de `MATCH SIMPLE` desaparece y no hacen falta los `CHECK`. El reporte previo (tarea 8) cuenta eventos con `org_id` nulo y sin `guest_id`; si hay alguno, se para y se decide antes del corte.
2. **Las FKs de `event_log` se crean con DDL crudo**, no en `__table_args__`: SQLAlchemy 2.0.48 valida `ondelete` contra `^(RESTRICT|CASCADE|SET NULL|NO ACTION|SET DEFAULT)$` (`sqlalchemy/sql/compiler.py:250`) y rechaza `SET NULL (guest_id)`. En el modelo van con `event.listen(SQLModel.metadata, "after_create", DDL(...))`, sobre la metadata y no sobre la tabla, para que corran cuando ya existen `guests` y `meetups` sin depender del orden de declaración (`create_all` ordena por orden de inserción, `sqlalchemy/sql/ddl.py:960`). Así la base de tests (que se arma con `create_all`, `tests/conftest.py:100-157`) las tiene igual que producción.
3. **La migración borra las FKs simples viejas buscándolas en `pg_constraint` por tabla y columna**, no por nombre: los nombres de producción salen de varias migraciones (0002, 0005, 0016) y la base de tests los genera Postgres. Las constraints nuevas llevan nombre explícito.
4. **Se eliminan `Guest.meetups` y `Meetup.guests`** (`models.py:456-460`, `504-508`): nadie los usa en `app/` y, con `org_id` en las dos FKs de `meetup_rsvps`, la relación many-to-many escribiría `org_id` desde dos lados. Las relaciones `rsvps` quedan.
5. **El helper de acceso vive en `app/routers/guest_access.py`**: lanza `HTTPException`, así que no va en `services/`, y lo usan cuatro routers.
6. **`make_org` y `make_guest` de los tests comparten org por defecto.** `make_org` pasa a get-or-create por `slug`, y `make_guest` sin `org` usa la org `test-org`, la misma que crea el fixture `org` (`tests/conftest.py:246-263`, `427-430`). Así las ~260 llamadas a `make_guest` siguen andando; solo los tests con dos orgs pasan `org=` a mano.
7. **Velvet genera los tipos desde el `openapi.json` local** durante el desarrollo: `npm run generate:api` lee el de `main` del backend (`velvet/package.json:20`), que no cambia hasta el corte. En el corte se corre `npm run generate:api` de nuevo y no tiene que haber diff.
8. **Si el nombre actual de un guest copiado no está en el historial copiado** (porque vino de una edición manual de otra org), la copia recibe además una fila `BACKFILL` con su nombre actual. Así el historial de cada guest termina en su nombre actual, como hoy.
9. **Los reportes y el ensayo se corren sobre un backup restaurado, no con pytest**: el reporte es SQL (`scripts/sql/guests_per_org_report.sql`, como `scripts/sql/row_counts.sql`), y la migración se ensaya con `alembic upgrade head` sobre esa copia.
10. **Ninguna org hereda acciones del staff de otra** (anti-objetivo del spec). "Org del actor" = la única org del guest donde el actor es miembro (`user_organizations`). Un evento con `org_id` nulo va a la org del actor si la tiene, y si no, a la org original. Una fila de historial `MANUAL_EDIT` o `MAZMO_LINK` de la fila original, o un evento que tenía `org_id` nulo antes de migrar y queda en la org original, cuyo actor es miembro de otra org del guest y no de la original, queda con `actor_id` nulo. Los actores SITE_ADMIN sin membresía cuentan como de la org original. Los eventos que ya tenían org (check-ins, pagos, bans) conservan su actor (decisión del usuario en la ejecución). Se asume que nunca un staff de B editó a mano un guest que solo tiene referencias en A.

## Review Focus

1. **Staff de B abre `/guests/<id de un guest de A>` (link viejo, URL pegada):** recibe 404 y Velvet muestra "no disponible", sin nombre ni datos. Test: tarea 3 (API) y tarea 10 (Velvet).
2. **La misma cuenta de mazmo anotada en alters de dos orgs, sincronizados uno tras otro:** dos guests, y la segunda sincronización no toca nombre, historial ni eventos del primero. Test: tarea 5.
3. **Quien se anotó y no fue, o canceló, en una sola org:** después de migrar sigue en esa org con su RSVP igual (`NO_SHOW` y `CANCELLED`), no se borra como huérfano. Test: tarea 2.
4. **B da de alta por mazmo (o vincula) una cuenta que A ya tiene:** 201 en B; si B ya la tiene, 409 que nombra solo al guest de B. Test: tarea 3.
5. **SITE_ADMIN con un `org_id` que no existe:** 404, no 500 por la FK. Test: tarea 3.

---

## Parte A: backend (`alter-tracker-backend`)

### Task 1: Modelo, constraints y helpers de tests

**Files:**
- Modify: `app/models/models.py` (`Guest` 427-464, `Meetup` 467-508, `MeetupRsvp` 373-424, `OrganizationBan` 514-535, `GuestMazmoProfile` 578-631, `EventLog` 684-710, docstring de `Organization` 314-324)
- Modify: `tests/conftest.py` (`make_org` 246, `make_guest` 285, `make_rsvp` 340)
- Create: `tests/test_guest_org_integrity.py`

**Interfaces:**
- Produces:
  - `Guest.org_id: uuid.UUID` (FK `organizations.id`, index, not null). `Guest.mazmo_user_id` deja de ser `unique`, sigue con índice.
  - Constraints con nombre: `uq_guests_org_mazmo_user_id (org_id, mazmo_user_id)`, `uq_guests_id_org_id (id, org_id)`, `uq_meetups_id_org_id (id, org_id)`, `fk_meetup_rsvps_meetup_org`, `fk_meetup_rsvps_guest_org`, `fk_organization_bans_guest_org`, `fk_event_log_guest_org`, `fk_event_log_meetup_org`.
  - `MeetupRsvp.org_id: uuid.UUID` (not null, index).
  - `EventLog.org_id: uuid.UUID` (not null).
  - `MazmoProfile` (tabla `mazmo_profiles`, PK `mazmo_user_id: MazmoUserId` con `sa_type=Integer`, mismos campos que `GuestMazmoProfile` sin `guest_id`). Se borra `GuestMazmoProfile`.
  - `Guest.mazmo_profile: Optional[MazmoProfile]`, `viewonly`, `primaryjoin="foreign(Guest.mazmo_user_id) == MazmoProfile.mazmo_user_id"`, `uselist=False`.
  - `tests/conftest.py`: `make_org(session, *, name="Test Org", slug="test-org", ...)` devuelve la org existente con ese `slug` si ya hay una; `make_guest(session, *, org: Organization | None = None, ...)` usa `make_org(session)` cuando `org` es `None`; `make_rsvp` setea `org_id=meetup.org_id`.

- [ ] **Step 1: Escribir los tests de integridad** en `tests/test_guest_org_integrity.py`, contra la base directamente (`session`, sin API). Cada uno espera `IntegrityError` al hacer `session.flush()` y chequea el nombre de la constraint en `exc.orig.diag.constraint_name`:
  - `test_rsvp_cannot_point_to_guest_of_other_org`: meetup en A, guest en B, `MeetupRsvp(org_id=A)` -> `fk_meetup_rsvps_guest_org`.
  - `test_rsvp_org_must_match_meetup_org`: meetup en A, guest en B, `MeetupRsvp(org_id=B)` -> `fk_meetup_rsvps_meetup_org`.
  - `test_ban_cannot_point_to_guest_of_other_org` -> `fk_organization_bans_guest_org`.
  - `test_event_cannot_point_to_guest_of_other_org` -> `fk_event_log_guest_org`.
  - `test_event_cannot_point_to_meetup_of_other_org` -> `fk_event_log_meetup_org`.
  - `test_same_mazmo_account_allowed_in_two_orgs`: dos guests con `mazmo_user_id=4242`, uno en A y otro en B, flush sin error.
  - `test_same_mazmo_account_twice_in_one_org_fails` -> `uq_guests_org_mazmo_user_id`.
  - `test_deleting_guest_keeps_event_org`: evento de A con `guest_id`; borrar el guest deja `guest_id IS NULL` y `org_id == A`.
  - `test_mazmo_profile_is_shared_by_account`: un `MazmoProfile(mazmo_user_id=4242, age=30)` y dos guests de orgs distintas con esa cuenta; `guest.mazmo_profile.age == 30` en los dos.
  - `test_mappers_configure_without_warnings`: `configure_mappers()` con `warnings.simplefilter("error")` no lanza.

- [ ] **Step 2: Correr y ver que fallan**

Run: `uv run pytest tests/test_guest_org_integrity.py -v`
Expected: FAIL (`MazmoProfile` no existe, `org_id` no es campo de `Guest`).

- [ ] **Step 3: Implementar el modelo.** Las FKs compuestas de `meetup_rsvps` y `organization_bans` van en `__table_args__` con `ForeignKeyConstraint(..., name=..., ondelete="CASCADE")`, y reemplazan el `foreign_key=` de campo de `meetup_id`/`guest_id`. Como `org_id` está en dos FKs de cada tabla, SQLAlchemy avisa que varias relaciones escriben `org_id`: `MeetupRsvp.meetup`/`.guest`, `Guest.rsvps`, `Meetup.rsvps`, `OrganizationBan.org`/`.guest`, `Guest.org_bans`. Agregar `overlaps=` en cada una hasta que `configure_mappers()` no emita ningún warning (el test `test_mappers_configure_without_warnings` lo fija con `warnings.simplefilter("error")`). `GuestDisplaynameHistory.guest_id` pasa a `ondelete="CASCADE"` en el modelo, como ya está en producción (0018:43). Las dos FKs de `event_log` van con `event.listen(SQLModel.metadata, "after_create", DDL(...))`:

```sql
ALTER TABLE event_log
  ADD CONSTRAINT fk_event_log_guest_org FOREIGN KEY (guest_id, org_id)
    REFERENCES guests (id, org_id) ON DELETE SET NULL (guest_id),
  ADD CONSTRAINT fk_event_log_meetup_org FOREIGN KEY (meetup_id, org_id)
    REFERENCES meetups (id, org_id) ON DELETE SET NULL (meetup_id);
```

  `EventLog.guest_id` y `EventLog.meetup_id` quedan sin `foreign_key=` de campo; sus relaciones `guest` y `meetup` necesitan `sa_relationship_kwargs={"primaryjoin": ..., "foreign_keys": ...}` explícitos porque la FK no está en la metadata. Actualizar los docstrings de `Organization`, `Guest`, `EventLog` y el del nuevo `MazmoProfile` (global por cuenta; `synced_at` es interno y no sale por la API). Borrar `Guest.meetups` y `Meetup.guests` (decisión 4) y los `overlaps` que los nombran.

- [ ] **Step 4: Actualizar los helpers de `tests/conftest.py`** según Interfaces.

- [ ] **Step 5: Correr y ver que pasan**

Run: `uv run pytest tests/test_guest_org_integrity.py -v`
Expected: PASS. El resto de la suite puede fallar hasta la tarea 7 (rutas viejas, `GuestMazmoProfile`): es esperado.

- [ ] **Step 6: Commit**

```bash
git add app/models/models.py tests/conftest.py tests/test_guest_org_integrity.py
git commit -m "feat(guests): org_id on guests, composite FKs, global mazmo_profiles"
```

### Task 2: Migración 0027

**Files:**
- Create: `alembic/versions/0027_guests_per_organization.py`
- Create: `tests/test_migration_0027.py`

**Interfaces:**
- Consumes: los nombres de constraints de la tarea 1.
- Produces: tablas que quedan después de migrar: `guest_org_split_map (old_guest_id uuid, org_id uuid, new_guest_id uuid, PRIMARY KEY (old_guest_id, org_id))` (incluye la fila de la org original, con `new_guest_id = old_guest_id`) y `guest_org_split_orphans (guest_id uuid PRIMARY KEY, displayname text, mazmo_user_id int, deleted_at timestamptz)`. Sin modelo SQLModel: son de auditoría.

- [ ] **Step 1: Escribir los tests de la migración** en `tests/test_migration_0027.py`, con el patrón de `tests/test_weather.py:748-780`: cargar el módulo con `importlib`, `MigrationContext.configure(session.connection())`, y dentro de `Operations.context(context)` correr `downgrade()`, sembrar filas con forma vieja por SQL crudo (`text(...)`), correr `upgrade()` y verificar. El rollback del test deshace todo. Un helper `_seed_old_shape(session) -> dict[str, uuid.UUID]` siembra:
  - Orgs A y B; meetup `mA` (A, finalizado) y `mB` (B).
  - `solo`: guest con RSVPs solo en `mA`, uno con check-in y pago.
  - `noshow`: RSVP en `mA` sin check-in; `cancelled`: RSVP en `mA` con `cancelled_rsvp = true`.
  - Usuarios `staff_a` (miembro solo de A) y `staff_b` (miembro solo de B).
  - `shared`: cuenta mazmo 900. RSVP con check-in en `mA` (más antiguo) y en `mB`, ban en B, evento `CHECK_IN` en cada org, historial `BACKFILL`, `SYNC`, un `MANUAL_EDIT` de `staff_a` y después uno de `staff_b` que es su nombre actual. Eventos con `org_id` nulo: un `GUEST_DISPLAYNAME_CHANGED` de `staff_a` y otro de `staff_b`. Fila en `guest_mazmo_profile` con `age = 33`.
  - `orphan`: cuenta mazmo 901, sin RSVP ni ban; historial, perfil y un `GUEST_CREATED` con `org_id` nulo.

  Tests:
  - `test_single_org_guest_keeps_id_and_rsvps`: `solo` sigue con el mismo `id`, `org_id = A`, y su RSVP con `has_arrived`, `arrival_order`, `has_paid` idénticos.
  - `test_no_show_and_cancelled_are_not_orphans`: `noshow` y `cancelled` siguen, en A, con sus RSVPs iguales.
  - `test_shared_guest_is_split_per_org`: la fila original queda en A (referencia más antigua) con el mismo `id`; hay una copia en B con `id` nuevo, mismos `displayname`, `mazmo_user_id`, `mazmo_handle`, `instagram_username`; el RSVP de `mB`, el ban de B y el evento de B apuntan a la copia; `guest_org_split_map` tiene las dos filas.
  - `test_copy_gets_created_event_and_sync_history_only`: la copia tiene un único `GUEST_CREATED` con `actor_id` nulo y `org_id = B`; su historial tiene las filas `SYNC`/`BACKFILL` con `actor_id` nulo, ninguna `MANUAL_EDIT`, y termina con una fila `BACKFILL` con su nombre actual (decisión 8).
  - `test_null_org_events_go_to_actor_org` (decisión 10): el `GUEST_DISPLAYNAME_CHANGED` de `staff_a` queda en A sobre la fila original; el de `staff_b` queda en B sobre la copia; no queda ningún evento con `org_id` nulo.
  - `test_original_keeps_no_actor_from_other_org` (decisión 10): en el historial de la fila original, la fila `MANUAL_EDIT` de `staff_b` queda con `actor_id` nulo y la de `staff_a` conserva su actor.
  - `test_orphan_is_deleted_with_its_data`: no existe `orphan`, ni su historial, ni su evento; `mazmo_profiles` no tiene la cuenta 901; `guest_org_split_orphans` tiene su `id` y nombre.
  - `test_profile_moves_to_account_table`: `mazmo_profiles` tiene la cuenta 900 con `age = 33`, una sola fila; la tabla `guest_mazmo_profile` no existe.
  - `test_upgrade_aborts_when_verification_fails`: con un trigger temporal `BEFORE UPDATE ON meetup_rsvps FOR EACH ROW WHEN (OLD.guest_id IS DISTINCT FROM NEW.guest_id)` que hace `NEW.has_paid := NOT NEW.has_paid` (solo actúa al repuntar, después de tomar el estado de antes), `upgrade()` lanza una excepción. Usar un `SAVEPOINT` (`session.begin_nested()`) para que el test pueda seguir.
  - `test_downgrade_refuses_when_account_is_in_two_orgs`: después de `upgrade()`, `downgrade()` lanza error que nombra el backup (no puede volver a unir guests).

- [ ] **Step 2: Correr y ver que fallan**

Run: `uv run pytest tests/test_migration_0027.py -v`
Expected: FAIL (el archivo de migración no existe).

- [ ] **Step 3: Implementar `upgrade()`.** Un paso por bloque, en este orden (es el orden del spec, sección "Migración de datos", con las decisiones 1, 3 y 8):
  1. Agregar `guests.org_id` y `meetup_rsvps.org_id` nullable. Borrar `ix_guests_mazmo_user_id` y crear el índice no único `ix_guests_mazmo_user_id`.
  2. `UPDATE meetup_rsvps r SET org_id = m.org_id FROM meetups m WHERE m.id = r.meetup_id`.
  3. Tablas temporales (`ON COMMIT DROP`) con el estado de antes: cada RSVP con `(meetup_id, guest_id, org_id, has_arrived, arrival_time, arrival_order, has_paid, paid_at, guest_type, is_walkin, cancelled_rsvp)`, cada ban `(org_id, guest_id, banned_at, reason, banned_by_id)`, y los conteos de `event_log` y `guest_displayname_history`.
  4. Orgs de cada guest, con la fecha de su primera referencia:

```sql
CREATE TEMP TABLE _guest_orgs ON COMMIT DROP AS
SELECT guest_id, org_id, min(first_ref) AS first_ref FROM (
  SELECT r.guest_id, r.org_id, r.rsvp_time FROM meetup_rsvps r
  UNION ALL SELECT guest_id, org_id, banned_at FROM organization_bans
  UNION ALL SELECT guest_id, org_id, "timestamp" FROM event_log
    WHERE guest_id IS NOT NULL AND org_id IS NOT NULL
) refs(guest_id, org_id, first_ref)
GROUP BY guest_id, org_id;
```

  5. Huérfanos: guests sin fila en `_guest_orgs`. Insertarlos en `guest_org_split_orphans`, y borrar explícitamente, en este orden, sus eventos (todos tienen `org_id` nulo, si no no serían huérfanos), su historial, su fila de `guest_mazmo_profile` y los guests. Explícito y no por `CASCADE`: así funciona igual en producción y en la base de tests. Nunca lanzar error acá.
  6. Org original de cada guest: la de `first_ref` mínimo, desempate por `org_id`. Llenar `guest_org_split_map` con `new_guest_id = old_guest_id` para la original y `gen_random_uuid()` para las demás. `UPDATE guests SET org_id = <original>`. Insertar las copias desde el mapa.
  7. Eventos con `org_id` nulo y `guest_id` no nulo: `org_id` = org del actor si es una de las orgs del guest, si no la org original (decisión 10). Después, repuntar a la copia los RSVPs (`r.guest_id = m.old_guest_id AND r.org_id = m.org_id`), los bans y los eventos de cada org no original. Por último, `actor_id = NULL` en los eventos de la org original y en las filas `MANUAL_EDIT`/`MAZMO_LINK` del historial de la fila original cuyo actor es miembro de otra org del guest y no de la original.
  8. Para cada copia: un `GUEST_CREATED` con `actor_id` nulo, `org_id` de la copia, `"timestamp" = now()` explícito (la base de tests no tiene el `server_default` de 0005:40-43) y `reason = 'Split from a shared guest when guests became per organization'`.
  9. Historial de las copias: copiar las filas `SYNC` y `BACKFILL` con `actor_id` nulo y su `recorded_at`; si no se copió ninguna, o la última copiada no es el nombre actual, agregar una `BACKFILL` con el nombre actual y `now()`.
  10. Crear `mazmo_profiles` y llenarla desde `guest_mazmo_profile` unida a `guests` por `guest_id` (`WHERE g.mazmo_user_id IS NOT NULL`, una fila por cuenta: antes de migrar la cuenta era única). Borrar `guest_mazmo_profile`.
  11. Borrar las FKs simples viejas de `meetup_rsvps.(meetup_id, guest_id)`, `organization_bans.guest_id` y `event_log.(guest_id, meetup_id)` buscándolas en `pg_constraint` (decisión 3). `NOT NULL` en `guests.org_id`, `meetup_rsvps.org_id` y `event_log.org_id`. Crear los índices `ix_guests_org_id` y `ix_meetup_rsvps_org_id`, las UNIQUE y las FKs con los nombres de la tarea 1, con el mismo DDL.
  12. Verificación en un bloque `DO $$ ... $$` que hace `RAISE EXCEPTION` con el detalle si algo no coincide: cada RSVP de antes tiene exactamente un RSVP después en `(meetup_id, mapa(guest_id, org_id))` con los mismos campos, y los conteos son iguales; lo mismo para bans; eventos después = antes - eventos de huérfanos + copias; historial después = antes - historial de huérfanos + filas copiadas + filas `BACKFILL` agregadas. Al final, `DROP TABLE` de las temporales (no esperar al `ON COMMIT`), para que el test pueda correr `upgrade()` más de una vez en la misma transacción.

  `downgrade()`: si alguna cuenta de mazmo está en más de una org, `RuntimeError("Cannot downgrade 0027: guests were split per organization. Restore the pre-migration backup instead (see docs/runbooks/guests-por-organizacion.md).")`. Si no, revierte solo el esquema (FKs simples, `guest_mazmo_profile` desde `mazmo_profiles`, columnas, tablas de auditoría). Existe para el test, no para producción.

- [ ] **Step 4: Correr y ver que pasan**

Run: `uv run pytest tests/test_migration_0027.py tests/test_guest_org_integrity.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add alembic/versions/0027_guests_per_organization.py tests/test_migration_0027.py
git commit -m "feat(guests): migration 0027 splits shared guests per organization"
```

### Task 3: Rutas de guests bajo la org

**Files:**
- Create: `app/routers/guest_access.py`
- Modify: `app/routers/guests.py` (todo el archivo), `app/main.py:140` (sin cambio de orden: `organizations.router` se incluye antes, y su `GET .../guests/banned` gana sobre `GET .../guests/{guest_id}`)
- Modify: `app/openapi_examples/guests_examples.py` (rutas en ejemplos, y los que dicen "global", 114 y 128)
- Modify: `tests/test_guests.py`, `tests/test_guest_displayname_history.py`, `tests/test_guest_mazmo_profile.py`
- Create: `tests/test_guest_org_isolation.py`

**Interfaces:**
- Produces:
  - `get_guest_in_org_or_404(session: Session, org_id: uuid.UUID, guest_id: uuid.UUID, *, load_profile: bool = False) -> Guest`: `select(Guest).where(Guest.id == guest_id, Guest.org_id == org_id)`; si no hay fila, 404 con `f"Guest with id={guest_id} does not exist in this organization. ..."`. El texto es el mismo exista o no en otra org.
  - `get_org_or_404(session: Session, org_id: uuid.UUID) -> Organization` (reusar si `organizations.py` ya tiene uno, moviéndolo acá).
  - `router = APIRouter(prefix="/organizations/{org_id}/guests", tags=["guests"])` con las 10 rutas de la tabla "Rutas" del spec. Auth: `get_org_member` en todas (hoy todas piden `get_approved_user`, ninguna admin).

- [ ] **Step 1: Escribir los tests de aislamiento** en `tests/test_guest_org_isolation.py`. Fixture con org A (guest `ga` con cuenta mazmo 7001) y org B, `staff_b` miembro solo de B. Un test parametrizado por cada ruta que recibe `guest_id` en este router (GET, PATCH, link-mazmo, unlink-mazmo, displayname-history): `staff_b` pide `/organizations/{B}/guests/{ga.id}...` y recibe 404, y `ga.displayname` no aparece en `resp.text`. Además:
  - `test_list_only_shows_own_org`: `GET /organizations/{B}/guests/` no incluye `ga`.
  - `test_by_handle_only_finds_own_org`: 404 en B para el handle de `ga`.
  - `test_create_by_mazmo_in_b_when_a_has_account` (Review Focus 4): `POST /organizations/{B}/guests/mazmo` con la cuenta 7001 da 201 y un guest nuevo con `org_id = B`; repetirlo da 409 cuyo `detail` nombra al guest de B y no contiene `str(ga.id)`.
  - `test_link_conflict_only_checks_own_org`: en B, un guest manual se vincula a la cuenta 7001 sin 409.
  - `test_unlink_ignores_ban_in_other_org`: `ga` vinculado y baneado en A; en B, un guest con la misma cuenta se desvincula sin 409, y el `detail` de ningún error menciona A.
  - `test_unlink_blocked_by_ban_in_own_org`: 409, y el `detail` no contiene el `reason` del ban de otra org (no hay otra).
  - `test_unlink_keeps_mazmo_profile`: después de desvincular, `session.get(MazmoProfile, 7001)` sigue existiendo.
  - `test_site_admin_unknown_org_returns_404` (Review Focus 5): `POST /organizations/{uuid4()}/guests/manual` como SITE_ADMIN da 404.
  - `test_guest_events_carry_org`: crear, editar nombre, vincular y desvincular en B dejan eventos con `org_id = B`.
  - `test_profile_response_has_no_synced_at`: `mazmo_profile` de la respuesta no tiene la clave `synced_at`.

- [ ] **Step 2: Correr y ver que fallan**

Run: `uv run pytest tests/test_guest_org_isolation.py -v`
Expected: FAIL (404 de ruta inexistente o 201 donde se espera 404).

- [ ] **Step 3: Implementar.** Mover el router a la org según la tabla del spec. Cambios por ruta: el guest nuevo lleva `org_id`; los `EventLog` llevan `org_id` (hoy `None` en `guests.py:496`, `710` y sin org en las creaciones); los chequeos de duplicado (`guests.py:143`, `456`) filtran por org; el 409 de carrera de `link-mazmo` (`guests.py:524`) verifica `exc.orig.diag.constraint_name == "uq_guests_org_mazmo_user_id"` y si no, relanza; `unlink-mazmo` filtra el ban por org, saca `org_id` y `reason` de otra org del mensaje, y ya no borra el perfil (`guests.py:632-636`); alta por mazmo y vínculo hacen upsert en `MazmoProfile` (`pg_insert ... on_conflict_do_update(index_elements=["mazmo_user_id"])`), sin `synced_at` en la respuesta; `refresh-mazmo` llama a `refresh_mazmo_guests(session, settings, org_id)` (firma de la tarea 5; hasta entonces, el test de refresh queda para esa tarea). Actualizar el docstring del módulo y los textos que citan rutas (`guests.py:86`, `151`, `433`, `533`, `618`). Sacar `synced_at` de `GuestMazmoProfilePublic` (`app/schemas/guests.py:47`).

- [ ] **Step 4: Pasar los tests existentes de guests a las rutas nuevas.** `staff_user` no es miembro de ninguna org (`tests/conftest.py:433-435`), así que con `get_org_member` todas las llamadas con `staff_headers` darían 403. Agregar en `tests/conftest.py` el fixture `org_staff_headers(client, staff_user, org)`, que hace `make_org_member(session, org, staff_user)` y devuelve los headers, y usarlo en lugar de `staff_headers` en los tests de rutas de guests. En los tres archivos de tests de la lista, cada `"/guests` pasa a `f"/organizations/{org.id}/guests`; cada `session.get(GuestMazmoProfile, guest.id)` pasa a `session.get(MazmoProfile, <mazmo_user_id>)`. El test que esperaba que `unlink-mazmo` borrara el perfil (`tests/test_guest_mazmo_profile.py:117-142`) pasa a esperar que lo conserve.

- [ ] **Step 5: Correr y ver que pasan**

Run: `uv run pytest tests/test_guest_org_isolation.py tests/test_guests.py tests/test_guest_displayname_history.py tests/test_guest_mazmo_profile.py -v`
Expected: PASS, salvo los tests de refresh que dependen de la tarea 5 (marcarlos en el reporte de la tarea).

- [ ] **Step 6: Commit**

```bash
git add app/routers/guest_access.py app/routers/guests.py app/schemas/guests.py app/openapi_examples/guests_examples.py tests/
git commit -m "feat(guests): guest routes scoped to the organization, 404 across orgs"
```

### Task 4: Otras rutas que reciben un guest, y el log de eventos

**Files:**
- Modify: `app/routers/organizations.py:442,496,576` (meetups de un guest, ban, unban)
- Modify: `app/routers/events.py:91-111` (`_org_scope`), `340-348` (`list_guest_events`), docstring del módulo 1-17
- Modify: `app/routers/meetups.py:580-589` (walk-in), `622-631` (`IntegrityError`), `174` (`_refetch_guest_or_500` sin cambio), y los `EventLog`/`MeetupRsvp` que se crean ahí con `org_id`
- Modify: `app/openapi_examples/events_examples.py`, `app/openapi_examples/meetups_examples.py` (rutas `/guests` citadas)
- Modify: `tests/test_guest_org_isolation.py`, `tests/test_events.py`, `tests/test_multi_tenant.py`, `tests/test_organizations.py`, `tests/test_meetups.py`

**Interfaces:**
- Consumes: `get_guest_in_org_or_404` (tarea 3).

- [ ] **Step 1: Agregar tests** a `tests/test_guest_org_isolation.py`: para `GET /organizations/{B}/guests/{ga.id}/meetups`, `PATCH .../ban`, `PATCH .../unban`, `GET /organizations/{B}/events/guests/{ga.id}` y `POST /organizations/{B}/meetups/{mB}/guests/{ga.id}/add-walkin`, `staff_b` (o un admin de B para ban/unban) recibe 404 sin el nombre de `ga`. Y:
  - `test_event_log_only_shows_own_org_events`: un `GUEST_DISPLAYNAME_CHANGED` de `ga` en A no aparece en `GET /organizations/{B}/events/`, aunque haya en B un guest con la misma cuenta.
  - `test_walkin_integrity_error_only_409_for_pkey`: con `monkeypatch` sobre `session.commit` para que lance un `IntegrityError` cuyo `orig.diag.constraint_name` es `meetup_rsvps_pkey`, el walk-in responde 409; con `fk_meetup_rsvps_guest_org`, el error se relanza y la respuesta no es 409 ni contiene el nombre del guest. (El chequeo previo de `meetups.py:591-603` ataja el duplicado normal antes del commit, así que sin el `monkeypatch` la rama de `IntegrityError` no se ejercita.)

- [ ] **Step 2: Correr y ver que fallan**

Run: `uv run pytest tests/test_guest_org_isolation.py -v`
Expected: FAIL en los tests nuevos.

- [ ] **Step 3: Implementar.** Reemplazar cada `session.get(Guest, guest_id)` de la lista por `get_guest_in_org_or_404`. `_org_scope(org_id)` pasa a `col(EventLog.org_id) == org_id` (se borra la unión con RSVPs y bans). El `except IntegrityError` del walk-in responde 409 solo si `exc.orig.diag.constraint_name == "meetup_rsvps_pkey"`; si no, relanza. Todo `MeetupRsvp(...)` creado en routers lleva `org_id`. Actualizar los textos que todavía citan `/guests` o guests globales: `organizations.py:447,502,582`, `events.py:352`, `meetups.py:571,586` y el docstring de `GuestDisplaynameSource` (`models.py:233-237`).

  Límite conocido, sin arreglo en este plan: un handle de mazmo llamado `meetups` en `GET .../guests/by-mazmo-handle/meetups` cae antes en `/{guest_id}/meetups` del router de organizations y da 422. Ese handle no existe hoy; si aparece, se cambia la ruta.

- [ ] **Step 4: Pasar los tests existentes de esos routers** a las rutas y helpers nuevos (`org=` explícito en `make_guest` donde el test usa dos orgs). Borrar los tests de `test_events.py` que verificaban que un evento global aparecía en orgs relacionadas, reemplazados por `test_event_log_only_shows_own_org_events`.

- [ ] **Step 5: Correr y ver que pasan**

Run: `uv run pytest tests/test_guest_org_isolation.py tests/test_events.py tests/test_multi_tenant.py tests/test_organizations.py tests/test_meetups.py -v`
Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add app/routers app/openapi_examples tests
git commit -m "feat(guests): org check on every route that takes a guest_id"
```

### Task 5: Sincronización con mazmo por org

**Files:**
- Modify: `app/services/sync.py` (`_build_guests` 179, `_fetch_guest_id_map` 203, `_build_rsvps` 218, los wrappers `_upsert_guests` 246 y `_upsert_mazmo_profiles` 250 y su llamada en `_sync_rsvps`, `upsert_guest_displaynames` 344, `_record_displayname` 419, `_restore_names_hidden_by_hash` 444 (recibe `org_id`), `upsert_mazmo_profiles` 482, `refresh_mazmo_guests` 558)
- Modify: `app/routers/guests.py` (llamada a `refresh_mazmo_guests`)
- Modify: `tests/test_sync.py`, `tests/test_sync_service.py`, `tests/test_guest_mazmo_refresh.py`

**Interfaces:**
- Produces:
  - `upsert_guest_displaynames(session, org_id: uuid.UUID, guests: list[Guest], anonymized_ids=frozenset()) -> None`
  - `upsert_mazmo_profiles(session, user_details: dict[MazmoUserId, MazmoUserEntry]) -> None` (ya no recibe el mapa de guests: la clave es la cuenta)
  - `refresh_mazmo_guests(session, settings, org_id: uuid.UUID) -> GuestMazmoRefreshResponse`

- [ ] **Step 1: Escribir tests** en `tests/test_sync.py`:
  - `test_same_account_in_two_orgs_creates_two_guests` (Review Focus 2): sincronizar un meetup de A y otro de B con la misma cuenta (mock de mazmo del archivo) deja dos guests, uno por org, y cada RSVP apunta al de su org.
  - `test_sync_in_b_does_not_touch_guest_of_a`: A editó a mano el nombre de su guest; una sincronización de B con otro nombre para esa cuenta no cambia el nombre, el historial ni los eventos del guest de A.
  - `test_sync_events_carry_meetup_org`: los `GUEST_DISPLAYNAME_CHANGED` de la sincronización tienen `org_id` del meetup.
  - `test_profile_upsert_is_one_row_per_account`: dos sincronizaciones de orgs distintas dejan una sola fila en `mazmo_profiles` para la cuenta.
  - En `tests/test_guest_mazmo_refresh.py`: `test_refresh_only_touches_own_org`: el refresh de B no cambia el nombre del guest de A con la misma cuenta, y `total` cuenta solo los guests de B.

- [ ] **Step 2: Correr y ver que fallan**

Run: `uv run pytest tests/test_sync.py tests/test_guest_mazmo_refresh.py -v`
Expected: FAIL.

- [ ] **Step 3: Implementar** según la sección "Sincronización con mazmo" del spec: `_build_guests` setea `org_id=self._meetup.org_id`; los `on_conflict` de guests usan `index_elements=["org_id", "mazmo_user_id"]` (líneas 389 y 409); `_fetch_guest_id_map`, `_restore_names_hidden_by_hash` y `refresh_mazmo_guests` filtran por `Guest.org_id`; `_build_rsvps` setea `org_id`; `_record_displayname` recibe `org_id` y lo pone en el evento; las filas de los dos upserts se ordenan por `mazmo_user_id` antes del `pg_insert`. `upsert_mazmo_profiles` hace upsert en `MazmoProfile` con `index_elements=["mazmo_user_id"]` y conserva la regla de cuentas anonimizadas (solo flags y `synced_at`). Actualizar los docstrings que dicen "global".

- [ ] **Step 4: Pasar los tests existentes** de los tres archivos a `MazmoProfile` y a las firmas nuevas.

- [ ] **Step 5: Correr y ver que pasan**

Run: `uv run pytest tests/test_sync.py tests/test_sync_service.py tests/test_guest_mazmo_refresh.py tests/test_guests.py -v`
Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add app/services/sync.py app/routers/guests.py tests
git commit -m "feat(sync): guests and RSVPs synced per organization, profile per account"
```

### Task 6: Estadísticas con el perfil por cuenta

**Files:**
- Modify: `app/services/stats/demographics.py:144,161`, `app/services/stats/segments.py:285-292`, `app/services/stats/retention.py:283-285,394-402,436-440,475-482`
- Modify: `tests/test_stats_demographics.py`, `tests/test_stats_segments.py`, `tests/test_stats_retention.py`, `tests/test_stats_no_shows.py`, `tests/test_guest_type.py:1016`, `tests/test_meetups.py:2172-2265`

**Interfaces:**
- Consumes: `MazmoProfile`, `Guest.mazmo_user_id`.

- [ ] **Step 1: Escribir el test** `test_demographics_reads_profile_by_account` en `tests/test_stats_demographics.py`: dos guests de orgs distintas con la misma cuenta y un solo `MazmoProfile(gender="FEMALE", age=30)`; las demográficas de cada org cuentan a su guest con ese género y edad.

- [ ] **Step 2: Correr y ver que falla**

Run: `uv run pytest tests/test_stats_demographics.py -v`
Expected: FAIL (`GuestMazmoProfile` no existe).

- [ ] **Step 3: Implementar.** Cada `outerjoin(GuestMazmoProfile, GuestMazmoProfile.guest_id == X.guest_id)` pasa a unir `Guest` (si la consulta no lo tiene ya) y `outerjoin(MazmoProfile, MazmoProfile.mazmo_user_id == Guest.mazmo_user_id)`. Los `group_by` que nombran columnas del perfil cambian de clase, no de forma.

- [ ] **Step 4: Pasar los tests existentes** de la lista: `GuestMazmoProfile(guest_id=g.id, ...)` pasa a `MazmoProfile(mazmo_user_id=g.mazmo_user_id, ...)`. Donde el guest del test no tiene cuenta (`mazmo_user_id=None`) y el test necesita perfil, darle una cuenta única.

- [ ] **Step 5: Correr y ver que pasan**

Run: `uv run pytest tests/test_stats_demographics.py tests/test_stats_segments.py tests/test_stats_retention.py tests/test_stats_no_shows.py tests/test_guest_type.py tests/test_meetups.py -v`
Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add app/services/stats tests
git commit -m "feat(stats): join the Mazmo profile by account"
```

### Task 7: Suite completa, seed, OpenAPI

**Files:**
- Modify: `scripts/seed_e2e.py:100-160` (guests con `org_id` de la org e2e; `_upsert_guest` busca por org; RSVPs con `org_id`)
- Modify: `tests/test_seed_e2e.py` y cualquier test que siga fallando
- Modify: `openapi.json` (generado)
- Modify: `CLAUDE.md` del backend (sección de patrones: un guest siempre se busca con `get_guest_in_org_or_404`)

- [ ] **Step 1: Correr la suite entera y listar lo que falla**

Run: `uv run pytest -q`
Expected: solo fallan tests que todavía usan rutas `/guests` viejas, `GuestMazmoProfile` o guests sin org. Ninguno de los archivos de las tareas 1 a 6.

- [ ] **Step 2: Arreglarlos** con los mismos cambios mecánicos de las tareas 3 a 6. Hay tests que asumen un mismo guest en dos orgs (por ejemplo `test_guest_attendance.py:297-317`, `test_events.py:438-500`, `test_guests.py:974`, `test_stats_segments.py:288`): esos se reescriben con dos guests, uno por org, o se borran si lo que probaban ya no existe (anotar cuáles en el commit). Si un test falla por otra razón, es un bug de una tarea anterior: arreglarlo en el código, no en el test. `grep -rnw 'GuestMazmoProfile\|guest_mazmo_profile' app tests scripts` (con `-w`, para no contar `GuestMazmoProfilePublic`, que se queda) y `grep -rn '[" ]/guests/' app tests scripts` no tienen que devolver nada, salvo las migraciones 0019 y 0027.

- [ ] **Step 3: Regenerar OpenAPI**

Run: `uv run python scripts/generate_openapi.py`
Expected: `openapi.json` sin rutas `/guests/...` sueltas y sin `synced_at`.

- [ ] **Step 4: Verificar todo**

Run: `uv run ruff format --check && uv run ruff check && uv run basedpyright && uv run pytest -q`
Expected: todo verde.

- [ ] **Step 5: Commit**

```bash
git add -A
git commit -m "chore(guests): finish per-org guests across tests, seed and OpenAPI"
```

### Task 8: Reporte previo, runbook y ensayo sobre una copia de producción

**Files:**
- Create: `scripts/sql/guests_per_org_report.sql`
- Create: `docs/runbooks/guests-por-organizacion.md`

Esta tarea necesita un backup real de producción. Si el ejecutor no tiene acceso, deja los dos archivos escritos y el ensayo para hacerlo con el usuario.

- [ ] **Step 1: Escribir el reporte** (solo `SELECT`, contra el esquema de antes, se corre con `psql -f`). Secciones, cada una con su título en un `\echo`:
  1. Guests por cantidad de orgs (1, 2, 3+).
  2. Huérfanos que se van a borrar: `id`, `displayname`, `mazmo_user_id`, filas de historial y eventos.
  3. Eventos con `org_id` nulo, por `event_type`; y cuántos de esos no tienen `guest_id` (tiene que ser 0, decisión 1).
  4. Eventos cuyo `org_id` no coincide con la org de su `meetup_id` (tiene que ser 0; si no, la FK `fk_event_log_meetup_org` falla).
  5. Definición de las FKs que la migración va a borrar (`pg_get_constraintdef` de las constraints de `meetup_rsvps`, `organization_bans` y `event_log`), para comparar con lo que asume la migración.

- [ ] **Step 2: Escribir el runbook** `docs/runbooks/guests-por-organizacion.md`, en castellano, con estos pasos y el comando de cada uno: backup manual (mismo mecanismo que el automático, `docs/superpowers/specs/2026-04-12-db-backup-design.md`); restaurarlo en una base aparte con `scripts/restore_backup.sh`; correr el reporte sobre la copia; correr `alembic upgrade head` sobre la copia y `scripts/sql/row_counts.sql` antes y después; el orden del corte (sección "Despliegue" del spec); cómo se ve una verificación fallida (el servicio `migrate` reinicia sin parar por `restart: on-failure`, `docker-compose.yml:51`; se lee el `RAISE EXCEPTION` en sus logs y se para el deploy); y la vuelta atrás: restaurar el backup del paso 1, con la advertencia de que se pierde lo escrito después.

- [ ] **Step 3: Ensayo.** Seguir el runbook hasta `alembic upgrade head` sobre la copia restaurada.
Expected: el reporte muestra 0 en las secciones 3 (sin `guest_id`) y 4; la migración termina sin error; los conteos de RSVPs y bans son iguales antes y después.

- [ ] **Step 4: Commit y PR**

```bash
git add scripts/sql/guests_per_org_report.sql docs/runbooks/guests-por-organizacion.md
git commit -m "docs(guests): pre-migration report and cutover runbook"
git push
gh pr create --base main --title "Guests per organization" --body "..."
```

El cuerpo del PR dice que no se mergea hasta el corte y enlaza el runbook.

---

## Parte B: Velvet (`velvet`, rama `feat/guests-por-organizacion`)

### Task 9: Rutas y query keys por org

**Files:**
- Modify: `src/api/types.ts` (generado desde el backend local, decisión 7)
- Modify: `src/api/queryKeys.ts:22-31,140-166,193-206` y `src/api/queryKeys.test.ts`
- Modify: `src/features/guests/api/*.ts` (`useGuest`, `useAddGuest`, `useEditGuest`, `useGuestHistory`, `useMazmoLink`, `useRefreshFromMazmo`, `useBanGuest`, `useUnbanGuest`), `src/domain/guest/useAllGuests.ts`, `src/features/meetups/api/useSyncMeetup.ts`
- Modify: `src/features/guests/components/ProfileIds.tsx:49`, `src/tests/factories/guest.ts:15` y `cypress/e2e/guests/guest-profile.cy.ts:28` (sin `synced_at`)
- Modify: tests con las claves viejas: `src/features/guests/api/useBanGuest.test.ts:53`, `src/features/guests/api/useUnbanGuest.test.ts:50`, `meetupMutations.test.tsx:117-120`

**Interfaces:**
- Produces:
  - `allGuestsKey(orgId: string)` -> `["guests", orgId]`
  - `guestKey(orgId: string, guestId: string)` -> `["guest", orgId, guestId]`
  - `guestHistoryKey(orgId: string, guestId: string)` -> `[...guestKey(orgId, guestId), "displayname-history"]`
  - `invalidateGuestIdentity(queryClient, orgId, guestId)`, `invalidateAllGuestIdentities(queryClient, orgId)`; `invalidateGuestBan` usa `guestKey(orgId, guestId)`. Las tres invalidan solo claves de esa org (`statsOrgKey(orgId)`, `orgMeetupGuestsKey(orgId)`, `bannedGuestsKey(orgId)`), no las raíces: un guest ya no aparece en otra org.

- [ ] **Step 1: Generar los tipos desde el backend local**

Run, con el `openapi.json` de la rama del backend (no el del checkout principal, que puede estar en otra rama): `git -C ../alter-tracker-backend show docs/guests-por-organizacion:openapi.json > /tmp/openapi-guests-org.json && npx openapi-typescript /tmp/openapi-guests-org.json -o src/api/types.ts && npx prettier --write src/api/types.ts`
Expected: `npm run check` falla en cada llamada a `"/guests/..."` (rutas que ya no existen en los tipos). Esa lista es el trabajo de esta tarea.

- [ ] **Step 2: Escribir los tests** en `src/api/queryKeys.test.ts`:
  - `allGuestsKey` y `guestKey` de dos orgs distintas son distintas (Review Focus: el selector de walk-in no muestra guests en caché de otra org).
  - `invalidateGuestIdentity(qc, "A", "g1")` invalida `guestKey("A", "g1")` y `allGuestsKey("A")`, y no toca `allGuestsKey("B")`.
  - `invalidateAllGuestIdentities(qc, "A")` no toca claves de `"B"`.

- [ ] **Step 3: Correr y ver que fallan**

Run: `npm run test:run -- src/api/queryKeys.test.ts`
Expected: FAIL.

- [ ] **Step 4: Implementar.** Las claves e invalidaciones según Interfaces. Cada hook de la lista toma `orgId` de `useOrg()` (`src/domain/session/OrgContext.tsx:86`) y llama a `"/organizations/{org_id}/guests/..."` con `params.path.org_id`. Borrar la línea de `synced_at` de `ProfileIds` y de la factory.

- [ ] **Step 5: Verificar**

Run: `npm run check && npm run test:run`
Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add src
git commit -m "feat(guests): guest endpoints and caches scoped to the active org"
```

### Task 10: Cambiar de org en la página de un guest

**Files:**
- Modify: `src/features/guests/GuestDetailPage.tsx`
- Modify: `src/features/guests/GuestDetailRoute.cy.tsx`

- [ ] **Step 1: Escribir los tests de componente** en `GuestDetailRoute.cy.tsx`:
  - `goes back to the guest list when the active org changes`: montar en `/guests/g1` con org A, cambiar la org activa a B; la ruta pasa a `/guests`.
  - `stays on the page while the org loads`: montar con org activa `null` (SITE_ADMIN mientras carga la lista de orgs, `OrgContext.tsx:54-57`) y después A; la ruta sigue en `/guests/g1`.
  - `shows unavailable for a guest of another org` (Review Focus 1): el stub de `GET /organizations/{org_id}/guests/{guest_id}` responde 404; se ve `GuestProfileUnavailable` y no se reintenta.

- [ ] **Step 2: Correr y ver que falla el primero**

Run: `npx cypress run --component --spec src/features/guests/GuestDetailRoute.cy.tsx`
Expected: FAIL en `goes back to the guest list...`.

- [ ] **Step 3: Implementar** en `GuestDetailPage`: guardar el primer `orgId` no vacío que devuelve `useOrg()`; si después devuelve otro `orgId` no vacío, `navigate("/guests", { replace: true })`. Pasar de vacío a una org no cuenta como cambio. Los links `/guests/${id}` de eventos (`EventRow.tsx:50`) y de estadísticas no cambian: esas pantallas ya son de la org activa.

- [ ] **Step 4: Verificar**

Run: `npx cypress run --component --spec src/features/guests/GuestDetailRoute.cy.tsx`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/features/guests
git commit -m "feat(guests): leave a guest's page when switching organization"
```

### Task 11: Stubs de Cypress y verificación completa

**Files:**
- Modify: `cypress/support/routes/*.ts` y los specs de `cypress/e2e/` que stubbean `/guests` (241 apariciones hoy: `grep -rn "/guests" cypress`)
- Modify: componentes `.cy.tsx` que stubbean `/guests`

- [ ] **Step 1: Pasar los stubs a las rutas nuevas**: `"/guests/..."` pasa a `"/organizations/{org_id}/guests/..."`. Los que ya son `/organizations/{org_id}/guests/banned` y similares no cambian.

- [ ] **Step 2: Verificar todo lo que corre CI** (`velvet/CLAUDE.md`, regla 5)

Run: `npm run check && npm run test:run && npm run test:ct && npm run test:e2e && npm run build`
Expected: todo verde. `grep -rn '"/guests' src cypress | grep -v "^src/api/types.ts"` solo devuelve rutas del front (`/guests`, `/guests/:guestId`), no del API.

- [ ] **Step 3: Revisión y PR.** Correr `/code-review` sobre el diff (regla 6 de `velvet/CLAUDE.md`), arreglar lo que corresponda, y abrir el PR contra `main` diciendo que no se mergea hasta el corte y que depende del PR del backend.

```bash
git push -u origin feat/guests-por-organizacion
gh pr create --base main --title "Guests per organization" --body "..."
```

---

## Parte C: corte

### Task 12: Corte en ventana de mantenimiento

Se hace con el usuario, siguiendo `docs/runbooks/guests-por-organizacion.md`. No el día de un alter ni en las horas previas.

- [ ] **Step 1:** Avisar a los usuarios de Velvet la ventana. Nadie crea guests durante la ventana.
- [ ] **Step 2:** Backup manual y restore de prueba (runbook). Correr el reporte sobre la copia y revisar que las secciones 3 y 4 den 0.
- [ ] **Step 3:** Mergear el PR del backend. Verificar en los logs que `migrate` terminó una vez, sin reinicios, y que la API responde.
- [ ] **Step 4:** En Velvet, `npm run generate:api` (ahora lee el `openapi.json` de `main`) y confirmar que no hay diff contra la rama; si lo hay, commitearlo. Mergear el PR de Velvet.
- [ ] **Step 5:** Probar Velvet con una cuenta de cada org: lista de guests, perfil de un guest, walk-in, sincronizar un alter, log de eventos. Con la cuenta de B, abrir la URL de un guest de A: "no disponible".
- [ ] **Step 6:** Cerrar el mantenimiento. Anotar el corte en `club-vanta-com/docs/decisiones.md`.
