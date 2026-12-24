# CLAUDE.md - Alter Tracker Backend

Guía de prácticas de código para este repositorio. Refleja patrones ya establecidos - seguirlos mantiene el código coherente.

---

## Proyecto

API FastAPI en Python 3.13 para gestionar el control de puerta de eventos comunitarios. Sincroniza RSVPs desde Mazmo, registra check-ins, mantiene un audit trail completo, y gestiona bans de guests.

**Stack**: FastAPI · PostgreSQL 18 · SQLModel (Pydantic + SQLAlchemy) · Alembic · structlog · Argon2 · JWT (HS256) · httpx

---

## Arquitectura (capas)

```
routers -> schemas -> services -> models -> database
```

| Capa | Qué hace | No hace |
|------|----------|---------|
| `app/routers/` | HTTP handling, auth deps, error conversion, logging de acciones | Lógica de negocio compleja |
| `app/schemas/` | Validación Pydantic v2, shapes de request/response | Tocar DB |
| `app/services/` | Lógica de negocio pura, llamadas externas (Mazmo) | Imports de FastAPI, HTTPException |
| `app/models/` | SQLModel tables, relaciones, enums de dominio | Validación HTTP |
| `app/core/deps.py` | Cadena de auth via dependency injection | - |

---

## Configuración (`app/core/config.py`)

- `Settings(BaseSettings)` de pydantic-settings. Todo viene de env vars o `.env`.
- Campos requeridos sin default: `database_url`, `jwt_signing_key`. Pydantic falla en startup si faltan.
- Singleton cacheado con `@lru_cache` en `get_settings()`.
  - En **routers**: inyectar como `settings: Settings = Depends(get_settings)` para que sea overrideable en tests.
  - En **inicialización de módulo** (engine, security): llamar directamente `get_settings()`.

```python
# Correcto en routers
async def my_route(settings: Settings = Depends(get_settings)): ...

# Correcto en módulo (database.py, security.py)
settings = get_settings()
engine = create_engine(settings.database_url, ...)
```

---

## Logging (`app/core/logging.py`)

Usar `structlog`. El request ID se inyecta automáticamente en todos los logs del request via `RequestContextMiddleware`.

```python
import structlog
log = structlog.get_logger(__name__)  # siempre con __name__, al inicio del módulo

# Log con contexto (keyword args -> campos JSON en producción)
log.info("Check-in recorded", guest_id=123, meetup_id="abc-uuid", staff="carlos")

# Bind contexto persistente para el scope
log = log.bind(meetup_id=str(meetup_id))
log.info("Sync started")   # incluye meetup_id automáticamente
log.info("Sync complete")  # incluye meetup_id automáticamente
```

**Regla**: logear **después** de que la acción ocurre (post-commit), no antes.

- Dev: pretty console con colores (`json_logs=False`)
- Producción: JSON para OCI Logging (`json_logs=True`)
- Silenciados: `httpx`, `httpcore`, `sqlalchemy.engine`

---

## Patrones de routers

### Estructura de archivo

```python
"""
Nombre del router

POST /resource/  -> descripción
GET  /resource/  -> descripción
"""
import structlog
from fastapi import APIRouter, Depends, HTTPException, status
...

log = structlog.get_logger(__name__)
router = APIRouter(prefix="/resource", tags=["resource"])


def _get_thing_or_404(session: Session, thing_id: ...) -> Thing:
    """Helpers privados reutilizables dentro del archivo."""
    thing = session.get(Thing, thing_id)
    if not thing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=(...))
    return thing


@router.post(
    "/",
    response_model=ThingPublic,
    status_code=status.HTTP_201_CREATED,
    summary="Create a thing",          # siempre incluir summary
    responses=CREATE_THING_RESPONSES,  # OpenAPI examples
)
async def create_thing(                # siempre async def
    payload: ThingCreate,
    session: Session = Depends(get_session),
    _staff: User = Depends(get_approved_user),  # _ cuando no se usa el objeto
) -> Thing:
    ...
```

### Auth dependencies

```python
# Solo verificar auth, sin usar el objeto
_staff: User = Depends(get_approved_user)
_admin: User = Depends(get_site_admin)

# Cuando necesitás el usuario (para audit log, etc.)
staff: User = Depends(get_approved_user)
admin: User = Depends(get_site_admin)
```

Rutas con `{org_id}`: lecturas con `get_org_member` (base de miembro), y todo lo demas con `require_org_permission(OrgPermission.X)` (el permiso de la tabla 3.2 del spec de roles). Si la ruta decide algo adentro segun el rol, `access: OrgAccess = Depends(get_org_access)` y `access.can(...)`. Nunca comparar roles a mano: una ruta nueva entra en `CALLS` y `ROUTE_PERMISSIONS` (`tests/test_route_permissions.py`, `tests/test_org_access.py`), o falla el test.

### Guests por organizacion

Un guest pertenece a una sola org (`Guest.org_id`). Toda ruta que recibe un `guest_id` lo busca con `get_guest_in_org_or_404` (`app/routers/guest_access.py`), nunca con `session.get(Guest, ...)`: un guest de otra org responde 404 igual que uno inexistente. Las rutas de guests viven bajo `/organizations/{org_id}/guests/...`.

```python
guest = get_guest_in_org_or_404(session, org_id, guest_id)
```

### Telefonos, lock por org e integraciones

- Un telefono se normaliza solo con `normalize_phone` (`app/services/phone.py`: E.164, moviles argentinos siempre `+549...`) y se loguea o se escribe en un `reason` solo con `mask_phone`.
- Toda escritura que puede chocar con una fusion o una sincronizacion de la misma org (`_sync_rsvps`, la fusion de guests, la aprobacion de una solicitud, un cambio de telefono, el alta, el cambio de rol o la baja de un miembro, toda escritura de roles y el alta de un API token, por el tope de tokens por org) empieza con `lock_org(session, org_id)` (`app/services/org_lock.py`, advisory lock de transaccion) y hace un solo commit, que lo suelta.
- Las rutas de integraciones se autentican con `require_token_permission(...)` o `get_token_principal` (`/integrations/...`) y `get_token_principal_any_ip` (`/api-tokens/verify`: sin filtro de IP, con su cupo `verify`, sin tocar `last_used_at`), nunca con `get_current_user`.
- Una ruta con `{org_id}` acepta un usuario o un API token solo si depende de `require_org_access(<permiso de usuario o None>, <permiso de token>, external=<peso>)` (`app/core/deps.py`), que tambien da el `OrgActor` para `EventLog(**actor.actor_ref().event_fields())` y `actor.log_fields(...)`. Las demas rutas son solo JWT (`get_org_access`, `require_org_permission`, `get_site_admin`) y un token recibe 401: con `{org_id}`, solo `PATCH /organizations/{org_id}`, las escrituras de miembros, `api-tokens` y `roles` (spec de tokens 8.1). Cada ruta que acepta tokens figura en `TOKEN_ROUTES` de `tests/test_route_permissions.py`, y el cuerpo que ve un usuario no cambia: el recorrido compara con `tests/snapshots/route_walk.json`, que no se regraba para que un refactor pase.
- Todo camino que autentica un token pasa por `authenticate_token` (`app/services/api_tokens.py`): ventana, filtro de IP, cupo y `last_used_at` en un solo lugar. Las reglas de crear y editar tokens (tope del creador, `requires`, contacto con vencimiento) viven en `app/services/api_token_admin.py` y se chequean sobre el token resultante. El catalogo es `app/core/token_permissions.py`.

### Datos de contacto

- `phone`, `instagram_username` y Telegram solo los ve y los carga quien tiene `guests:contact` en la org (ADMIN y SITE_ADMIN siempre). Un API token de la org los ve con `contact:read` y los carga con `contact:edit`. `can_see_contact(org_id, principal, access)` (`app/core/deps.py`) es el unico lugar que decide quien los ve, y `_require_contact_access` (`app/routers/guests.py`) quien los carga. La redaccion ocurre al serializar (`field_serializer` + `app/core/contact.py`) y niega por defecto.
- Una ruta nueva con `{org_id}` que devuelva guests, solicitudes o eventos necesita `contact_scope` (si acepta tokens) o `contact_scope_user` (solo JWT), en el router o en la ruta, y entra en el recorrido de `tests/test_contact_visibility.py`. Un schema nuevo con esos campos necesita su `field_serializer`.

### Avisos push

- El despachador de avisos de solicitudes nuevas vive en el `lifespan` (`app/jobs/push_dispatcher.py`, logica en `app/services/push_dispatch.py`) y solo arranca con claves VAPID validas: los tests y un entorno sin claves no lo corren.
- Excepcion a "Mensajes de error": en las rutas `/push` el `detail` es un codigo corto para Velvet (`push_disabled`, `push_not_eligible`, `push_endpoint_taken`, `unsupported_push_service`), no una frase "Cannot X:". Velvet se construye contra esos codigos exactos: no cambiarlos.
- El despachador toma el meetup `FOR SHARE` antes de cualquiera de sus solicitudes y hace un commit por meetup (con el advisory lock tomado de nuevo): finalizar toma el meetup `FOR UPDATE` y despues sus solicitudes, y una fusion de guests actualiza solicitudes de varios meetups en un solo UPDATE. Una transaccion que sostenga filas de dos meetups, o las filas antes que el meetup, puede dar deadlock.
- Quien recibe y quien puede suscribirse lo decide `app/services/org_roles.py` (miembro real con el rol de sistema ADMIN), en un solo lugar.
- El rol de un miembro es `user_organizations.role_id` -> `org_roles` (`system_key` ADMIN o STAFF, o un rol propio). La columna vieja `user_organizations.role` ya no existe (migracion 0037); el `role` de la API es legado y se calcula desde `system_key`. Una org nueva necesita `ensure_system_roles` en el mismo commit.
- Las reglas de las escrituras de roles y miembros (escalada, reservados, ultimo admin, eventos `ORG_ROLE_*` y `ORG_MEMBER_*`) viven en `app/services/org_role_admin.py`: no agregan nada a la sesion antes de validar todo, y el router hace un solo commit. Los admins activos (`active_admin_ids`) y los destinatarios del push son hoy la misma regla pero funciones separadas: abrir el push a otro rol no puede tocar la regla del ultimo admin.
- El texto del push es ASCII y nunca lleva telefono, Instagram, Telegram ni alias. Nunca loguear el endpoint de una suscripcion (es una URL de capacidad): `endpoint_host`.

### HTTP status codes

| Situación | Status |
|-----------|--------|
| Create exitoso | 201 |
| Duplicado, estado inválido | 409 |
| Not found | 404 |
| Sin permisos | 403 |
| Mazmo retornó error | 502 |
| Mazmo no responde | 504 |
| Error interno (nunca debería pasar) | 500 |

### Mensajes de error

Todos los `HTTPException` detail siguen este patrón:

```python
raise HTTPException(
    status_code=status.HTTP_409_CONFLICT,
    detail=(
        f"Cannot check in: guest '{guest.username}' (mazmo_user_id={mazmo_user_id}) "
        f"is already checked in. They arrived at {rsvp.arrival_time} "
        f"(arrival #{rsvp.arrival_order}). "
        f"To undo this, use PATCH /meetups/{meetup_id}/guests/{mazmo_user_id}/undo-checkin."
    ),
)
```

1. `"Cannot X:"` - qué falló
2. Contexto y valores relevantes (IDs, nombres, timestamps)
3. Qué hacer para resolverlo (`Try...`, `Use...`, `List ... to find...`)

### Commits y sesión

```python
session.add(thing)
session.commit()
session.refresh(thing)  # para obtener campos generados por DB (id, timestamps, trigger)
return thing
```

### Concurrencia

Usar `.with_for_update()` cuando la operación posterior depende del estado leído:

```python
rsvp = session.exec(
    select(MeetupRsvp)
    .where(...)
    .with_for_update()  # row lock hasta el commit
).first()
```

Capturar `IntegrityError` post-commit para race conditions:

```python
try:
    session.commit()
except IntegrityError:
    session.rollback()
    raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=(...)) from None
```

### Audit trail

Todo CHECK_IN, BAN, UNBAN, etc. crea un `EventLog` **en el mismo commit**:

```python
event = EventLog(
    event_type=EventType.CHECK_IN,
    actor_id=staff.id,
    guest_id=mazmo_user_id,
    meetup_id=meetup_id,
)
session.add(rsvp)
session.add(event)
session.commit()  # atómico: o ambos o ninguno
```

---

## Modelos SQLModel (`app/models/models.py`)

```python
class Thing(SQLModel, table=True):
    __tablename__ = "things"  # siempre explícito

    # PK autoincrement
    id: int | None = Field(default=None, primary_key=True)

    # PK UUID
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)

    # Campos indexados (para filtros y ordenamiento frecuente)
    name: str = Field(index=True)
    is_active: bool = Field(default=False, index=True)

    # Timestamps con timezone
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
```

### Enums

`StrEnum` para valores que viven como strings en DB - no son tipos Postgres nativos:

```python
class PossibleRoles(StrEnum):
    STAFF = "STAFF"
    ADMIN = "ADMIN"

class EventType(StrEnum):
    CHECK_IN = "CHECK_IN"
    BAN = "BAN"
    ...
```

### Domain types

`NewType` para distinguir IDs externos de internos:

```python
# app/domain_types/types.py
MazmoUserId = NewType("MazmoUserId", int)

# En modelo SQLModel (necesita sa_type explícito)
guest_id: MazmoUserId = Field(foreign_key="guests.mazmo_user_id", sa_type=Integer)

# Al construir
rsvp = MeetupRsvp(guest_id=MazmoUserId(some_int), ...)
```

### Soft deletes

Nunca `DELETE` usuarios. Usar flags:

```python
is_disabled: bool = Field(default=False)
disabled_at: datetime | None = Field(default=None)
disabled_by_id: int | None = Field(default=None, foreign_key="users.id")
disabled_reason: str | None = Field(default=None, max_length=500)
```

### Queries

```python
# Lookup por PK
session.get(Model, pk_value)

# Query con filtros
session.exec(select(Model).where(Model.field == value)).first()
session.exec(select(Model).where(Model.field == value)).all()

# Eager loading de relaciones
session.exec(
    select(Model)
    .where(...)
    .options(selectinload(Model.relationship))
).all()
```

---

## Schemas Pydantic v2 (`app/schemas/`)

```python
from pydantic import ConfigDict
from sqlmodel import SQLModel

class ThingPublic(SQLModel):
    model_config = ConfigDict(from_attributes=True)  # siempre en response schemas

    id: int
    name: str

# Conversión ORM -> schema
return ThingPublic.model_validate(orm_thing)
```

- Un archivo por dominio (`guests.py`, `meetups.py`, etc.)
- Re-exportar todo desde `app/schemas/__init__.py`
- Naming: `XxxPublic` (response), `XxxCreate` / `XxxRequest` (request)
- Nunca usar ORM models directamente como `response_model`

---

## Type checking

- `basedpyright` strict - correr antes de commit: `basedpyright`
- Sintaxis Python 3.12+: `X | Y` en lugar de `Optional[X]` / `Union[X, Y]`
- `# type: ignore[specific-error-code]` solo para falsos positivos conocidos, nunca `# type: ignore`
- `TypedDict` para dicts con shape definida: `class JWTPayload(TypedDict): sub: str; role: str`
- `typing.Annotated` para combinar tipos con FastAPI `Field()`: `Annotated[int, Field(gt=0)]`

---

## Servicios (`app/services/`)

- Sin imports de `fastapi`, sin `Depends`, sin `HTTPException`
- Errores propios que el router convierte:
  - `MazmoNetworkError` -> 504
  - `MazmoAPIError` -> 502
- Reciben `session: Session`, `settings: Settings` como argumentos (no vía DI)
- `async` cuando hacen I/O (httpx, etc.)

```python
# services/mazmo.py
class MazmoNetworkError(Exception): ...
class MazmoAPIError(Exception): ...

class MazmoClient:
    async def __aenter__(self): ...
    async def __aexit__(self, ...): ...

# En el router
try:
    async with MazmoClient(settings) as client:
        result = await client.do_thing()
except MazmoNetworkError as exc:
    raise HTTPException(status_code=504, detail=f"... {exc}") from exc
except MazmoAPIError as exc:
    raise HTTPException(status_code=502, detail=f"... {exc}") from exc
```

---

## OpenAPI examples (`app/openapi_examples/`)

Cada router tiene su archivo correspondiente con ejemplos de request y response para Swagger.

```python
# openapi_examples/meetups_examples.py
CREATE_MEETUP_REQUEST_EXAMPLES = {
    "example_name": {"summary": "...", "value": {...}},
}
CREATE_MEETUP_RESPONSES = {
    409: {"description": "...", "content": {...}},
}

# En el router
@router.post(
    "/",
    responses=CREATE_MEETUP_RESPONSES,
)
async def create_meetup(
    payload: Annotated[MeetupCreate, Body(openapi_examples=CREATE_MEETUP_REQUEST_EXAMPLES)],
    ...
```

---

## Tests (`tests/`)

### Infraestructura

```
setup_test_database (session-scoped)
  -> Crea DB test, corre migrations, seed roles, crea trigger set_arrival_order
  -> Corre UNA VEZ por sesión de tests

session (function-scoped)
  -> Wraps cada test en transacción
  -> Rollback automático al final -> tests aislados sin cleanup manual

client (function-scoped)
  -> TestClient con get_session overrideado para compartir la transacción del test
  -> La app y el test ven los mismos datos
```

**Nunca mockear la DB**. Se usa PostgreSQL real (base de datos de test).

### Helpers de conftest

```python
from tests.conftest import make_user, make_guest, make_meetup, make_rsvp

# Usan session.flush() (no commit) para obtener IDs sin salir de la transacción
guest = make_guest(session, mazmo_user_id=1, username="alice")
meetup = make_meetup(session, name="Alter #5")
rsvp = make_rsvp(session, meetup=meetup, guest=guest)
```

Fixtures de auth listas para usar: `admin_headers`, `staff_headers`, `pending_user`.

### Naming de tests

```
test_<acción>_<condición>_<resultado_esperado>

test_create_meetup_returns_201_with_meetup_data
test_create_meetup_returns_409_for_duplicate_url
test_checkin_returns_404_when_guest_not_rsvped
```

### Estructura de test

```python
def test_checkin_returns_409_when_already_arrived(
    client: TestClient, staff_headers: dict, session: Session
):
    """
    Verify that checking in an already-arrived guest returns 409.

    WHY: Prevents double check-ins from duplicate button presses.
    """
    # Arrange
    guest = make_guest(session, mazmo_user_id=1)
    meetup = make_meetup(session)
    make_rsvp(session, meetup=meetup, guest=guest, has_arrived=True)

    # Act
    resp = client.post(
        f"/meetups/{meetup.id}/guests/1/checkin",
        headers=staff_headers,
    )

    # Assert
    assert resp.status_code == status.HTTP_409_CONFLICT
```

### Mocking de Mazmo

Parchear en el **punto de importación**, no en la definición:

```python
# Para tests de sync
@pytest.fixture
def mock_mazmo():
    with patch("app.services.sync.MazmoClient") as MockClass:
        mock = AsyncMock()
        mock.__aenter__.return_value = mock
        mock.__aexit__.return_value = None
        MockClass.return_value = mock
        yield mock

# Para tests de guests router
with patch("app.routers.guests.MazmoClient") as MockClass: ...
```

---

## Migrations (Alembic)

- Archivos en `alembic/versions/`, nombrados `NNNN_descripcion_corta.py`
- Siempre incluir `down_revision` correcta para reversibilidad
- Data migrations (backfills) van en la misma migration que el schema change cuando son pequeñas
- Ejecutar: `alembic upgrade head`
- Nueva migration: `alembic revision --autogenerate -m "descripcion"`

---

## Comandos de desarrollo (devenv)

```bash
dev-backend    # Levanta el servidor FastAPI (uvicorn)
db-start       # Inicia PostgreSQL en Docker
db-migrate     # Corre alembic upgrade head
db-revision    # Genera nueva migration autogenerate
seed-admin     # Crea usuario admin inicial
run-tests      # pytest
coverage       # pytest con reporte de cobertura
lint           # ruff check
format         # ruff format
```

---

## Produccion: la instancia OCI

El README tiene la guia para humanos y `docs/runbooks/oci-migration.md` la migracion, el cutover y el rollback. Esta seccion es para agentes: todo con comandos no interactivos.

### Datos fijos

| Que | Valor |
|-----|-------|
| Instancia | A1 Always Free (1 OCPU, 4 GB, aarch64), Oracle Linux 9, `sa-valparaiso-1`, compartment `alter-tracker`. OCID: `tofu -chdir=infra/oci output -raw instance_id` |
| IaC | `infra/oci/` (state en Object Storage via backend s3). AWS se dio de baja el 2026-11-29: no queda infra ahi |
| API publica | `https://api-alter-tracker.club-vanta.com` por Cloudflare Tunnel (`cloudflared` en el compose). Hostname de prueba: `api-alter-tracker-oci.club-vanta.com` |
| Puertos abiertos | Ninguno. Deploy por Run Command, shell por OCI Bastion |
| Archivos en el server | `/opt/alter-tracker/current` -> release del ultimo deploy (repo completo en ese commit). `/usr/local/bin/alter-deploy` |
| Contenedores | `alter-tracker-{db,app,weather-worker,cloudflared,backup}-1` |
| Secrets | OCI Vault, secret `alter-tracker-backend-secrets`, los lee `deploy.sh` con instance principal. Nunca leerlos desde afuera. El secret `alter-tracker-backend-vapid` (claves del push, opcional: con `{}` el push queda apagado) lo crea tofu y lo carga `infra/oci/scripts/set-vapid-secret.sh`, que solo imprime la clave publica |
| Logs | OCI Logging, log group `alter-tracker-backend`, log `server`. En el server: `/var/log/alter-tracker/deploy.log` y `docker logs` |
| Organizaciones | Club Vanta tiene slug `club-vanta`. La base es multi-organizacion: hay otras orgs que no se exponen en nada publico. |
| Cuenta OCI | Pay As You Go (desde 2026-11-29). Nada fuera de Always Free: las quotas del compartment lo bloquean y el budget avisa |

### Credenciales

`~/.oci/config`, perfil `DEFAULT` (API key).

### Deploy

Automatico: push a `main` -> `cd.yml` construye las imagenes -> `deploy.yml` crea un Run Command `sudo alter-deploy <sha>` -> el server baja el repo en ese commit y corre su `scripts/deploy.sh`. Nunca editar archivos a mano en el server: se pisan en el proximo deploy.

```bash
gh run list --workflow cd.yml --limit 3              # estado del deploy automatico (deploy.yml corre como job de cd.yml)
gh run list --workflow deploy.yml --limit 3          # solo los deploys manuales (workflow_dispatch)
gh workflow run deploy.yml -f sha=<sha completo>     # redeploy o rollback
```

Los cambios a `docker-compose.yml`, `scripts/deploy.sh` y `deploy/host/` llegan solos con el deploy. `deploy/host/alter-deploy` y `infra/oci/cloud-init.sh` no: solo corren al crear la instancia.

### Shell en el servidor (no interactivo)

Run Command no sirve para operar: su usuario solo puede correr `alter-deploy`. Usar Bastion, que entra como `opc` (sudo sin password):

```bash
infra/oci/scripts/admin-ssh.sh 'sudo docker ps --format "{{.Names}} {{.Status}}"'
```

Cada llamada crea una sesion de Bastion (unos 30 segundos). Necesita `~/.ssh/id_ed25519` (o `SSH_KEY`).

### Consultas a la base (solo lectura)

```bash
infra/oci/scripts/admin-ssh.sh "sudo docker exec alter-tracker-db-1 sh -c 'psql -U \"\$POSTGRES_USER\" -d alter_event_tracker -At -c \"select name, slug from organizations\"'"
```

Nunca correr `UPDATE`, `DELETE` ni DDL a mano: los cambios de datos van por migrations o scripts de `scripts/` con tests.

### Correr un script de `scripts/` en produccion

```bash
infra/oci/scripts/admin-ssh.sh 'sudo docker exec -e PYTHONPATH=/app alter-tracker-app-1 python scripts/<script>.py'
```

### Cambios de infra

`tofu -chdir=infra/oci plan` y mostrar el plan antes de cualquier `apply`. Todo recurso nuevo tiene que ser Always Free. La instancia ignora cambios de imagen y de `cloud-init.sh` a proposito: reemplazarla es `tofu apply -replace=oci_core_instance.app` (los datos viven en el block volume, con `prevent_destroy`).

---

## Reglas importantes

1. **Soft delete siempre**: nunca `DELETE` de `users`, usar `is_disabled`.
2. **Sync idempotente**: el upsert NUNCA sobrescribe `has_arrived`, `arrival_time`, `arrival_order`, `checked_in_by_id`, `checked_in_by_token_id`, `has_paid`, `paid_at`, `paid_by_id`, `paid_by_token_id`, ni `guest_type`. Solo cancela RSVPs con `source = MAZMO`; un RSVP `WEB` que mazmo lista pasa a `MAZMO`, y un `WALKIN` nunca cambia.
3. **Audit trail atómico**: EventLog en el mismo commit que el cambio de estado.
4. **Row locking en check-in**: `.with_for_update()` para prevenir check-ins duplicados concurrentes.
5. **Domain types**: `MazmoUserId` para IDs de Mazmo, `int` para IDs internos.
6. **Services sin FastAPI**: los servicios no deben importar nada de `fastapi`.
7. **Tests con real DB**: nunca mockear la sesión/DB en tests.
8. **Error messages accionables**: siempre decir qué falló, por qué, y qué hacer.
9. **Solo ASCII en strings, comentarios y documentacion**: usar solo caracteres ASCII basicos. No usar em-dashes, flechas Unicode, ni otros caracteres especiales no-ASCII. Usar `-` en lugar de em-dash, `->` en lugar de flecha Unicode, etc.
10. **Calidad de PR senior**: todo cambio tiene que estar bien configurado, ser eficiente y modular, y aprobar el review de un senior. "Funciona" no alcanza:
    - Seguir las capas y los patrones de este documento. Sin codigo duplicado, codigo muerto ni logs de debug.
    - Logica nueva con tests, y bug fixes con un test que falle sin el fix.
    - Antes de dar algo por terminado tienen que pasar `basedpyright`, `lint` y `run-tests`.
    - En cambios no triviales, correr un agente de review (por ejemplo `/code-review`) sobre el diff antes de abrir el PR. Revisa correctitud, calidad del codigo y arquitectura. Corregir los hallazgos reales, rebatir los incorrectos con una razon, y recien ahi abrir el PR.

---

## Lecciones de reviews anteriores

Cada punto fue un hallazgo real en un PR anterior. Revisarlos antes de pedir review.

- **Reglas de negocio en services, no en routers.** Conteos y clasificaciones van en el service (ejemplo: `summarize_attendance` en `app/services/attendance.py`). El router solo mapea el resultado al schema de respuesta. Si la regla esta en el router, la proxima feature la copia.
- **Response schemas sin defaults en campos que siempre se completan.** Un default (`= None`, `= "NORMAL"`) hace que OpenAPI marque el campo como opcional y el frontend recibe tipos opcionales. Usar el enum del dominio (`GuestType`), no `str`.
- **Combinar respuestas OpenAPI con `merge_error_responses`**, nunca con `**`. Dos errores con el mismo status (dos 404) se pisan y uno desaparece del `openapi.json`.
- **Indices para patrones de query nuevos.** Si una query filtra por una columna que no es la primera de la PK o de un indice (ejemplo: `meetup_rsvps.guest_id`), agregar `index=True` y la migration.
- **Cada fila de la tabla de reglas del spec tiene su test.** El caso walk-in sin check-in quedo sin test y aparecio como NO_SHOW incorrecto en el review.
- **Tests de cada ruta nueva**: incluir `test_..._returns_401_without_auth`, y verificar valores concretos (timestamps, conteos), no solo `is not None`.
- **Separadores de seccion en ASCII**: `# -- Seccion --`, no caracteres de dibujo de cajas.
- **Path params UUID con converter (`{guest_id:uuid}`) cuando dos routers comparten prefijo.** Starlette prueba las rutas en orden de `include_router`: `organizations` va antes que `guests`, y `.../guests/{guest_id}/meetups` se comia `.../guests/by-mazmo-handle/meetups` (422).
- **Regenerar `openapi.json` cuando cambia un schema o una ruta**: `PYTHONPATH=. uv run python scripts/generate_openapi.py`. Velvet genera sus tipos de ese archivo (`npm run generate:api`), asi que un `openapi.json` viejo rompe el PR del frontend.
- **Estadisticas: reusar las reglas que ya existen en `app/services/stats/`** (`attendance_status_expr`, `age_bucket`, `frequency_bucket`, `lead_time_bucket`, `arrival_band`, `attendances_cte`) en vez de reescribirlas. Una pestania nueva o un segmento (`segments.py`) tiene que contar igual que las demas. Un RSVP hecho despues del inicio del meetup cuenta como 0 dias de anticipacion, tambien en medianas.

---

## Traps and practices

Cada bullet costo tiempo una vez. Cada sesion suma aca lo que el codigo no explica.

**Tests**

- `staff_user` como STAFF (`org_staff_headers`) ve `phone` e `instagram_username` en `null` y no puede cargarlos: un test que afirma sobre esos campos usa `org_admin_headers`.
- La base de tests se arma con `SQLModel.metadata.create_all`, no con las migraciones: lo que solo esta en una migracion (`ondelete`, `server_default`, triggers) no existe en los tests. Declararlo tambien en el modelo, o hacerlo explicito en el SQL (un `DELETE` en vez de confiar en `CASCADE`, un `now()` en vez del default).
- Un test que espera `IntegrityError` en un `flush()` deja rota la transaccion del fixture `session` (warning "transaction already deassociated" al final). Hacer el flush dentro de `with pytest.raises(IntegrityError), session.begin_nested():`, que solo deshace el savepoint. El nombre de la constraint esta en `exc.orig.diag.constraint_name`. Que la fila sea nueva (`_violated_constraint` de `tests/test_guest_org_integrity.py`): modificar dentro del savepoint un objeto ya flusheado lo deja sucio y vuelve el warning.
- Los mappers ya estan configurados (y sus warnings ya salieron) cuando corre un test: un test de `configure_mappers()` sin warnings tiene que correr en un subprocess (ver `tests/test_guest_org_integrity.py`).
- Un guest es de una sola org. Un RSVP o EventLog de otra org necesita un guest de esa org: `make_guest(session, org=...)`. Sin `org=`, `make_guest` usa "test-org" y el FK compuesto `fk_meetup_rsvps_guest_org` falla con `ForeignKeyViolation`.
- El fixture `staff_user` no es miembro de ninguna org: contra una ruta con `get_org_member` da 403. Usar el fixture `org_staff_headers` (lo suma como STAFF a `org`), o sumarlo con `make_org_member` antes de usar sus headers.
- Para probar una rama `except IntegrityError` que llama `session.rollback()`, hacer `monkeypatch` de `session.commit` (que lance el error) y de `session.rollback` (no-op): el rollback real cierra la transaccion del test y deja el SAWarning "transaction already deassociated". El `orig` puede ser un `SimpleNamespace(diag=SimpleNamespace(constraint_name=...))`. Con el rollback no-op el cambio pendiente sigue en la sesion: si la rama `except` hace una consulta, el autoflush lo vuelve a escribir y falla otra vez. Esa consulta va dentro de `with session.no_autoflush:` (ver `_phone_owner_id` en `app/routers/guests.py`).
- Un advisory lock de transaccion en tests queda tomado hasta el final del test (el `commit` de la app no cierra la transaccion del fixture). Para probar que una operacion lo respeta, tomarlo desde una segunda conexion de `test_engine` y usar `SET LOCAL lock_timeout` con `session.begin_nested()` (ver `test_merge_waits_for_org_lock`); las filas del test no son visibles desde esa conexion, asi que los locks de fila se prueban mirando el SQL (`FOR SHARE`, `FOR UPDATE`) con un listener `before_cursor_execute`. El listener va sobre `session.connection()`, no sobre `test_engine`: la conexion del fixture ya existe y un listener nuevo del engine no la ve (cuenta 0 consultas y el test pasa sin probar nada).
- Algunos tests comparan el body exacto de una respuesta (por ejemplo `test_set_location_returns_200_with_the_saved_body_when_the_inline_fetch_hits_a_database_error` en `tests/test_meetup_weather.py`): un campo nuevo en `MeetupPublic` u otro schema los rompe. Correr la suite completa, no solo los tests de la tarea, antes de commitear.
- Un test de "no toca la otra org" puede pasar sin el filtro por `org_id`: un dict por `mazmo_user_id` se queda con la ultima fila, que suele ser la de la org correcta. Crear el guest de la otra org despues del propio, o darle a la otra org una cuenta que la propia no tiene, y comprobar que el test falla al sacar el filtro.
- `tests/snapshots/route_walk.json` se graba solo sobre el codigo de `main` (`UPDATE_ROUTE_WALK_SNAPSHOT=1`, en un worktree de `main`), nunca sobre la rama que cambia las rutas. Un dato del mundo que varia entre corridas (ids, fechas, filas con el mismo `timestamp`, que Postgres devuelve en cualquier orden) se normaliza en `_normalize` o `_events_in_canonical_order`: si no, el recorrido falla de a ratos en CI.
- Los fakes de `MazmoClient.fetch_user_by_username` tienen que ser `MazmoUserWithId` reales (con `MazmoAvatarEntry`), no `SimpleNamespace`: el router llama `as_entry()` para escribir el perfil con `write_mazmo_profiles`.
- `pytest.ini` ya pone `-q`: un `pytest -q` mas da `-qq`, que no imprime la linea "N passed", y un `grep passed` no encuentra nada aunque todo pase. Mirar el exit code (`echo $?`) o no sumar `-q`.
- Un test de "token sin contacto" no puede llevar `registrations:edit` ni `contact:edit`: un `:edit` incluye el `:read` de su recurso (`implied_read`, `app/core/token_permissions.py`), asi que `contact:edit` ve contacto, y `registrations:edit` lo requiere.

**Push**

- Algo que arranca en el `lifespan` corre con cada `TestClient` que se usa como context manager y toca la base de DEV: tiene que estar apagado sin configuracion. `tests/conftest.py` vacia `VAPID_PUBLIC_KEY` y `VAPID_PRIVATE_KEY` antes de importar la app porque los tests leen el mismo `.env` que el dev, y las variables de entorno le ganan a `.env`.
- Para correr la suite en un checkout aparte sin pisar la base de otro, levantar otro Postgres en otro puerto (`docker run -e POSTGRES_DB=alter_event_tracker -p 5433:5432 postgres:18`) y pasar `DATABASE_URL`: `conftest.py` deriva los nombres de la base de test con un `replace` sobre la URL y fija `alter_event_tracker_test` en el chequeo de existencia, asi que un nombre de base distinto rompe.
- `merge_error_responses` falla con `KeyError: 'content'` si se le pasa una respuesta de exito sin `content` (204): combinar solo errores y sumar el 200 o 204 aparte con `{200: ..., **merge_error_responses(...)}`.

**CI**

- `direnv exec .` pisa `PYTHONPATH`: para el script de OpenAPI, `direnv exec . env PYTHONPATH=. uv run python scripts/generate_openapi.py`.
- `codecov/patch` no es obligatorio pero los PRs lo pasan: antes de pushear, correr `pytest --cov=app --cov-report=json:<archivo>` y cruzar `missing_lines` con `git diff --unified=0 main -- app`. Su resultado es un check run (`gh api .../commits/<sha>/check-runs`), no un commit status: buscarlo en `/statuses` no lo encuentra nunca.
- El reporte de coverage lee el codigo fuente al escribirse, no al empezar: editar un archivo de `app/` mientras corre `pytest --cov` deja `missing_lines` corridas (lineas vacias como no cubiertas). No tocar `app/` hasta que termine, o volver a correrlo.

**Schemas**

- Un `BeforeValidator` que vuelve `None` un texto vacio no va al lado de `StringConstraints` en el mismo `Annotated`: las constraints se aplican igual al `None` y da un `TypeError` (500). Poner las constraints en el `str` interno: `Annotated[Annotated[str, StringConstraints(...)] | None, BeforeValidator(...)]` (ver `referred_by` en `app/schemas/registrations.py`).
- Un `field_serializer` generico (`TypeVar`) que cubre varios campos de tipos distintos deja esos campos como `unknown` en `openapi.json` (Velvet los genera como `unknown`). Un serializer concreto por tipo (ver `RegistrationSignalsPublic`), y mirar el schema regenerado.

**Concurrencia**

- `session.refresh()` hace autoflush antes de recargar, aunque sea con `attribute_names`: los cambios pendientes se escriben ahi, fuera del `try` que espera el `IntegrityError` del `commit`, y un 409 sale como 500. Recargar despues de `lock_org` y antes de modificar nada (ver el Telegram en `update_guest`), o dentro de `with session.no_autoflush:`.

**Infra**

- Un plan de tofu (`tofu plan -out=...`) lleva adentro el state completo, con el token del Cloudflare Tunnel en texto plano. Nunca commitearlo (el repo es publico): `.gitignore` ignora `*.tfplan`, y el plan se borra despues del `apply`. En 2026-11 se commiteo uno y el token quedo expuesto hasta rotarlo.
- `tofu -chdir=infra/oci` lee el token y el account ID de Cloudflare de `infra/oci/terraform.tfvars` (ignorado por git; son los mismos de `../club-vanta-com/.envrc.local`). Sin esas lineas pide las variables a mano.
- Rotar el token del tunel (en el dashboard, con "disconnect replicas") deja la API en 530 hasta el proximo deploy: `cloudflared` toma el token del Vault solo al desplegar. Orden: rotar, `tofu apply` (actualiza el secret `tunnel_token`), `gh workflow run deploy.yml -f sha=<main>`.

**Migraciones**

- Una base armada con las migraciones no es igual a los modelos: `compare_metadata` sobre `alembic upgrade head` muestra drift viejo (`ondelete` de las FKs a `users`, las FKs con `CASCADE` a `organizations` en `user_organizations` y `organization_bans`, `ix_event_log_guest_meetup`, `ix_guest_displayname_history_guest_recorded`, `ix_user_organizations_org_id`). Por eso `alembic check` sale con error aunque el cambio no tenga drift: para ver lo propio, imprimir las ops de `compare_metadata` contra la base migrada y descartar esa lista. Revisar cada op de un `--autogenerate` y borrar las que no son del cambio. Para probar una migracion contra el esquema de produccion, correr la cadena real en una base descartable (`alembic upgrade <rev anterior>`, sembrar, `alembic upgrade head`), no solo el test con `create_all`.
- Los tests de una migracion vieja (`test_migration_0027.py`) bajan primero las posteriores con `run_downgrades_after` (`tests/migration_helpers.py`): si no, su `downgrade()` corre sobre un esquema mas nuevo (columnas que ya no existen, FKs que dependen de `uq_guests_id_org_id`). Cada migracion nueva solo tiene que tener un `downgrade()` que funcione.
- `alembic` no esta en el `PATH` de `devenv shell` (y `devenv shell -- alembic` intenta ejecutar el directorio `alembic/`). Contra otra base: `env DATABASE_URL=... uv run alembic upgrade head`, como hace `db-migrate`.
- Las migraciones crean la org `club-vanta` (slug unico): un seed de una base descartable armada con `alembic upgrade` la busca por slug en vez de insertarla, o choca con `organizations_slug_key`.
- En un bloque `DO $$ ... $$`, una variable con el mismo nombre que una columna de una tabla consultada (por ejemplo `n`) da `column reference is ambiguous`. Usar nombres que no choquen.
