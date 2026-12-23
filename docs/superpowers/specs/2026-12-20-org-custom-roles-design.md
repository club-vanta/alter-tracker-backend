# Roles y permisos configurables por organizacion

Fecha: 2026-12-20. Estado: diseno, sin implementar.
Repos: `alter-tracker-backend` (este) y `velvet`.

## 1. Objetivo

Hoy cada miembro de una org es ADMIN o STAFF, y lo que puede hacer cada uno esta fijo en el codigo.
La idea: cada org define sus roles.
ADMIN y STAFF siguen existiendo como roles de sistema.
Un ADMIN puede cambiar lo que puede hacer STAFF y crear roles nuevos (por ejemplo "Puerta" o "Caja").
La UI es una seccion de ajustes de la org con un interruptor por permiso y por rol, al estilo Discord.

Condicion dura: el dia del deploy nadie gana ni pierde ningun acceso.

## 2. Inventario de los chequeos de hoy

Todo lo que sigue sale del codigo en `0b5fd9e` (main, PR #46, que solo toco tests; las lineas de `app/` son las mismas que en `dfd4953`). Es la base del catalogo de la seccion 3.

### 2.1 Dependencias y helpers (`app/core/deps.py`)

| Que | Donde | Que decide |
|-----|-------|------------|
| `get_current_user` | `app/core/deps.py:46` | JWT valido. 401 si no |
| `get_approved_user` | `app/core/deps.py:68` | aprobado y no deshabilitado. 403 si no |
| `get_site_admin` | `app/core/deps.py:85` | rol global `SITE_ADMIN` |
| `get_org_member` | `app/core/deps.py:97` | fila en `user_organizations` con cualquier rol, o SITE_ADMIN |
| `get_org_admin` | `app/core/deps.py:126` | fila con `role == OrgRole.ADMIN` (linea 152), o SITE_ADMIN |
| `is_org_admin` | `app/core/deps.py:161` | lo mismo, como booleano para usar dentro de una ruta |
| `can_see_contact` | `app/core/deps.py:171` | hoy es `is_org_admin`. "The one place that decides it" |
| `get_token_principal` | `app/core/deps.py:179` | API token valido (no es un usuario) |
| `require_token_permission` | `app/core/deps.py:205` | el token tiene un `ApiTokenPermission` |
| `contact_scope` | `app/core/contact.py:31` | pone `CONTACT_VISIBLE` con `can_see_contact` para la serializacion |
| `_require_contact_access` | `app/routers/guests.py:151` | 403 `contact_admin_only` si escribe phone, Instagram o Telegram sin `can_see_contact` |

Cada llamada a `get_org_member` o `get_org_admin` hace una consulta a `user_organizations`, y `contact_scope` hace otra (`is_org_admin`).
Una ruta con `contact_scope` y `get_org_admin` hace dos consultas iguales por request.

Roles como datos:

- `PossibleRoles` (`app/models/models.py:29`): rol global `USER` o `SITE_ADMIN`, en `user_roles` (`app/models/models.py:316`) y `users.role_id`.
- `OrgRole` (`app/models/models.py:43`): `STAFF` o `ADMIN`, guardado como `VARCHAR(32)` en `user_organizations.role` (`app/models/models.py:421`).
- `AddOrgMemberRequest.role` valida `^(STAFF|ADMIN)$` (`app/schemas/organizations.py:53`).
- `OrgMembershipPublic.role` sale en `GET /auth/userinfo` (`app/schemas/auth.py:16-29`). Para un SITE_ADMIN la lista va vacia (`app/routers/auth.py:155`).
- `ApiTokenPermission` (`app/models/models.py:114`): un solo valor, `registrations:create`, en `api_tokens.permissions` como `ARRAY(String(64))` (`app/models/models.py:827`).
- Ningun service compara roles: `grep` de `ADMIN|STAFF` en `app/services` solo encuentra `GuestType`.
- `scripts/seed_e2e.py:57` y `:147` crean miembros con `OrgRole`. `tests/conftest.py:280` (`make_org_member`) y `:553` (`org_admin_headers`) tambien.

### 2.2 Rutas por org y su chequeo

Se omiten las rutas sin auth (`/auth/register`, `/auth/token`, recovery, `/public/alters`, `meta`).

Miembro (`get_org_member`), lecturas:

| Ruta | Donde |
|------|-------|
| `GET /organizations/{org_id}` | `app/routers/organizations.py:157` |
| `GET .../guests/banned` | `app/routers/organizations.py:394` |
| `GET .../guests/{guest_id}/meetups` | `app/routers/organizations.py:426` |
| `GET .../guests/` | `app/routers/guests.py:329` |
| `GET .../guests/{guest_id}` | `app/routers/guests.py:416` |
| `GET .../guests/by-mazmo-handle/{h}` | `app/routers/guests.py:435` |
| `GET .../guests/{guest_id}/displayname-history` | `app/routers/guests.py:991` |
| `GET .../meetups/` | `app/routers/meetups.py:324` |
| `GET .../meetups/{meetup_id}` | `app/routers/meetups.py:349` |
| `GET .../meetups/{meetup_id}/guests` | `app/routers/meetups.py:439` |
| `GET .../meetups/{meetup_id}/stats` | `app/routers/meetups.py:490` |
| `GET .../meetups/{meetup_id}/weather` | `app/routers/meetups.py:1510` |
| `GET .../meetups/{meetup_id}/registration-requests` | `app/routers/registration_requests.py:104` |
| `GET .../events/meetups/{meetup_id}` | `app/routers/events.py:247` |
| `GET .../events/guests/{guest_id}` | `app/routers/events.py:297`. Sin `is_org_admin` (linea 327) solo ve BAN y UNBAN |
| `GET .../events/staff/{staff_id}` | `app/routers/events.py:353`. Sin `is_org_admin` (linea 393) solo los propios |

Miembro (`get_org_member`), escrituras:

| Ruta | Donde |
|------|-------|
| `POST .../guests/mazmo` | `app/routers/guests.py:157` (con Instagram pide contacto, linea 192) |
| `POST .../guests/manual` | `app/routers/guests.py:260` (con Instagram pide contacto, linea 285) |
| `POST .../guests/refresh-mazmo` | `app/routers/guests.py:362` |
| `PATCH .../guests/{guest_id}/link-mazmo` | `app/routers/guests.py:469` |
| `PATCH .../guests/{guest_id}/unlink-mazmo` | `app/routers/guests.py:594` |
| `PATCH .../guests/{guest_id}` | `app/routers/guests.py:732` (phone, Instagram o Telegram piden contacto, linea 785) |
| `POST .../meetups/` | `app/routers/meetups.py:237` |
| `POST .../meetups/{meetup_id}/sync` | `app/routers/meetups.py:368` |
| `POST .../meetups/{m}/guests/{g}/add-walkin` | `app/routers/meetups.py:580` |
| `POST .../meetups/{m}/guests/{g}/checkin` | `app/routers/meetups.py:684` |
| `PATCH .../meetups/{m}/guests/{g}/undo-checkin` | `app/routers/meetups.py:800` |

Admin de la org (`get_org_admin`):

| Ruta | Donde |
|------|-------|
| `GET .../members`, `POST/PATCH/DELETE .../members/{user_id}` | `app/routers/organizations.py:227`, `:256`, `:313`, `:361` |
| `PATCH .../guests/{guest_id}/ban`, `.../unban` | `app/routers/organizations.py:478`, `:552` |
| `GET .../geocode` | `app/routers/organizations.py:614` |
| `POST .../guests/{keep_id}/merge` | `app/routers/guests.py:908` |
| `PATCH .../meetups/{m}/guests/{g}/type` | `app/routers/meetups.py:888` |
| `PATCH .../payment`, `.../payment/undo` | `app/routers/meetups.py:978`, `:1091` |
| `PATCH .../enable-payment`, `.../disable-payment` | `app/routers/meetups.py:1179`, `:1332` |
| `PATCH .../location` | `app/routers/meetups.py:1268` |
| `PATCH .../finalize`, `.../unfinalize` | `app/routers/meetups.py:1392`, `:1454` |
| `POST .../weather/refresh` | `app/routers/meetups.py:1563` |
| `POST .../registration-requests/{id}/approve`, `reject`, `contacted` | `app/routers/registration_requests.py:132`, `:178`, `:210` |
| `GET .../events/` | `app/routers/events.py:201` |
| `GET .../stats/*` (8 rutas y la dependencia `stats_scope`) | `app/routers/stats.py:66`, `:103` a `:208` |
| `POST/GET/PATCH/DELETE .../api-tokens...`, `POST .../roll` | `app/routers/api_tokens.py:85`, `:124`, `:146`, `:192`, `:229` |

SITE_ADMIN (`get_site_admin`): `POST/GET /organizations/` y `PATCH /organizations/{org_id}` (`app/routers/organizations.py:100`, `:139`, `:182`), y todo `/staff/*` (`app/routers/staff.py:62` a `:248`).

Usuario aprobado (`get_approved_user`): `GET /auth/userinfo` (`app/routers/auth.py:139`) y `GET /users/` (`app/routers/users.py:20`).

API token: `POST /integrations/registrations` con `registrations:create` (`app/routers/integrations.py:41`) y `GET /api-tokens/verify` (`app/routers/api_tokens.py:258`).

### 2.3 Huecos de hoy que este diseno cierra

- Nada impide sacar o bajar al ultimo ADMIN de una org (`app/routers/organizations.py:338` y `:385`): una org puede quedar sin nadie que la administre.
- Los cambios de miembros no dejan `EventLog`, solo un log (`app/routers/organizations.py:298`, `:346`, `:388`). La regla 3 del `CLAUDE.md` pide audit trail.
- El docstring de `app/routers/organizations.py:11` y `app/openapi_examples/organizations_examples.py:9-12` dicen SITE_ADMIN para los miembros, pero el codigo pide `get_org_admin` (las lineas 8 a 10 ya estan bien). Se corrigen en el PR 2, junto con el docstring de `app/routers/api_tokens.py:4`, que nombra `get_org_admin`.

### 2.4 Velvet

Un solo hook decide: `useIsOrgAdmin` (`src/domain/session/OrgContext.tsx:104`), `SITE_ADMIN` o `activeOrg.role === "ADMIN"`.
`useViewer` y `canAccess` (`src/app/access.ts:7-31`) lo usan para rutas y menu, con niveles `everyone`, `orgAdmin`, `siteAdmin`.
`userinfo` se pide una sola vez, al montar y al hacer login (`src/domain/session/AuthContext.tsx:25-26` y `:56`).

| Pantalla o componente | Donde | Que oculta sin admin | Permiso nuevo |
|-----------------------|-------|----------------------|---------------|
| Rutas protegidas | `src/app/App.tsx:59`, `:70`, `:71`, `:74` | `/stats`, `/events`, `/organizations` y `/organizations/:orgId` con `can("orgAdmin")` | `stats:view`, `events:view_all`, `members:manage` |
| Menu: Estadisticas | `src/app/layout/navItems.ts:65` | la seccion | `stats:view` |
| Menu: Auditoria | `src/app/layout/navItems.ts:80` | la seccion | `events:view_all` |
| Menu: Organizaciones | `src/app/layout/navItems.ts:88` | la seccion | `members:manage` (ver 7.1 y 9.1) |
| Barra de un meetup | `src/features/meetups/components/MeetupToolbar.tsx:65` | cobro, finalizar | `meetups:manage` |
| Resumen del meetup (clima) | `src/features/meetups/components/MeetupSummary.tsx:31` | refrescar clima | `meetups:manage` |
| Ubicacion del meetup | `src/features/meetups/MeetupDetailPage.tsx:121`, `src/features/stats/tabs/weather/WeatherEventView.tsx:44` | editar ubicacion | `meetups:manage` |
| Aviso de solicitudes del meetup | `src/features/meetups/MeetupDetailPage.tsx:124` | el aviso | `registrations:review` |
| Pasan el flag hacia abajo | `src/features/meetups/components/GuestTableRow.tsx:65`, `src/features/guests/GuestDetailPage.tsx:27`, `src/features/meetups/MeetupDetailPage.tsx:91` | segun el hijo | pasan el permiso concreto |
| Acciones de una fila | `src/features/meetups/components/GuestRowActions.tsx:67` | tipo de invitado | `door:guest_type` |
| Boton de pago | `src/features/meetups/lib/guestRow.ts:88`, `src/features/meetups/components/PaymentStatus.tsx:26` | marcar y deshacer pago | `payments:manage` |
| Estados de la tarjeta | `src/features/meetups/components/GuestCardStatuses.tsx:45` | acciones de admin | segun la accion |
| Solicitudes | `src/features/meetups/components/RegistrationRequestsTab.tsx:41`, `RegistrationRequestCard.tsx:50`, `:84`, `:90`, `:133` | aprobar, rechazar, contactado; telefono y Telegram | `registrations:review` y `guests:contact` |
| Badge de solicitudes | `src/features/meetups/components/MeetupRow.tsx:45`, `src/features/dashboard/components/FeaturedMeetup.tsx:103`, `DashboardPage.tsx:27` | contador y su refresco | `registrations:review` |
| Perfil de invitado | `src/features/guests/components/GuestProfileActions.tsx:64`, `:74` | fusionar; vetar y desvetar | `guests:merge`, `guests:ban` |
| Directorio: vetar | `src/features/guests/components/DirectoryRowActions.tsx:100` (le llega por `AllGuestsTab.tsx:95` y `DirectoryRow.tsx:66`), `VantedGuestsTab.tsx:73` | vetar y desvetar | `guests:ban` |
| Directorio: Instagram | `src/features/guests/components/DirectoryRow.tsx:45`, `AllGuestsTab.tsx:38` (`useDirectoryView`) y `:75` | el valor redactado | `guests:contact` |
| Fusionar invitados | `src/features/guests/MergeGuestsPage.tsx:53`, `GuestDialog.tsx:37` | la pantalla | `guests:merge` |
| Contacto | `src/features/guests/components/ProfileIds.tsx:18`, `GuestsPage.tsx:50`, `GuestDialog.tsx:29` | ver y editar contacto | `guests:contact` |
| Un flag para dos cosas | `src/features/guests/GuestsPage.tsx:42`, `:45` pasan un solo `isOrgAdmin` a `AllGuestsTab` y `VantedGuestsTab`, que lo usan para contacto y para vetar | | se parte en `canSeeContact` y `canBan` |
| Check-in y deshacer | `src/features/meetups/components/CheckInButton.tsx:36`, `:59` (montado en `GuestTableRow.tsx:84` y `MeetupGuestCard.tsx:57`), deshacer en `GuestTableRow.tsx:79` | hoy sin gate | `door:checkin` |
| Walk-in | `src/features/meetups/components/MeetupToolbar.tsx:58` | hoy sin gate | `door:checkin` |
| Sincronizar meetup | `src/features/meetups/components/SyncButton.tsx:35` (montado en `MeetupToolbar.tsx:53`) | hoy sin gate | `meetups:import` |
| Nuevo meetup | `src/features/meetups/MeetupsPage.tsx:101` (`NewMeetupDialog`), `src/features/dashboard/DashboardPage.tsx:50` | hoy sin gate | `meetups:import` |
| Agregar invitado | `src/features/guests/GuestsPage.tsx:49` (`AddGuestDialog`) | hoy sin gate | `guests:edit` |
| Editar, vincular y desvincular Mazmo | `src/features/guests/components/GuestDialog.tsx:27`, `:35` (`EditGuestDialog`, `LinkMazmoDialog`), `GuestProfileActions.tsx:47`, `DirectoryRowActions.tsx:67` | hoy sin gate | `guests:edit` |
| Refrescar desde Mazmo | `src/features/guests/components/RefreshFromMazmoButton.tsx:15` (montado en `GuestsPage.tsx:26`) | hoy sin gate | `guests:edit` |
| "Solo visible para admins" | `src/components/AdminOnlyValue.tsx`, texto en `src/lib/i18n/messages/common.ts:34` | el valor redactado | ver 9.4 |
| Org: crear y editar | `src/features/organizations/OrganizationsPage.tsx:15`, `OrganizationDetailPage.tsx:24` | sigue siendo SITE_ADMIN | sin cambio |
| Staff global | `src/features/staff/components/StaffRow.tsx:20`, `src/app/layout/api/usePendingStaffCount.ts:8` | sigue siendo SITE_ADMIN | sin cambio |
| Miembros y Roles | `src/features/organizations/OrganizationDetailPage.tsx:37` monta `MembersSection` siempre, y `useOrganizations.ts:17-44` lista tambien las orgs donde el usuario es STAFF | hoy la seccion pide la lista y falla con 403 | `MembersSection` con `useCan("members:manage", orgId)` y la seccion Roles con `useCan("roles:manage", orgId)`: sin el permiso no se montan ni piden nada |
| Tokens de API | `src/features/organizations/components/ApiTokensSection.tsx:53`, `src/features/organizations/api/useApiTokens.ts:31` | hoy pide la lista y se oculta si recibe 403 | `useCan("api_tokens:manage", orgId)`: sin el permiso no pide nada (si no, el refresco por 403 de 9.1 se dispararia en cada visita a una org donde el usuario es STAFF) |
| Selector de rol | `src/features/organizations/components/OrgRoleSelect.tsx:44`, `AddMemberDialog.tsx:36` | STAFF y ADMIN fijos | roles de la org |

Las filas "hoy sin gate" son de permisos que hoy tiene todo miembro (3.2) y pasan a poder apagarse: hoy Velvet no las oculta porque no hace falta.
Las trampas de `velvet/CLAUDE.md:125` y `:128` nombran `useIsOrgAdmin` y "admin-only": el PR 4 las actualiza.

## 3. Catalogo de permisos

### 3.1 Base de miembro (no se puede apagar)

Ser miembro de la org da, siempre, todas las lecturas de la primera tabla de 2.2: ver la org, meetups, listas, invitados (con contacto redactado), clima, historial de nombres, vetados, solicitudes (redactadas), eventos del meetup, eventos BAN y UNBAN de un invitado, y los eventos propios.
Ningun rol puede sacarlas.
La puerta de una fiesta necesita al menos eso para trabajar, y un rol sin lecturas no tiene uso.

### 3.2 Permisos

Las claves siguen el formato de `ApiTokenPermission` (`recurso:accion`).
Viven en codigo, en un `StrEnum` nuevo `OrgPermission` (`app/core/permissions.py`), con su metadata en un dict `PERMISSIONS: dict[OrgPermission, PermissionSpec]`.

| Clave | Grupo | Rutas (de 2.2) | STAFF por defecto | Notas |
|-------|-------|----------------|-------------------|-------|
| `door:checkin` | Puerta | checkin, undo-checkin, add-walkin | si | |
| `guests:edit` | Invitados | `guests/mazmo`, `guests/manual`, link y unlink de Mazmo, `PATCH guests/{id}`, `refresh-mazmo` | si | con campos de contacto en el cuerpo, ademas `guests:contact` |
| `meetups:import` | Meetups | `POST meetups/`, `POST meetups/{id}/sync` | si | ambos traen datos de Mazmo |
| `door:guest_type` | Puerta | `PATCH .../type` | no | requiere `payments:manage` |
| `payments:manage` | Puerta | `PATCH .../payment`, `.../payment/undo` | no | |
| `meetups:manage` | Meetups | enable y disable payment, location, `geocode`, finalize, unfinalize, `weather/refresh` | no | |
| `guests:ban` | Invitados | ban, unban | no | |
| `guests:merge` | Invitados | merge | no | requiere `guests:contact` |
| `guests:contact` | Invitados | ver phone, Instagram y Telegram (`contact_scope`) y escribirlos (`_require_contact_access`) | no | es lo que chequea `can_see_contact` |
| `registrations:review` | Solicitudes | approve, reject, contacted | no | requiere `guests:contact` |
| `events:view_all` | Auditoria | `GET events/`, todos los eventos de un invitado, eventos de otro miembro | no | |
| `stats:view` | Estadisticas | `GET stats/*` | no | |
| `api_tokens:manage` | Administracion | todo `api-tokens` | no | reservado a ADMIN |
| `members:manage` | Administracion | `GET/POST/PATCH/DELETE members` | no | reservado a ADMIN |
| `roles:manage` | Administracion | todo `roles` (seccion 6) | no | reservado a ADMIN |

`PermissionSpec` tiene: `group: OrgPermissionGroup` (otro `StrEnum`, ver 6.1), `reserved_for_admin: bool`, `requires: frozenset[OrgPermission]`, `staff_default: bool`.
Los textos para humanos (nombre y descripcion en castellano) viven en Velvet, con el resto de los textos de la UI.

Reglas del catalogo:

- **Dos permisos en una ruta**: `POST guests/mazmo` y `POST guests/manual` con `instagram_username`, y `PATCH guests/{id}` con `phone`, `instagram_username` o `telegram_username` en el cuerpo (`app/routers/guests.py:192`, `:285`, `:785`), piden `guests:edit` (dependencia de la ruta) y ademas `guests:contact` (`_require_contact_access`, 403 `contact_admin_only`). Sin esos campos, solo `guests:edit`. La tabla de 5.3 anota ese segundo permiso como condicional.
- **Aprobar una solicitud** crea un invitado y un RSVP WEB (`app/routers/registration_requests.py:132`) sin pedir `guests:edit`: es parte de revisar la solicitud, igual que hoy.

- **Reservados a ADMIN**: `api_tokens:manage`, `members:manage` y `roles:manage` solo los tiene el rol ADMIN. Un rol propio o STAFF no los puede tener (422). Asi nadie fuera de ADMIN puede subir sus propios permisos ni crear tokens.
- **Dependencias**: `registrations:review` o `guests:merge` sin `guests:contact` es 422, y `door:guest_type` sin `payments:manage` tambien. INVITED, VENDOR y STAFF no pagan (`app/services/payment.py:4`), asi que cambiar el tipo es eximir del cobro. Revisar una solicitud es contactar a la persona, y el telefono y el Telegram son lo que se usa para eso. Una fusion copia el telefono, el Instagram y el Telegram del invitado absorbido al que queda (`app/services/guest_merge.py:111-115`): es escribir contacto, que hoy pide `guests:contact`.
- **Permisos nuevos en el futuro**: ADMIN los tiene solo (sus permisos no se guardan, se calculan: ver 4.1). Para STAFF y los roles propios, una migracion de datos los agrega cuando haga falta conservar un comportamiento. Si no, arrancan apagados.
- **Un test guardian** (`tests/test_permission_catalog.py`): cada `OrgPermission` tiene spec, cada `requires` apunta a un permiso no reservado, y el conjunto STAFF por defecto es exactamente `{door:checkin, guests:edit, meetups:import}`.

## 4. Modelo de datos

### 4.1 Tabla `org_roles`

```python
class OrgRoleRow(SQLModel, table=True):
    __tablename__ = "org_roles"
    __table_args__ = (
        # Target of the composite FK from user_organizations (role_id, org_id).
        UniqueConstraint("id", "org_id", name="uq_org_roles_id_org_id"),
        # One ADMIN and one STAFF per org.
        Index("uq_org_roles_org_system_key", "org_id", "system_key", unique=True,
              postgresql_where=text("system_key IS NOT NULL")),
        # Names are unique per org, case and surrounding spaces ignored.
        Index("uq_org_roles_org_name", "org_id", text("lower(name)"), unique=True),
        CheckConstraint("system_key IS NULL OR system_key IN ('ADMIN', 'STAFF')", name="ck_org_roles_system_key"),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    org_id: uuid.UUID = Field(foreign_key="organizations.id", index=True)
    system_key: str | None = Field(default=None, max_length=16)  # "ADMIN", "STAFF" o None
    name: str = Field(max_length=40)
    permissions: list[str] = Field(sa_column=Column(ARRAY(String(64)), nullable=False, server_default="{}"))
    created_at: datetime = ...
    created_by_id: int | None = Field(default=None, foreign_key="users.id")
```

- Se llama `OrgRoleRow` porque `OrgRole` ya es el `StrEnum` de los dos roles de sistema y lo seguimos usando como `system_key` (`OrgRole.ADMIN`, `OrgRole.STAFF`).
- `permissions` como array sigue el precedente de `api_tokens.permissions` (`app/models/models.py:827`): un rol se escribe entero en una sola fila, y la UI guarda la lista completa (ver 6.3).
- La fila ADMIN guarda `permissions = '{}'`. Sus permisos se calculan: todo el catalogo, hoy y cuando se agregue algo.
- `name` de los roles de sistema es `"Admin"` y `"Staff"` y no se puede cambiar (ver decisiones). Velvet muestra el nombre que viene del backend.
- El `CHECK`, el indice parcial y el indice con `lower(name)` van en el modelo (`Index` con `text`), porque la base de tests sale de `create_all` (trap de `CLAUDE.md`). El trim se hace en el schema de entrada.
- Un indice de expresion y un indice parcial son nuevos en este codigo. El PR 1 verifica que `compare_metadata` (alembic 1.18.4) no muestre diferencias para ellos contra la base migrada. Si las muestra, siguen en el modelo (la base de tests las necesita: sin el indice de `lower(name)`, el test de nombre repetido con otra capitalizacion no fallaria) y se saltean por nombre en `include_object` (`app/core/alembic_filters.py:19-31`).

### 4.2 `user_organizations.role_id`

```python
class UserOrganization(SQLModel, table=True):
    __table_args__ = (
        ForeignKeyConstraint(["role_id", "org_id"], ["org_roles.id", "org_roles.org_id"],
                             name="fk_user_organizations_role_org"),
    )
    user_id: int = Field(foreign_key="users.id", primary_key=True)
    org_id: uuid.UUID = Field(foreign_key="organizations.id", primary_key=True)
    role_id: uuid.UUID = Field(index=True)
    # Both relationships write org_id (it is in both composite FKs).
    org: Organization = Relationship(back_populates="memberships", sa_relationship_kwargs={"overlaps": "role_row"})
    role_row: OrgRoleRow = Relationship(sa_relationship_kwargs={"overlaps": "org,memberships"})
```

- Un miembro tiene un solo rol (ver decisiones).
- El FK compuesto `(role_id, org_id)` impide asignar un rol de otra org, igual que `fk_meetup_rsvps_guest_org`.
- Sin `ON DELETE`: un rol con miembros no se puede borrar (409, ver 6.2), y el FK lo garantiza tambien en la base.
- `index=True` en `role_id`: la consulta "cuantos miembros tiene este rol" y la cuenta de admins filtran por esa columna (leccion de reviews: indices para patrones nuevos).
- La columna `role` queda nullable y sin uso desde el PR 1, y se borra en el PR 6: no hay escritura doble. El campo `role` de las respuestas (legado, ver 6.3 y 6.4) se calcula al serializar: `"ADMIN"` si el rol es el de sistema ADMIN y `"STAFF"` en cualquier otro caso.
- Los `overlaps` evitan el warning de SQLAlchemy por `org_id` escrito desde dos relaciones, como en `MeetupRsvp` (`app/models/models.py:504`). Sin ellos falla `tests/test_guest_org_integrity.py`, que no admite warnings de mappers.
- La migracion: crea `org_roles`, inserta ADMIN y STAFF por org (STAFF con `{door:checkin,guests:edit,meetups:import}`), agrega `role_id` nulo, lo llena desde `role`, falla con un mensaje si queda algun `role_id` nulo (un `role` que no sea ADMIN ni STAFF), lo pone `NOT NULL`, agrega el FK compuesto y pone `role` nullable. No borra `role`: la imagen vieja sigue sirviendo hasta que el compose recrea `app` despues de `migrate` (`docker-compose.yml:78-80`), y lee esa columna en cada request (`app/core/deps.py:109`, `:138`, `:165`, `app/routers/auth.py:150`). Borrarla en el mismo deploy daria 500 durante esos segundos. El codigo nuevo no lee ni escribe `role`: el PR 1 **saca `role` del modelo SQLModel** `UserOrganization`, asi `basedpyright` marca cada lector que quede (el filtro de push `UserOrganization.role == OrgRole.ADMIN`, los helpers de tests, `scripts/seed_e2e.py:147-148`) y nadie puede leer un valor viejo sin error. Si quedara en el modelo, un ADMIN bajado a STAFF seguiria con `role = 'ADMIN'` en la base y, por ejemplo, seguiria recibiendo avisos push. La columna queda en la base, nullable y sin leer, y se borra en el PR 6 (contract). Como el modelo ya no la tiene y la base migrada si, los tests de drift (`compare_metadata == []` en `tests/test_migration_0027.py:578-583`, `test_migration_0028.py:101-110`, `0029`, `0030`, `test_migration_0031.py:71-73`) y `alembic revision --autogenerate` la verian como sobrante: el PR 1 suma a `include_object` (`app/core/alembic_filters.py:19-31`) una excepcion de columna para `("user_organizations", "role")`, con un comentario que nombra el PR 6, y el PR 6 la saca. `downgrade()` hace `ADD COLUMN IF NOT EXISTS role` (la base de tests sale de `create_all`, que ya no la tiene), sobrescribe `role` en **todas** las filas, no solo las nulas (un ADMIN bajado a STAFF tiene un `'ADMIN'` viejo): `UPDATE user_organizations uo SET role = CASE WHEN r.system_key = 'ADMIN' THEN 'ADMIN' ELSE 'STAFF' END FROM org_roles r WHERE r.id = uo.role_id`. Es decir, rellena `role` desde `system_key` donde haga falta (un rol propio pasa a `STAFF`), la vuelve `NOT NULL` como hoy (`VARCHAR(32)`, `app/models/models.py:421`), y despues borra el FK compuesto, el indice de `role_id`, la columna `role_id` y `org_roles`, en ese orden.
- **Sin verificar**: no esta comprobado si durante `migrate` la imagen vieja sigue sirviendo o si `docker compose up` ya la freno. Compose recrea en la fase de creacion los contenedores cuya configuracion cambio, y `depends_on` solo ordena el arranque, asi que lo mas probable es que la API este caida durante `migrate` y no haya ventana con dos versiones. El diseno no depende de cual sea: expand y contract no molesta en ningun caso. El runbook del PR 1 dice "la API esta caida durante `migrate`; una migracion que falla deja la API caida", y antes del PR 1 se verifica cual pasa: leyendo un `/var/log/alter-tracker/deploy.log` de un deploy pasado con migracion (por `admin-ssh.sh`), o con un compose local y una migracion con `sleep`.
- Si hubiera ventana, con la imagen vieja todavia sirviendo: un `POST members` escribe una fila sin `role_id` y falla con 500 (`NOT NULL`); un `PATCH members` cambia solo `role` (`app/routers/organizations.py:338`) y el cambio se pierde; un `POST /organizations/` (`:127`) crea una org sin roles de sistema. Se acepta por durar segundos, con dos defensas: el runbook del PR 1 dice "no editar orgs ni miembros durante el deploy", y los roles de sistema se crean con `ensure_system_roles` (4.3), que los arma si faltan.
- Antes de mergear el PR 1, el runbook corre en produccion, de solo lectura, `select role, count(*) from user_organizations group by role` (patron de psql del `CLAUDE.md`). La migracion falla a proposito con un `role` desconocido, y `migrate` tiene `restart: on-failure` (`docker-compose.yml:44-51`): fallaria en bucle y la app no arrancaria.

### 4.3 Roles de sistema y una org nueva

`app/services/org_roles.py` tiene `ensure_system_roles(session, org_id)`, idempotente: agrega sin commit la fila ADMIN o STAFF que falte. La llaman la creacion de orgs y, como red, las escrituras que buscan un rol de sistema y no lo encuentran (por ejemplo una org creada por la imagen vieja durante el deploy, ver 4.2). Solo se llama bajo `lock_org` y dentro de una escritura, nunca en un `GET`; bajo ese lock no puede chocar con otra escritura de la misma org, asi que no hay reintento por `IntegrityError` (un reintento sin `session.begin_nested()` dejaria la transaccion abortada, y con el lock no hace falta). Si igual chocara, es un bug y sale como 500. Una lectura que no encuentra el rol de sistema lo trata como STAFF sin permisos extra y loguea un warning.

Una org creada por la imagen vieja en la ventana del deploy no tiene roles de sistema, y `GET roles` (una lectura) nunca llama `ensure_system_roles`. Por eso el runbook del PR 1 suma un chequeo de solo lectura despues del deploy: que cada org tenga sus dos roles de sistema (`select o.slug from organizations o where (select count(*) from org_roles r where r.org_id = o.id and r.system_key is not null) < 2`). Si alguna no los tiene, se arreglan con un script de `scripts/` que llama `ensure_system_roles`. En Velvet, `AddMemberDialog` manda el `{"role": "STAFF"}` legado cuando la lista de roles no trae el rol de sistema STAFF.
Los tests de migraciones viejas (`tests/test_migration_0027.py:157-164` y los que siembran orgs o miembros despues de `run_downgrades_after`) corren con el esquema anterior a `org_roles`: no pueden usar los helpers nuevos. `_seed_old_shape` llama `make_org` y `make_org_member` despues de `run_downgrades_after` (`tests/test_migration_0027.py:159`, `:256`, `:316-319`), y `make_org` va a llamar `ensure_system_roles` sobre una tabla que no existe. Siembran con SQL crudo en la forma vieja (helpers `make_org_pre_roles` y `make_member_pre_roles` en `tests/migration_helpers.py`), y el PR 1 los ajusta. Ojo: `run_upgrades_after` (`:578`) corre tambien la migracion nueva sobre esos datos, asi que el backfill de `role_id` tiene que funcionar con lo que sembro el test.

La llaman `create_organization` (`app/routers/organizations.py:127`, en el mismo commit), `scripts/seed_e2e.py` (solo cuando `_upsert_org`, `scripts/seed_e2e.py:89-96`, crea la org; las membresias de `:145-148` buscan el rol de sistema por `system_key`), y los helpers de tests (`make_org` o el fixture `org` de `tests/conftest.py`; `make_org_member` pasa a recibir `role: OrgRole | OrgRoleRow` y busca el rol de sistema de la org).

## 5. Como se decide un permiso en el backend

### 5.1 Un solo lugar

`app/core/deps.py` gana:

```python
@dataclass(frozen=True)
class OrgAccess:
    user: User
    org_id: uuid.UUID
    is_site_admin: bool
    role_id: uuid.UUID | None      # None para todo SITE_ADMIN, miembro o no: ese camino no consulta la base
    role_name: str | None          # para el mensaje del 403; None para SITE_ADMIN
    system_key: OrgRole | None
    permissions: frozenset[OrgPermission]

    def can(self, permission: OrgPermission) -> bool:
        return permission in self.permissions


def get_org_access(org_id: uuid.UUID, user: User = Depends(get_approved_user),
                   session: Session = Depends(get_session)) -> OrgAccess:
    """The user's access to org_id: SITE_ADMIN gets every permission; a non-member gets 403."""


def require_org_permission(permission: OrgPermission) -> Callable[..., User]:
    """Dependency factory: the user, if their access to org_id includes permission. 403 otherwise."""
```

- `get_org_access` solo envuelve una funcion plana, `resolve_org_access(session, user, org_id) -> OrgAccess`, que decide y lanza el 403 de no miembro. Asi los tokens pueden resolver el lado usuario sin la cadena JWT (7.2).
- `resolve_org_access` hace una sola consulta: `UserOrganization` con join a `OrgRoleRow` por `user_id` y `org_id`. La resolucion de permisos (ADMIN es todo; si no, el array del rol filtrado a claves conocidas) vive en `app/services/org_roles.py` (`resolve_permissions`), sin FastAPI.
- `resolve_permissions` tambien hace cumplir las reglas del catalogo al leer, no solo al escribir: descarta las claves reservadas (`members:manage`, `roles:manage`, `api_tokens:manage`) si el rol no es el de sistema ADMIN, y descarta los permisos a los que les falta algo de su `requires`. Cada descarte loguea un warning. Asi una fila mal escrita a mano o por un bug no da acceso.
- Un valor del array que ya no esta en el catalogo se ignora y se loguea como warning (puede pasar si un rollback de codigo convive con datos nuevos). Por eso toda respuesta con permisos (`OrgRolePublic.permissions`, `userinfo`) se arma con `resolve_permissions`, nunca con el array crudo: con `list[OrgPermission]`, una clave desconocida haria fallar la validacion de la respuesta (500).
- SITE_ADMIN: `permissions` es todo el catalogo y no consulta la base, igual que hoy (`app/core/deps.py:106`).
- `require_org_permission` devuelve `User`, asi las rutas siguen con `admin: User = Depends(...)` y no cambian sus cuerpos.
- `get_org_member` queda como `get_org_access(...).user`: es la base de miembro de 3.1.
- `get_org_admin` e `is_org_admin` se borran al final del PR 2: ninguna ruta los usa.
- `can_see_contact(access: OrgAccess) -> bool` sigue siendo el unico lugar que decide el contacto, y hoy es `access.can(OrgPermission.GUESTS_CONTACT)`.
- `contact_scope` depende de `get_org_access` en vez de `get_approved_user` y la sesion.
- `_require_contact_access` (`app/routers/guests.py:151`) recibe el `OrgAccess` y mantiene el detail `contact_admin_only` para no romper a Velvet. El nombre del detail queda viejo, pero cambiarlo no aporta y obliga a un PR coordinado.
- En `events.py` (`:327` y `:393`), `is_org_admin(...)` pasa a `access.can(OrgPermission.EVENTS_VIEW_ALL)`, con `access: OrgAccess = Depends(get_org_access)`.

Mensaje del 403 (patron de `CLAUDE.md`):

```
Cannot <accion>: your role '<nombre>' in organization <org_id> lacks the '<permiso>' permission.
Ask an organization admin to grant it in the organization's roles settings.
```

### 5.2 Rendimiento y cache

- FastAPI cachea una dependencia por request cuando la misma funcion aparece varias veces. `contact_scope`, `require_org_permission(...)` y `get_org_member` dependen todas de `get_org_access`, asi que hay **una** consulta por request. Hoy hay dos en las rutas con `contact_scope` y un chequeo de admin.
- La consulta va por la PK de `user_organizations` y la PK de `org_roles`: no hace falta indice nuevo para esto.
- No hay cache entre requests ni permisos en el JWT. Un cambio de rol se aplica en el siguiente request. Con una sola instancia y pocos usuarios no hay carga que lo justifique, y un JWT con permisos quedaria viejo hasta que expire.
- `require_org_permission(p)` crea una funcion por permiso. Se construyen una vez al importar el modulo (una constante por permiso, por ejemplo `REQUIRE_STATS_VIEW`) para que el cache por request y el `openapi.json` sean estables. Cada factory distinta no comparte cache entre si, pero eso no importa: el trabajo caro esta en `get_org_access`, que si se comparte.

### 5.3 Nada fuera de `deps.py` decide

Un test (`tests/test_route_permissions.py`) recorre `app.routes`.
Cada ruta con `{org_id}` en el path tiene que depender de `get_org_access` (directo, o por medio de `get_org_member` o `require_org_permission`), salvo las de SITE_ADMIN, que dependen de `get_site_admin`. `PATCH /organizations/{org_id}` tiene las dos: es de SITE_ADMIN y lleva `contact_scope` (`app/routers/organizations.py:184`), asi que un no miembro recibe el 403 de `get_org_access` antes que el de `get_site_admin`. El status no cambia.
Ademas compara contra una tabla escrita a mano, ruta por ruta, con el permiso que pide (la tabla de 3.2).
Una ruta nueva sin entrada en la tabla falla el test.

## 6. API para Velvet

Todas las rutas nuevas van bajo `/organizations/{org_id}/roles` en un router nuevo `app/routers/org_roles.py`, con `{role_id:uuid}` como converter (trap de prefijos compartidos de `CLAUDE.md`).
Todas piden `roles:manage`, tambien el `GET` que usa el selector de rol de miembros. En v1 `roles:manage` y `members:manage` son solo de ADMIN, asi que quien asigna roles siempre puede listarlos. Si algun dia se abren a otros roles, el `GET` necesita un chequeo "cualquiera de" que hoy no existe.

### 6.1 Esquemas

```jsonc
// OrgPermissionInfo
{ "key": "door:checkin", "group": "door", "reserved_for_admin": false, "requires": [] }
// key: OrgPermission; group: OrgPermissionGroup; requires: list[OrgPermission].
// group es un enum OrgPermissionGroup: door, guests, meetups, registrations, audit, stats, admin.
// Velvet lo traduce (Puerta, Invitados, Meetups, Solicitudes, Auditoria, Estadisticas, Administracion).

// OrgRolePublic
{
  "id": "uuid",
  "name": "Puerta",
  "system_key": null,            // OrgRole | None
  "permissions": ["door:checkin"], // list[OrgPermission]; ADMIN: la lista completa calculada
  "member_count": 3,
  "editable": true,              // false para ADMIN
  "deletable": true              // false para ADMIN y STAFF
}

// OrgRoleListResponse (GET)
{ "permissions": [OrgPermissionInfo, ...], "roles": [OrgRolePublic, ...] }
```

`permissions` del catalogo va en el mismo `GET` para que la pantalla de ajustes sea un solo request.
Orden de `roles`: ADMIN, STAFF, y despues los propios por nombre.
Ningun campo de respuesta tiene default (leccion de reviews).

### 6.2 Rutas

| Ruta | Cuerpo | Respuesta | Errores |
|------|--------|-----------|---------|
| `GET /organizations/{org_id}/roles` | | 200 `OrgRoleListResponse` | 401, 403, 404 org |
| `POST /organizations/{org_id}/roles` | `{"name": str, "permissions": list[OrgPermission]}` | 201 `OrgRolePublic` | 409 nombre repetido; 422 permiso desconocido, reservado o sin su `requires`; 409 si la org ya tiene 20 roles propios |
| `PATCH /organizations/{org_id}/roles/{role_id:uuid}` | `{"name"?: str, "permissions"?: list[OrgPermission]}` | 200 `OrgRolePublic` | 404; 409 rol ADMIN (no editable) o nombre de un rol de sistema; 409 nombre repetido; 422 como arriba |
| `DELETE /organizations/{org_id}/roles/{role_id:uuid}` | | 204 | 404; 409 rol de sistema; 409 rol con miembros (dice cuantos y que se reasignen primero) |

- `name`: 1 a 40 caracteres despues de `strip`, `StringConstraints` en el `str` interno.
- `permissions` se tipa `list[OrgPermission]` en requests y responses: una clave desconocida es 422 de validacion, y el enum queda en `openapi.json`.
- `permissions` es la lista completa que queda, no un diff. Duplicados se descartan. El orden guardado es el del catalogo.
- STAFF acepta `permissions` y rechaza un `name` distinto del actual (409). Mandar su nombre actual no es error, para que la UI pueda mandar el formulario entero.
- El limite de 20 roles propios por org es para que la UI no tenga que paginar y no tiene otro motivo.

### 6.3 Miembros

`POST` y `PATCH /organizations/{org_id}/members/{user_id}`:

```jsonc
{ "role_id": "uuid" }        // nuevo
{ "role": "STAFF" }          // legado, se sigue aceptando
```

Exactamente uno de los dos (422 si vienen los dos o ninguno).
`role` legado se traduce al rol de sistema de la org.
`role_id` de otra org o inexistente: 404 (no 422, para no revelar ids de otras orgs).

`OrgMemberPublic` (y cada item de `GET members`):

```jsonc
{ "user_id": 5, "org_id": "uuid", "username": "carla",
  "role": "STAFF",                 // legado, calculado; tipo OrgRole
  "role_id": "uuid", "role_name": "Puerta", "role_system_key": null }  // OrgRole | None
```

### 6.4 `GET /auth/userinfo`

Cada `org_memberships[]` suma `role_id`, `role_name`, `role_system_key` y `permissions: list[OrgPermission]` en `OrgMembershipPublic` (la lista resuelta y filtrada por `resolve_permissions`; ADMIN trae todo el catalogo).
`role` sigue con el valor legado, calculado.
Para un SITE_ADMIN la lista sigue vacia y Velvet sigue tratandolo como "todo".

La resolucion de `permissions` para userinfo usa `resolve_permissions`, la misma funcion que `get_org_access`.
El `selectinload` de `app/routers/auth.py:150` suma `UserOrganization.role_row`.

### 6.5 Ultimo admin

En `PATCH` y `DELETE` de miembros, si el cambio deja a la org sin ningun miembro con el rol ADMIN que este aprobado y no deshabilitado, responde 409.

En `PATCH`:

```
Cannot change the role of 'carla': they are the last admin of organization <org_id>.
Give the ADMIN role to another member first.
```

En `DELETE`:

```
Cannot remove 'carla': they are the last admin of organization <org_id>.
Give the ADMIN role to another member first.
```

- Aplica tambien a un SITE_ADMIN. Puede dar ADMIN a otro miembro primero; la regla protege a la org de un error, no de una persona.
- Si la org ya no tenia admins (dato viejo), los cambios que no tocan admins pasan. La regla es "no bajar de uno a cero", no "tiene que haber uno".
- Deshabilitar un usuario (`PATCH /staff/{id}/disable`, solo SITE_ADMIN) no se bloquea: es una accion global y el SITE_ADMIN puede reparar la org.
- Concurrencia: las escrituras de miembros y roles empiezan con `lock_org(session, org_id)` (`app/services/org_lock.py`) y hacen un solo commit, asi dos bajas simultaneas de los dos ultimos admins no pasan las dos.

### 6.6 OpenAPI

Ejemplos en `app/openapi_examples/org_roles_examples.py`, errores combinados con `merge_error_responses`, y `openapi.json` regenerado en cada PR de backend que cambia schemas.

## 7. Seguridad y escalada

### 7.1 Reglas

1. Solo quien tiene `roles:manage` edita roles, y solo quien tiene `members:manage` asigna roles. En v1 eso es ADMIN y SITE_ADMIN.
2. Un rol no puede dar lo que su editor no tiene: el service valida `nuevos permisos <= permisos del editor`. En v1 se cumple siempre (ADMIN tiene todo), pero el chequeo queda escrito y testeado para cuando se abra `roles:manage` a otros roles.
3. Los permisos reservados (3.2) no se pueden poner en un rol que no sea ADMIN.
4. El rol ADMIN no se edita ni se borra. STAFF no se borra ni se renombra.
5. Nadie deja a una org sin admin (6.5).
6. SITE_ADMIN tiene todo en todas las orgs. Para la regla 5 cuenta solo si ademas tiene una membresia real con el rol ADMIN en esa org (en produccion el SITE_ADMIN es ADMIN miembro de dos orgs); el bypass no cuenta.

### 7.2 API tokens

Los API tokens no tienen rol ni pasan por `get_org_access`: siguen con `ApiTokenPermission` y `require_token_permission`, que es otro catalogo.
No se unen los dos catalogos: un token es una integracion con permisos de integracion (`registrations:create`), no una persona de la org.
Crear o editar un token pide `api_tokens:manage`, reservado a ADMIN, asi que un rol propio no puede fabricar un token.

El spec de permisos de tokens (`docs/superpowers/specs/2026-12-22-api-token-scopes-design.md`, secciones 7 y 8) une los dos catalogos con un puente, `creator_needs`: por cada `ApiTokenPermission`, los `OrgPermission` que necesita quien lo da.
Con ese puente entra el tope del creador: un token nunca tiene mas que quien lo crea o lo edita (su 8.1, regla 3).
En v1 se cumple siempre, porque solo ADMIN gestiona tokens, pero queda escrito y testeado.
El orden de entrega es el de su 7.3: primero los PR 1 y 2 de este spec, despues los de tokens.
Por eso el PR 2 deja la resolucion del acceso en una funcion plana, `resolve_org_access(session, user, org_id) -> OrgAccess`, que `get_org_access` envuelve: `require_org_access` de tokens la llama sin pasar por la cadena JWT, y su lado usuario nace como `OrgPermission | None`.

### 7.3 Notificaciones push

El spec de push (`docs/superpowers/specs/2026-12-20-web-push-design.md`, seccion "Quien recibe") manda avisos de solicitudes nuevas "solo a los admins", como pidio el usuario.
Crea `app/services/org_admins.py` con tres funciones sobre el mismo filtro de membresia ADMIN: `org_admin_recipient_ids` (destinatarios), `user_admin_org_ids` (elegibilidad: `eligible` de `GET /push/config` y el 403 `push_not_eligible` de `PUT /push/subscriptions`) e `is_org_admin`, que se muda desde `app/core/deps.py:161-168` y deja ahi un wrapper.
`org_admin_recipient_ids` toma miembros ADMIN de la org que estan aprobados (`is_approved`) y no deshabilitados (`is_disabled`), como dice el spec de push en "Quien recibe". `org_admin_recipient_ids` y `user_admin_org_ids` excluyen al SITE_ADMIN que no es miembro, y se evaluan al mandar. `is_org_admin` mantiene el bypass de SITE_ADMIN (lo prueba `test_is_org_admin_still_lets_site_admin_through` del plan de push), porque `can_see_contact` (`app/core/deps.py:171-173`) depende de el.

**Esta seccion manda sobre el spec de push.** Donde el spec de push dice otra cosa sobre que pasa con destinatarios y elegibilidad cuando llegan los roles, vale lo que dice aca; el spec de push se alinea a esta seccion.

Con roles:

- Destinatarios y elegibilidad se mueven **juntos**, con una sola regla: miembro real de la org (el SITE_ADMIN no miembro sigue afuera) cuyo rol es el de sistema ADMIN. Es la regla de hoy dicha con `system_key`, para no cambiar a quien le llega.
- Las tres funciones pasan a `app/services/org_roles.py`, junto a `resolve_permissions`, y `org_admins.py` se borra. En el PR 1, `is_org_admin` solo cambia `role` por `system_key` y conserva el bypass de SITE_ADMIN; se borra en el PR 2, como el resto (5.1).
- El banner de Velvet que pide activar avisos sigue usando `eligible` del backend: no se gatea con `useCan`, porque `useCan` da todo a un SITE_ADMIN y la elegibilidad no.
- Si push se mergea primero: su filtro lee `user_organizations.role`, que el PR 1 deja sin uso. El PR 1 lo pasa a `system_key == ADMIN` y mueve las funciones a `org_roles.py`. Si roles se mergea primero, push nace con `org_roles.py`.
- Si el PR 2 de roles se mergea antes que push, push nace sin `is_org_admin`: no lo muda a `org_admins.py`, no deja el wrapper en `app/core/deps.py`, no escribe `test_is_org_admin_still_lets_site_admin_through`, y no usa la firma vieja `can_see_contact(user, org_id, session)` (desde el PR 2 es `can_see_contact(access)`).
- Que reciba tambien quien tenga `registrations:review` (un rol propio que revisa solicitudes) es una decision del usuario (seccion 13). El cambio seria solo la regla de esas funciones: `"registrations:review" in resolve_permissions(...)`, siempre con membresia real.

## 8. Audit trail

`EventType` suma (todos de 32 caracteres o menos, el largo de `event_log.event_type`):

| Evento | Cuando | `reason` |
|--------|--------|----------|
| `ORG_ROLE_CREATED` | `POST roles` | `Role 'Puerta' (<id>) created with door:checkin, guests:edit` |
| `ORG_ROLE_UPDATED` | `PATCH roles` | `Role 'Puerta' (<id>): renamed from 'Door'; granted payments:manage; revoked guests:edit` |
| `ORG_ROLE_DELETED` | `DELETE roles` | `Role 'Puerta' (<id>) deleted` |
| `ORG_MEMBER_ADDED` | `POST members` | `User 'carla' (id=5) added with role 'Puerta'` |
| `ORG_MEMBER_ROLE_CHANGED` | `PATCH members` | `User 'carla' (id=5): role 'Staff' -> 'Puerta'` |
| `ORG_MEMBER_REMOVED` | `DELETE members` | `User 'carla' (id=5) removed (role 'Puerta')` |

- `actor_id` es quien hizo el cambio, `org_id` la org, `guest_id` y `meetup_id` en null.
- El evento va en el mismo commit que el cambio (regla 3), y el log de structlog despues del commit.
- Un `PATCH` que no cambia nada no escribe evento.
- `reason` tiene 500 caracteres de largo maximo. Con 15 permisos el peor caso entra; el service corta con `...` por si acaso.
- Estos eventos no tienen datos de contacto, asi que `redact_event_reason` no los toca.
- Salen en `GET events/` (pide `events:view_all`). Velvet suma sus etiquetas en la pantalla de auditoria.
- La persona afectada queda solo en `reason`, no en una columna. Ver decisiones.

## 9. Velvet

### 9.1 Sesion

- `src/domain/session/OrgContext.tsx`: `useOrgPermissions(): Set<OrgPermission>` y `useCan(permission): boolean`. Para un SITE_ADMIN (sin `org_memberships`) es todo el catalogo. El tipo `OrgPermission` es el generado (`velvet/CLAUDE.md:13`: los tipos de la API no se escriben a mano). `generate:api` (`velvet/package.json:20`) genera solo la union, sin valores, asi que `src/domain/session/permissions.ts` tiene solo el array de valores en runtime, chequeado con `satisfies Record<OrgPermission, true>`: un permiso nuevo en el backend rompe el typecheck hasta sumarlo.
- `useIsOrgAdmin` se reemplaza por `useCan(...)` en cada lugar de la tabla de 2.4 y se borra. Las filas "hoy sin gate" suman su `useCan`: el boton o la accion no se muestra sin el permiso. Las props que hoy llevan un `isOrgAdmin` para varias cosas se parten en una prop por permiso. Donde hoy significa "administra la org" (menu Organizaciones), pasa a `useCan("members:manage")`.
- `src/app/access.ts`: `Access` pasa a `"everyone" | "siteAdmin" | { permission: OrgPermission }`. `navItems.ts` usa los permisos de la tabla de 2.4.
- Permisos frescos: `AuthContext` suma `refreshUser()`. Se llama al volver el foco a la pestana (`visibilitychange`) y cuando una llamada a una ruta de org responde 403, desde el middleware del cliente `api`. Varios 403 en paralelo (por ejemplo `contact_admin_only` mas otro) disparan un solo refresco: se reusa la promesa en curso, y no se refresca por 403 si el ultimo refresco fue hace menos de 30 segundos (un 403 que se repite no genera un bucle de pedidos). Sin esto, un permiso nuevo o quitado no se ve hasta recargar, porque `userinfo` se pide una vez (`AuthContext.tsx:25-26`).
- El middleware del cliente es de modulo (`src/api/client.ts:40-63`), no un hook: `AuthProvider` le registra un callback al montar y lo saca al desmontar. `refreshUser()` no toca `isLoading`: ponerlo en `true` desmontaria la app entera mientras refresca. Si el propio `userinfo` del refresco responde 403 (el usuario fue deshabilitado o desaprobado despues del login), se cierra la sesion igual que con un 401.
- Compatibilidad con un backend anterior al PR 3 (por ejemplo durante un rollback): si `org_memberships[].permissions` no viene, `useOrgPermissions` usa el `role` legado: `ADMIN` es todo el catalogo y cualquier otro valor son los tres permisos STAFF por defecto (`door:checkin`, `guests:edit`, `meetups:import`). Tiene su test unitario.
- `useCan(permission, orgId?)`: sin `orgId` mira la org activa; con `orgId` busca esa org en `org_memberships`. Las secciones Roles y Miembros actuan sobre el `:orgId` de la URL (`src/features/organizations/OrganizationDetailPage.tsx:37-39`), que puede no ser la org activa, asi que pasan `orgId`.

### 9.2 Ajustes de roles

Nueva seccion "Roles" en `OrganizationDetailPage`, al lado de `MembersSection` y `ApiTokensSection`, visible con `roles:manage`.

- Escritorio: lista de roles a la izquierda (Admin, Staff, propios, con su cantidad de miembros) y el rol elegido a la derecha.
- Celular: un selector de rol arriba y los permisos abajo. Velvet se usa en la puerta desde el telefono, aunque los ajustes no son de la puerta.
- Permisos agrupados por `group` (Puerta, Invitados, Meetups, Solicitudes, Auditoria, Estadisticas, Administracion), un interruptor por permiso con nombre y una linea de descripcion.
- Admin: todos prendidos y bloqueados, con la nota "El rol Admin siempre tiene todos los permisos".
- Reservados: en Staff y roles propios se ven apagados y bloqueados, con la nota "Solo para Admin".
- Dependencias (los `requires` de 3.2): prender `registrations:review` o `guests:merge` prende `guests:contact`, y prender `door:guest_type` prende `payments:manage`; apagar uno requerido apaga los que dependen de el. La UI lo hace sola y lo dice en un texto chico, y el backend lo valida igual.
- Guardado: barra "Tenes cambios sin guardar" con Guardar y Descartar, como Discord. Guarda con un `PATCH` con la lista completa. Salir con cambios pide confirmacion.
- Crear rol: dialogo con nombre; arranca sin permisos.
- Borrar rol: confirmacion. Si tiene miembros, el boton esta deshabilitado con "Reasigna a sus N miembros primero".
- Errores 409 y 422: el `detail` del backend en un toast, como el resto de Velvet (`extractApiError`).

### 9.3 Miembros

- `OrgRoleSelect` lista los roles de `GET roles` en vez de STAFF y ADMIN fijos, y manda `role_id`.
- `AddMemberDialog` arranca con Staff.
- `MemberRow` muestra `role_name`.
- El 409 de ultimo admin se muestra con su `detail`.

### 9.4 "Solo visible para admins"

El texto (`src/lib/i18n/messages/common.ts:34`) deja de ser cierto cuando Staff o un rol propio puede tener `guests:contact`.
Pasa a "Oculto", con tooltip y `aria-label` "Tu rol no tiene permiso para ver datos de contacto".
El componente `AdminOnlyValue` se renombra `RestrictedValue` y su test de Cypress (`src/components/AdminOnlyValue.cy.tsx:11`) cambia con el texto.

### 9.5 Tipos

`npm run generate:api` despues de cada PR de backend. `OrgPermission` y `OrgPermissionGroup` salen del `openapi.json`.

## 10. Tests

### 10.1 Backend

- **Equivalencia del dia uno** (`tests/test_route_permissions.py`, PR 2): la tabla de 5.3, mas un recorrido de todas las rutas de 2.2 con un STAFF y un ADMIN de sistema. Para cada una, afirma que el status es 403 cuando la tabla de 2.2 dice que hoy es 403, y que no es 403 cuando hoy pasa. Ademas del status, el recorrido compara lo que cambia con 200: `GET events/guests/{id}` de STAFF trae solo BAN y UNBAN y el de ADMIN todo (`app/routers/events.py:327`); `GET events/staff/{otro}` es 403 para STAFF y 200 para ADMIN, y el propio 200 para los dos (`:393`); contacto redactado para STAFF y visible para ADMIN; y los cuerpos de `guests/mazmo`, `guests/manual` y `PATCH guests/{id}` van con y sin campos de contacto, porque `contact_admin_only` solo sale con esos campos. El primer commit del PR 2 tiene solo ese recorrido de comportamiento, en verde **contra main antes del refactor**; la tabla de dependencias de 5.3 entra con el refactor. El refactor no toca el recorrido. Es lo que prueba "cero cambio de comportamiento". Recorre tambien con un no miembro (403 en todas) y con un SITE_ADMIN que no es miembro (pasa en todas).
- **Editar sin contacto y al reves**: un rol con `guests:contact` sin `guests:edit` recibe 403 en `PATCH guests/{id}` aunque solo mande `phone`; un rol con `guests:edit` sin `guests:contact` puede editar `displayname` y recibe `contact_admin_only` si manda `phone`.
- **Un test por permiso**: un rol propio con ese permiso mas su cierre de `requires` (por ejemplo `guests:merge` con `guests:contact`) pasa en las rutas de esos permisos y recibe 403 en todas las demas. Los roles se siembran directo en la base, sin pasar por la API (que no deja guardar `guests:merge` solo). Parametrizado sobre los permisos no reservados de `PERMISSIONS`, asi un permiso nuevo sin rutas en la tabla falla. Excepcion: `guests:contact` no tiene rutas propias (cambia lo que se ve y lo que se puede mandar); lo cubren el recorrido de contacto y el test de editar sin contacto. Los reservados los cubre el recorrido ADMIN y STAFF.
- **Reglas al leer**: una fila STAFF sembrada con `members:manage` recibe 403 en `GET members`; un rol propio sembrado con `guests:merge` sin `guests:contact` recibe 403 en merge; una clave desconocida en el array no rompe nada (200 en `userinfo` y `GET roles`, sin esa clave).
- **Contacto** (`tests/test_contact_visibility.py`): `staff_walk` y `admin_walk` siguen igual. Se suman dos recorridos: Staff con `guests:contact` prendido (tiene que ver todo, igual que `test_admin_sees_contact`) y un rol propio sin `guests:contact` pero con `guests:ban` y `payments:manage` (sus rutas de admin no muestran contacto). La parametrizacion de `test_admin_sees_contact` pasa a ser sobre "quien tiene `guests:contact`".
- **Migracion** (`tests/test_migration_0034.py` o el numero que toque): sembrar orgs con miembros ADMIN y STAFF en la revision anterior, subir, y comprobar roles, `role_id`, permisos de STAFF y que un `role` raro hace fallar la migracion. `downgrade()` probado con `run_downgrades_after`. Como la base de tests sale de `create_all` (trap de `CLAUDE.md`), se prueba tambien la cadena real en una base descartable: `alembic upgrade <revision anterior>`, sembrar miembros ADMIN y STAFF y uno con un `role` raro, `alembic upgrade head` (tiene que fallar por el raro; sin el, pasar), y `alembic downgrade` de vuelta. Tambien: subir, bajar un ADMIN a STAFF cambiando solo `role_id`, hacer downgrade y comprobar que su `role` es `'STAFF'`.
- **Drift**: los tests de `compare_metadata` siguen dando `[]` con la excepcion de `include_object` para `user_organizations.role` (PR 1), y sin ella despues del PR 6.
- **Varios**: `ensure_system_roles` arma los roles que faltan a una org sin roles (y no duplica si ya estan); 422 con `role` y `role_id` juntos o sin ninguno; el limite de 20 roles propios (409 en el 21); `POST /organizations/` crea los dos roles de sistema; `tests/test_seed_e2e.py:34` se actualiza en el PR 3 para "e2e-caja".
- **Roles**: crear, renombrar, editar permisos, borrar; nombre repetido con otra capitalizacion (409); permiso reservado (422); `requires` faltante (422); ADMIN no editable (409); STAFF no renombrable (409); rol con miembros (409); rol de otra org (404); 401 sin auth; 403 con STAFF.
- **Ultimo admin**: bajar y sacar al ultimo (409), tambien como SITE_ADMIN; un admin deshabilitado no cuenta; con dos admins pasa; concurrencia con `lock_org` como `test_merge_waits_for_org_lock`.
- **Fusion**: un rol con `guests:merge` sin `guests:contact` no se puede guardar (422).
- **Escalada**: el chequeo `nuevos <= del editor` con un editor ficticio sin un permiso (test del service, sin ruta).
- **Audit**: cada ruta de roles y miembros escribe su evento con el `reason` exacto; un `PATCH` sin cambios no escribe; el evento y el cambio son atomicos (fallo en el commit no deja ninguno).
- **Una consulta por request**: un listener `before_cursor_execute` sobre `session.connection()` (trap de `CLAUDE.md`) cuenta las consultas a `user_organizations` en una ruta con `contact_scope` y permiso: tiene que ser 1.
- **userinfo**: `permissions` resuelto para ADMIN, STAFF y un rol propio; SITE_ADMIN con lista vacia.
- Los tests que comparan cuerpos exactos (trap de `CLAUDE.md`) se actualizan por los campos nuevos de `OrgMemberPublic` y `userinfo`. Suite completa antes de cada commit.

### 10.2 Velvet

- Unit de `useCan` y `canAccess` con ADMIN, STAFF, rol propio y SITE_ADMIN, y con `orgId` de una org que no es la activa.
- Unit del refresco por 403: varios 403 juntos hacen un solo `userinfo`, y otro 403 antes de 30 segundos no hace ninguno.
- Cypress de componente para la seccion de roles: bloqueos de Admin, reservados, la dependencia contacto y solicitudes, la barra de cambios, borrar con miembros.
- Cada componente de la tabla de 2.4 que hoy recibe `isOrgAdmin` en su test pasa a recibir el permiso concreto.
- `scripts/seed_e2e.py` suma un usuario con un rol propio ("e2e-caja": `door:checkin` y `payments:manage`, sin `guests:edit` ni `meetups:import`) para un e2e que cobra sin ser admin y no ve los botones de agregar invitado, sincronizar ni crear meetup. El rol se busca por nombre y sus permisos se reescriben en cada corrida (upsert, como el resto del seed). Cada corrida tambien vuelve el STAFF de sistema de la org de e2e a sus permisos por defecto (`staff_default`) y borra los demas roles propios de esa org (sus miembros pasan antes a STAFF), para que un e2e anterior no deje roles o permisos cambiados.
- Cypress de componente para cada fila "hoy sin gate" de 2.4: sin el permiso, el boton no esta (check-in, walk-in, sincronizar, nuevo meetup, agregar, editar, vincular y desvincular, refrescar desde Mazmo).

## 11. Entrega en PRs chicos

Orden de deploy: cada PR de backend se deploya antes del PR de Velvet que lo usa. Cada PR deja todo funcionando solo.

| PR | Repo | Que | Cambia comportamiento |
|----|------|-----|-----------------------|
| 1 | backend | `OrgPermission` y `PERMISSIONS`; `org_roles`; migracion de 4.2 (roles de sistema por org, `role_id`, `role` pasa a nullable y sin uso); miembros, `create_organization`, seeds y helpers de tests escriben `role_id`; `role` legado calculado en las respuestas; excepcion de `include_object` para `user_organizations.role` (4.2). `POST` y `PATCH members` toman `lock_org` desde este PR (lo necesitan para `ensure_system_roles`, 4.3); el seed, los helpers de tests y `create_organization` (la org todavia no es visible para nadie) no lo toman. Todo lo que hoy lee `user_organizations.role` pasa a leer `role_row.system_key`: `get_org_admin` e `is_org_admin` (`app/core/deps.py:152`, `:168`), el validator de `OrgMembershipPublic` (`app/schemas/auth.py:29`, con el `selectinload` de `role_row` en `app/routers/auth.py:150` ya en este PR), las rutas de miembros (`GET members` suma `selectinload(UserOrganization.role_row)` para no hacer una consulta por miembro; `app/routers/organizations.py:247`, `:289`, `:293`, `:302`, `:306`, `:338`, `:350`, `:354`), `scripts/seed_e2e.py:147` y `:148` (`membership.role = org_role`), y `tests/test_seed_e2e.py:34`. Como `role` sale del modelo, `basedpyright` encuentra cualquier otro. El detail del 409 de `:289` y el campo `new_role` del log de `:350` siguen con el string legado. Ninguna regla cambia todavia | no |
| 2 | backend | Recorrido de equivalencia de 10.1 en verde contra el codigo viejo (primer commit). Despues `get_org_access`, `require_org_permission`, `can_see_contact(access)`, todas las rutas de 2.2 migradas, `get_org_admin` e `is_org_admin` borrados (si push ya esta, tambien su test `test_is_org_admin_still_lets_site_admin_through`, que cubre ese bypass; `can_see_contact` pasa a tener sus propios tests), docstrings de 2.3 corregidos | no (el test lo prueba) |
| 3 | backend | Router de roles, `role_id` en miembros, regla del ultimo admin, eventos de 8, campos nuevos en `userinfo` y `OrgMemberPublic`, push sin cambios de regla (7.3), rol "e2e-caja" en `scripts/seed_e2e.py` (10.2) | si: suma la regla del ultimo admin y la API nueva |
| 4 | velvet | `useCan`, `Access` por permiso, `refreshUser`, todos los gates de 2.4, "Oculto" | no (con roles de sistema da lo mismo) |
| 5 | velvet | Seccion Roles, selector de rol en miembros, etiquetas de auditoria | si |
| 6 | backend | Migracion que borra la columna `user_organizations.role` (contract) y saca su excepcion de `include_object`. Solo la columna: el `role` legado de la API se queda | no |

- La migracion del PR 1 la corre el servicio `migrate` del compose con la imagen nueva (`docker-compose.yml:44-46`), y `app` arranca solo si termina bien (`scripts/deploy.sh`).
- Rollback a una imagen anterior al PR 1: esa imagen no conoce la revision nueva y su `migrate` falla, asi que la app no arranca. El orden es: con la imagen nueva, `alembic downgrade <revision anterior>` (que rearma `role` desde `system_key`), y despues redeploy del sha viejo con `gh workflow run deploy.yml`. Lo escribe el runbook del PR 1: `infra/oci/scripts/admin-ssh.sh 'sudo docker exec alter-tracker-app-1 alembic downgrade <revision anterior>'` (el contenedor `app` tiene la imagen nueva y `DATABASE_URL`; un `docker compose run migrate` desde la shell no tiene `DB_USER` ni `DB_PASSWORD`, que solo exporta `scripts/deploy.sh:67-73`), e inmediatamente `gh workflow run deploy.yml -f sha=<sha viejo>`. Entre los dos pasos la imagen nueva sirve contra el esquema viejo y da 500. Para evitarlo, el runbook frena el contenedor despues del downgrade (`sudo docker stop alter-tracker-app-1`): la API queda caida hasta que el deploy viejo la levanta, en vez de responder errores.
- Rollback del PR 2 o el PR 3: no toca la base. Con la imagen del PR 2, los roles propios siguen funcionando en el backend (se resuelven desde `role_id`), pero se pierde la API de roles y `userinfo` deja de mandar `permissions`. Si los PR 4 o 5 de Velvet ya estan, el runbook primero vuelve atras Velvet (PR 5 y PR 4) y despues el backend; ademas Velvet usa el `role` legado cuando falta `permissions` (9.1), asi que un rollback hecho en otro orden no deja a nadie sin botones. Ese fallback es aproximado: mientras el backend este en el PR 2, un STAFF con permisos cambiados y los roles propios se muestran como STAFF por defecto (el backend igual decide bien), hasta que el backend vuelva a avanzar. Con la imagen del PR 1, un miembro con rol propio cuenta como STAFF hasta volver a avanzar: es una **ganancia de acceso** si su rol no tenia `guests:edit`, `door:checkin` o `meetups:import`, que el STAFF de esa imagen tiene fijos. Volver tan atras pide revisar quien tiene roles propios. Rollback del PR 6: igual que el del PR 1, `downgrade` con la imagen nueva antes del redeploy. El `downgrade()` del PR 6 hace `ADD COLUMN role VARCHAR(32) NULL` y la rellena desde `system_key`: nullable, porque el codigo de los PR 1 a 5 no la escribe y un `NOT NULL` haria fallar cada alta de miembro.
- El `role` legado de las respuestas y el cuerpo `{"role": ...}` no se borran en este trabajo. Velvet no recarga sola despues de un deploy, y un telefono de la puerta puede tener una pestana vieja abierta dias: esa pestana sigue funcionando porque el campo sigue estando. Borrarlo pide antes un aviso de version nueva en Velvet (fuera de alcance).
- Numero de migracion: este spec y el de push (`docs/superpowers/specs/2026-12-20-web-push-design.md` en la rama de push) piden los dos la `0034`. La que se mergea segunda toma el siguiente numero libre y ajusta `down_revision` y su `tests/test_migration_00NN.py`.
- Si push se mergea primero, las referencias de linea del PR 1 a `app/core/deps.py:161-168` (`is_org_admin`) quedan viejas: esa funcion ya vive en `app/services/org_admins.py` (ver 7.3).

## 12. Fuera de alcance

- Varios roles por miembro y la union de sus permisos (estilo Discord completo).
- Jerarquia de roles (un rol solo edita roles de abajo) y abrir `roles:manage` o `members:manage` a roles que no sean ADMIN.
- Permisos por meetup o por canal (por ejemplo, Puerta solo en un meetup).
- Permisos de lectura configurables: la base de miembro de 3.1 es fija.
- Separar ver contacto de editar contacto.
- Roles globales (`PossibleRoles`, `/staff/*`): no cambian.
- Roles para API tokens. Limitar un token a los permisos de su creador lo cubre el spec de permisos de tokens (7.2).
- Colores, iconos y orden manual de roles.
- Una columna `target_user_id` en `event_log`.
- Borrar el `role` legado de la API, y el aviso de version nueva en Velvet que haria falta antes.
- Plantillas de roles compartidas entre orgs.

## 13. Decisiones que el usuario puede revisar

Todas se tomaron sin consulta, con el criterio de cambiar lo minimo.

| Decision | Alternativa descartada | Por que |
|----------|------------------------|---------|
| Catalogo de permisos en codigo (`StrEnum`), asignacion por rol en la base | Catalogo en una tabla | Cada permiso necesita codigo que lo chequee: una fila sin codigo no hace nada. Igual que `ApiTokenPermission` |
| Permisos del rol en un array en `org_roles` | Tabla `org_role_permissions` (una fila por permiso) | Precedente de `api_tokens.permissions`; el rol se guarda entero de una vez; no hay consultas por permiso suelto |
| Un rol por miembro | Varios roles con union de permisos, como Discord | Mantiene `user_organizations` como esta y la regla del ultimo admin simple. Se puede sumar despues sin romper la API, con un campo nuevo `role_ids` al lado de `role_id` |
| Lecturas basicas fijas para todo miembro | Tambien configurables | Un rol sin lecturas no sirve en la puerta, y hacerlas configurables multiplica la tabla de equivalencia |
| `members:manage`, `roles:manage` y `api_tokens:manage` solo para ADMIN | Asignables a cualquier rol con el chequeo de escalada | Sin jerarquia, quien gestiona roles puede darse cualquier cosa. Con esto la escalada no es posible en v1 |
| Un solo permiso de contacto (ver y editar) | `guests:contact_view` y `guests:contact_edit` | Hoy es una sola regla (`can_see_contact`). Partirla es un cambio de comportamiento que nadie pidio |
| `registrations:review` requiere `guests:contact` | Independientes | Revisar una solicitud es contactar a la persona por telefono o Telegram |
| Checkin, undo y walk-in en un permiso (`door:checkin`) | Tres permisos | Son el trabajo de la puerta; nadie pidio separar deshacer |
| Crear y sincronizar meetups en un permiso (`meetups:import`) | Separados | Los dos traen datos de Mazmo y hoy los tiene todo miembro |
| Finalizar, cobro, ubicacion y clima en `meetups:manage` | Un permiso por accion | Hoy son "cosas de admin del meetup"; se pueden partir despues sin migrar datos (un permiso nuevo con el valor del viejo) |
| ADMIN siempre tiene todo, calculado | ADMIN con lista guardada y editable | Nadie puede dejar a una org sin quien la administre, y un permiso nuevo llega solo a ADMIN |
| Nombres de roles de sistema fijos ("Admin", "Staff") | Renombrables | Evita confusiones con la documentacion y los mensajes; los roles propios cubren otros nombres |
| Borrar un rol con miembros da 409 | Pasar sus miembros a Staff solo | Un cambio de permisos silencioso a varias personas es peor que pedir que se reasignen |
| La regla del ultimo admin aplica tambien al SITE_ADMIN | El SITE_ADMIN la saltea | El SITE_ADMIN puede dar ADMIN a otro antes; la regla evita errores |
| Un admin deshabilitado no cuenta como admin | Cuenta | No puede entrar, asi que no administra nada |
| Sin cache entre requests ni permisos en el JWT | Cache en memoria o claims en el JWT | Una consulta por PK por request es barata; un cache o un JWT quedan viejos despues de un cambio |
| Persona afectada solo en `reason` del evento | Columna `target_user_id` en `event_log` | Evita una migracion de una tabla grande para filtrar algo que hoy nadie filtra |
| Limite de 20 roles propios por org | Sin limite | La UI no pagina; ninguna org real necesita mas |
| "Oculto" con tooltip en vez de "Solo visible para admins" | Dejar el texto | El texto viejo seria falso apenas Staff tenga el permiso de contacto |
| Guardar permisos con boton, como Discord | Guardar cada interruptor al tocarlo | Evita dejar un rol a medio cambiar y escribe un solo evento por cambio |
| `contact_admin_only` sigue como detail del 403 | Renombrarlo | Velvet podria depender de el; cambiarlo no aporta |
| `guests:merge` requiere `guests:contact` | Fusionar sin permiso de contacto | La fusion escribe telefono, Instagram y Telegram en el invitado que queda |
| `door:guest_type` requiere `payments:manage` | Independientes | Marcar a alguien INVITED, VENDOR o STAFF lo exime del cobro |
| Avisos push: solo miembros con el rol ADMIN (lo que pidio el usuario) | Tambien quien tenga `registrations:review` | Respeta lo pedido; abrirlo es cambiar una regla en `org_roles.py` (7.3) |
| `org_roles.org_id` sin `ON DELETE` | `CASCADE` como `user_organizations.org_id` en produccion (`alembic/versions/0010_user_organizations.py:32`) | Las orgs no se borran en ningun flujo; si algun dia se borra una, que falle y obligue a pensar el orden es mas seguro que borrar roles en cascada. Como `user_organizations` si tiene `CASCADE` a `organizations`, borrar una org fallaria por el FK de `org_roles`, que es lo buscado |
| `user_organizations.role` queda nullable y sin uso en el PR 1 y se borra en el PR 6 (expand y contract); el `role` de la API se calcula | Borrarla en el PR 1, o escritura doble de `role` y `role_id` | La imagen vieja sigue sirviendo durante `migrate` y leeria una columna borrada. La escritura doble no ayuda al rollback (una imagen vieja no arranca sin `downgrade`) y puede desincronizarse |
| El `role` legado de la API se queda | Borrarlo en un PR final | Velvet no recarga sola y una pestana vieja perderia los controles de admin |

## 14. Dudas abiertas

- Los defaults de STAFF salen del codigo de hoy. Si en la practica los ADMIN de Club Vanta quieren que Staff haga algo mas (por ejemplo cobrar), es un cambio de un interruptor despues del PR 5, no del diseno.
- Si `feat/web-push` se mergea antes, el PR 1 mueve sus funciones de destinatarios y elegibilidad a `org_roles.py` (ver 7.3).
- El rollback a antes del PR 1 necesita un `downgrade` a mano antes del redeploy (ver 11). Es el costo de no mantener la columna `role` al dia en paralelo.
