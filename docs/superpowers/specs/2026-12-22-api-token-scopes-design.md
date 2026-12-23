# API tokens con permisos por recurso, al estilo Cloudflare

Fecha: 2026-12-22. Estado: diseno, sin implementar.
Repos: `alter-tracker-backend` (este) y `velvet`.
Relacionado: `docs/superpowers/specs/2026-12-20-org-custom-roles-design.md` (rama de roles, PR #47, borrador). En este documento se lo llama "el spec de roles".
El PR 1 de roles ya esta abierto (backend PR #52, rama `feat/org-roles-catalog`): trae la migracion `0035_org_roles`, el catalogo `OrgPermission` en `app/core/permissions.py` y mueve los helpers de admins de `app/services/org_admins.py` a `app/services/org_roles.py`. Las referencias a esos archivos de este spec valen para `main` en `df7fdf4`; donde el PR #52 las cambia, se dice.

## 1. Objetivo

Hoy una org puede tener varios API tokens (`app/models/models.py:840`), con vencimiento, secreto que se muestra una sola vez, guardado como hash, prefijo `vnt_`, roll con periodo de gracia y gestion solo de ADMIN (`app/routers/api_tokens.py:85` a `:255`).
Ya se parecen a los account API tokens de Cloudflare en todo menos en lo que pueden hacer: hay un solo permiso, `registrations:create` (`app/models/models.py:115-118`), y una sola ruta que lo usa (`app/routers/integrations.py:31-41`).

La idea: un catalogo grande, con lectura y edicion por recurso, que cubra todo lo que una org expone (meetups, invitados, listas, check-in, cobro, solicitudes, estadisticas, vetos, auditoria, clima, sincronizacion con Mazmo, miembros), para que una integracion (una app de puerta, un tablero, un bot, un cron) haga con un token lo que hoy solo se hace con una sesion de Velvet.
Ademas, las restricciones de Cloudflare: filtro de IP, ventana de validez, plantillas y un resumen antes de crear.

Condiciones duras:

- El token del sitio que existe hoy (`registrations:create`) sigue funcionando sin tocar nada: ni el Worker, ni la base, ni el secreto.
- Ningun usuario gana ni pierde acceso por este trabajo.
- Ningun permiso de token sirve para gestionar tokens, miembros ni roles.
- Un token nunca puede tener mas de lo que tiene quien lo crea.

## 2. Como lo hace Cloudflare

Lo que se copia, con su fuente:

| Que | Cloudflare | Aca |
|-----|-----------|-----|
| Dueno del token | Los account API tokens son de la cuenta, no de una persona: "keep working when people leave" (`developers.cloudflare.com/terraform/versioning-with-git/recommended-workflow/`). Son "service principals with their own specific set of permissions" (`/fundamentals/api/get-started/account-owned-tokens/`) | Ya es asi: `OrgApiToken.org_id`, el creador queda en `created_by_id` |
| Politicas | Cada permiso tiene nivel Read o Edit; "Edit allows full control, create, read, update, delete, and list, while read provides viewing rights only" (`/videos/create-api-tokens/`). Hay niveles extra en algunos productos (`run`, `purge`, `revoke`; `/fundamentals/api/how-to/account-owned-token-template/`) | Recurso con Read y Edit; Edit incluye Read. Un nivel extra, Create, para `registrations:create` (4.3) |
| Tope del creador | "Account members may only grant account API tokens permissions which are a subset of their own account permissions" (`/fundamentals/api/get-started/account-owned-tokens/`), y desde 2026-10-01 "limited to the creator's access at creation time" (`/changelog/post/2026-10-01-account-api-token-provisioning/`) | Igual, chequeado al crear y al editar (8.2) |
| Gestion de tokens | Crear account tokens pide Super Administrator o el rol API Token Provisioning; existe el permiso "Account API Tokens Edit" (`/fundamentals/api/how-to/create-via-api/`) | Solo un usuario con sesion. Ningun permiso de token gestiona tokens (8.1): se descarta el equivalente a "Account API Tokens Edit" |
| Filtro de IP | `request.ip` con listas `in` y `not_in` en CIDR; "use `192.168.0.1/32` to specify a single IP address"; sin `in`, cualquier IP; `not_in` exceptua dentro de un rango permitido (`/fundamentals/api/how-to/create-via-api/`, `/fundamentals/api/how-to/restrict-tokens/`) | Igual (9.1) |
| IP y verify | "Client IP address range filtering is not applied to the Verify Token endpoint" (`/fundamentals/api/how-to/restrict-tokens/`) | Igual para `GET /api-tokens/verify` (9.1) |
| Ventana | `not_before` y `expires_on`, timestamps UTC; sin `not_before` vale desde que se crea, sin fin no vence (`/fundamentals/api/how-to/create-via-api/`, `restrict-tokens`) | `not_before` nuevo y `expires_at` (el nombre que ya tenemos, 5.1) |
| Plantillas | "select a template from the available API token templates or select Start from scratch" (`/fundamentals/api/get-started/create-token/`) | Plantillas en codigo, la del sitio entre ellas (4.5) |
| Resumen | "Continue to summary", la pantalla "API Token Summary" para confirmar antes de crear (`/analytics/graphql-api/getting-started/authentication/api-token-auth/`) | Paso de resumen en Velvet (14.3) |
| Secreto | "The token secret is only shown once"; prefijo escaneable `cfat_` (`/fundamentals/api/get-started/account-owned-tokens/`) | Ya es asi (`vnt_`, `app/services/api_tokens.py:1-10`) |
| Limites | 1200 requests cada 5 minutos por token, 429 por el resto de la ventana; 500 account tokens por cuenta (`/fundamentals/api/reference/limits/`). Headers `Ratelimit`, `Ratelimit-Policy` y `Retry-After` (`/changelog/post/2025-09-03-rate-limiting-improvement/`) | Igual en forma, con numeros propios (10) |

Lo que no se copia:

- Recursos dentro de la cuenta (zonas, "Specified AI Gateways"). Aca el recurso es siempre la org del token. Limitar un token a un meetup queda fuera de alcance (16).
- "Bulk Select > Add all Read & Write permissions": no se ofrece "Edit de todo", porque es justo el token que nadie deberia tener. Hay una plantilla de solo lectura (4.5).
- Pestanas JSON y Terraform del resumen.

## 3. Inventario de rutas

Todo sale del codigo de `main` en `df7fdf4`. Las lineas son la del decorador de la ruta.

### 3.1 Dependencias de hoy

| Que | Donde | Que decide |
|-----|-------|------------|
| `get_current_user` | `app/core/deps.py:47` | JWT valido (`oauth2_scheme`, `:43`). Un `vnt_...` no es un JWT: 401 |
| `get_approved_user` | `app/core/deps.py:69` | aprobado y no deshabilitado |
| `get_site_admin` | `app/core/deps.py:86` | rol global SITE_ADMIN |
| `get_org_member` | `app/core/deps.py:98` | fila en `user_organizations`, o SITE_ADMIN |
| `get_org_admin` | `app/core/deps.py:127` | `role == ADMIN` (`:153`), o SITE_ADMIN |
| `is_org_admin`, `can_see_contact` | `app/core/deps.py:162`, `:167` | hoy son lo mismo (`app/services/org_admins.py:31`; con el PR #52, `is_org_admin` en `app/services/org_roles.py:85`) |
| `get_token_principal` | `app/core/deps.py:175` | token valido; registra el uso y hace commit (`app/services/api_tokens.py:91-104`) |
| `require_token_permission` | `app/core/deps.py:201` | el token tiene el permiso |
| `contact_scope` | `app/core/contact.py:31` | depende de `get_approved_user`: con un token responde 401 |
| `_require_contact_access` | `app/routers/guests.py:151` | 403 `contact_admin_only` si se escribe contacto sin `can_see_contact` |
| `stats_scope` | `app/routers/stats.py:66` | periodo y meetup de las estadisticas; declara `get_org_admin` (`:79`) para que el 401 y 403 ganen a su 404 y 422 |

### 3.2 Rutas con `{org_id}` y su permiso de token

Columna "Usuario": lo que pide hoy (miembro, admin, SITE_ADMIN).
Columna "Token": el permiso que la habilita para un token, o "solo usuario".
Columna "Externo": la ruta llama a un servicio de afuera (Mazmo, clima, geocoding) y cuenta en el limite estricto (10.2).

Organizacion y miembros (`app/routers/organizations.py`):

| Ruta | Linea | Usuario | Token | Externo |
|------|-------|---------|-------|---------|
| `GET /organizations/{org_id}` | `:157` | miembro | `organization:read` | |
| `PATCH /organizations/{org_id}` | `:182` | SITE_ADMIN | solo usuario: es de SITE_ADMIN | |
| `GET .../members` | `:227` | admin | `members:read` | |
| `POST`, `PATCH`, `DELETE .../members/{user_id}` | `:256`, `:313`, `:361` | admin | solo usuario: gestion de miembros | |
| `GET .../guests/banned` | `:394` | miembro | `bans:read` | |
| `GET .../guests/{guest_id}/meetups` | `:426` | miembro | `guests:read` | |
| `PATCH .../guests/{guest_id}/ban`, `.../unban` | `:478`, `:552` | admin | `bans:edit` | |
| `GET .../geocode` | `:614` | admin | `meetups:edit` | si |

Invitados (`app/routers/guests.py`, prefijo `/organizations/{org_id}/guests`, `:89`):

| Ruta | Linea | Usuario | Token | Externo |
|------|-------|---------|-------|---------|
| `POST .../mazmo` | `:157` | miembro | `guests:edit` (con `instagram_username`, ademas `contact:edit`) | si |
| `POST .../manual` | `:260` | miembro | `guests:edit` (con `instagram_username`, ademas `contact:edit`) | |
| `GET .../` | `:329` | miembro | `guests:read` | |
| `POST .../refresh-mazmo` | `:362` | miembro | `guests:edit` | si |
| `GET .../{guest_id}` | `:416` | miembro | `guests:read` | |
| `GET .../by-mazmo-handle/{h}` | `:435` | miembro | `guests:read` | |
| `PATCH .../{guest_id}/link-mazmo` | `:469` | miembro | `guests:edit` | si |
| `PATCH .../{guest_id}/unlink-mazmo` | `:594` | miembro | `guests:edit` | |
| `PATCH .../{guest_id}` | `:732` | miembro | `guests:edit` (con phone, Instagram o Telegram, ademas `contact:edit`) | |
| `POST .../{keep_id}/merge` | `:908` | admin | `merges:edit` | |
| `GET .../{guest_id}/displayname-history` | `:991` | miembro | `guests:read` | |

Meetups (`app/routers/meetups.py`):

| Ruta | Linea | Usuario | Token | Externo |
|------|-------|---------|-------|---------|
| `POST .../meetups/` | `:237` | miembro | `meetups:edit` | si |
| `GET .../meetups/` | `:324` | miembro | `meetups:read` | |
| `GET .../meetups/{m}` | `:349` | miembro | `meetups:read` | |
| `POST .../meetups/{m}/sync` | `:368` | miembro | `sync:edit` | si |
| `GET .../meetups/{m}/guests` | `:439` | miembro | `rsvps:read` | |
| `GET .../meetups/{m}/stats` | `:490` | miembro | `meetups:read` | |
| `POST .../guests/{g}/add-walkin` | `:580` | miembro | `rsvps:edit` | |
| `POST .../guests/{g}/checkin` | `:684` | miembro | `rsvps:edit` | |
| `PATCH .../guests/{g}/undo-checkin` | `:800` | miembro | `rsvps:edit` | |
| `PATCH .../guests/{g}/type` | `:888` | admin | `payments:edit` | |
| `PATCH .../guests/{g}/payment`, `.../payment/undo` | `:978`, `:1091` | admin | `payments:edit` | |
| `PATCH .../enable-payment`, `.../disable-payment` | `:1179`, `:1332` | admin | `meetups:edit` | |
| `PATCH .../location` | `:1268` | admin | `meetups:edit` | si (pide el clima al cambiar la ubicacion, `:1315`; cuenta aunque ese cambio no pida clima, se acepta) |
| `PATCH .../finalize`, `.../unfinalize` | `:1392`, `:1454` | admin | `meetups:edit` | |
| `GET .../weather` | `:1510` | miembro | `weather:read` | |
| `POST .../weather/refresh` | `:1563` | admin | `weather:edit` | si |

Solicitudes (`app/routers/registration_requests.py`, prefijo `/organizations/{org_id}/meetups/{meetup_id:uuid}/registration-requests`, `:46-50`):

| Ruta | Linea | Usuario | Token | Externo |
|------|-------|---------|-------|---------|
| `GET ...` | `:104` | miembro | `registrations:read` | |
| `POST .../{id}/approve`, `reject`, `contacted` | `:132`, `:178`, `:210` | admin | `registrations:edit` | |

Auditoria (`app/routers/events.py`):

| Ruta | Linea | Usuario | Token | Externo |
|------|-------|---------|-------|---------|
| `GET .../events/` | `:201` | admin | `events:read` | |
| `GET .../events/meetups/{m}` | `:247` | miembro | `events:read` | |
| `GET .../events/guests/{g}` | `:297` | miembro (sin admin, solo BAN y UNBAN, `:327`) | `events:read` (todos los tipos) | |
| `GET .../events/staff/{id}` | `:353` | miembro (sin admin, solo los propios, `:393`) | `events:read` (cualquier miembro de la org; con un token, un usuario que no es miembro da 404 igual que uno inexistente, para no enumerar usuarios de otras orgs con `session.get(User, staff_id)`, `:382`. Un ex miembro o un SITE_ADMIN no miembro con eventos en la org tambien da 404 a un token: se acepta) | |

Estadisticas (`app/routers/stats.py`): las 8 rutas `GET .../stats/*` (`:103`, `:118`, `:133`, `:148`, `:163`, `:178`, `:193`, `:208`), hoy admin, piden `stats:read`.

Tokens (`app/routers/api_tokens.py`): `POST`, `GET`, `POST .../roll`, `PATCH`, `DELETE` (`:85`, `:124`, `:146`, `:192`, `:229`) son **solo usuario**: ningun token gestiona tokens (8.1). La ruta nueva `GET .../api-tokens/catalog` (13.1) tambien.

### 3.3 Rutas sin `{org_id}`

| Ruta | Donde | Token |
|------|-------|-------|
| `POST /integrations/registrations` | `app/routers/integrations.py:31` | `registrations:create`, sin cambios |
| `GET /api-tokens/verify` | `app/routers/api_tokens.py:258` | cualquier token valido; suma la ventana (9.2) y un cupo propio `verify` (9.3), no el filtro de IP (9.1) ni el cupo `general` |
| `/auth/*` | `app/routers/auth.py:49` a `:217` | solo usuario: es la sesion |
| `GET /users/` | `app/routers/users.py:20` | solo usuario: lista usuarios del sitio, no de una org |
| `/push/*` | `app/routers/push.py:44`, `:64`, `:96` | solo usuario: una suscripcion es de una persona |
| `/staff/*`, `POST` y `GET /organizations/` | `app/routers/staff.py:62` a `:248`, `app/routers/organizations.py:100`, `:139` | solo usuario: SITE_ADMIN |
| `/public/alters`, `/`, `/ping`, `/health` | `app/routers/public.py:51`, `app/routers/meta.py:12-33`, `HEAD /health` en `:67` | sin auth |

No hay rutas bajo `/meetups/...` sin el prefijo de la org: todo lo de meetups vive bajo `/organizations/{org_id}/meetups/...`.

### 3.4 Columnas que hoy solo aceptan un usuario

Una escritura hecha por un token no tiene `User`. Estas columnas guardan quien hizo algo y hoy son un FK a `users.id`:

| Columna | Donde se escribe | Donde se lee |
|---------|------------------|--------------|
| `meetup_rsvps.checked_in_by_id` (`app/models/models.py:528`) | `app/routers/meetups.py:756` | `CheckInResponse.checked_in_by` (`app/schemas/guests.py:185`, no nullable), `app/services/stats/operations.py:217-220` (check-ins por persona) |
| `meetup_rsvps.paid_by_id` (`:534`) | `app/routers/meetups.py:1045` | `PaymentResponse.paid_by` (`app/schemas/guests.py:193`, no nullable); la fusion lo copia (`app/services/guest_merge.py:197`); el upsert de sync no lo pisa (`app/services/sync.py:317-326`) |
| `organization_bans.banned_by_id` (`:683`) | `app/routers/organizations.py:520` | `app/routers/organizations.py:414`, `:674-675` |
| `registration_requests.decided_by_id` (`:923`) | `app/services/registrations.py:317` | `app/routers/registration_requests.py:68-69`, `app/services/registrations.py:496` |
| `registration_requests.contacted_by_id` (`:926`) | `app/services/registrations.py:474` | `app/routers/registration_requests.py:71` |
| `guest_displayname_history.actor_id` (`:723`) | `app/routers/guests.py:223`, `:301`, `:549`, `:823`, `app/services/registrations.py:364` | `GuestDisplaynameHistoryPublic.actor` (`app/schemas/guests.py:310-314`: "actor is None for SYNC and BACKFILL entries") |

`event_log` ya resolvio esto: `actor_id` nullable y `actor_token_id` con FK compuesto a `api_tokens (id, org_id)` (`app/models/models.py:952-990`), expuesto como `actor_token` (`app/schemas/events.py:95-107`, `app/routers/events.py:164-181`).
Este diseno usa el mismo patron en las cinco columnas (5.3).

## 4. Catalogo de permisos de token

### 4.1 Formato

Las claves siguen `recurso:nivel`, el formato de `ApiTokenPermission` y del spec de roles.
El nivel es `read` o `edit`, y un nivel extra, `create`, solo para `registrations:create`.
El enum sigue llamandose `ApiTokenPermission` (`app/models/models.py:115`) y suma valores: asi el schema de `openapi.json` mantiene su nombre y Velvet no renombra tipos.
Se muda a `app/core/token_permissions.py` junto con su metadata (`TOKEN_PERMISSIONS: dict[ApiTokenPermission, TokenPermissionSpec]`); `app/models/models.py` lo reexporta para no tocar los imports de hoy.

`TokenPermissionSpec` tiene: `resource: TokenResource` (un `StrEnum`), `level: TokenLevel` (`read`, `edit`, `create`), `requires: frozenset[ApiTokenPermission]` y `creator_needs: frozenset[OrgPermission]` (8.2), con `OrgPermission` importado de `app/core/permissions.py` (PR 1 de roles, #52). `app/core/token_permissions.py` vive al lado de ese modulo y sigue su forma (`PERMISSIONS: dict[OrgPermission, PermissionSpec]`). Si este trabajo se mergea antes que #52, `creator_needs` no existe todavia y el tope del creador es "ADMIN de la org o SITE_ADMIN" (7.3); #52 lo suma.
Los textos para humanos viven en Velvet, como en el spec de roles.

### 4.2 Recursos

| Recurso | `:read` permite | `:edit` permite | `requires` de `:edit` |
|---------|-----------------|-----------------|-----------------------|
| `organization` | `GET /organizations/{org_id}` | (no existe: editar la org es de SITE_ADMIN) | |
| `meetups` | listar y ver meetups, `GET meetups/{m}/stats` | crear (importa de Mazmo), finalizar y reabrir, habilitar y deshabilitar cobro, ubicacion, `geocode` | |
| `rsvps` | la lista del meetup (`GET meetups/{m}/guests`) | check-in, deshacer check-in, walk-in | |
| `payments` | (no existe: el pago se ve en `rsvps:read`) | marcar y deshacer pago, cambiar el tipo de invitado | `rsvps:read` |
| `guests` | listar, ver, buscar por handle, historial de nombres, meetups de un invitado | crear (Mazmo o manual), editar, vincular y desvincular Mazmo, refrescar desde Mazmo | |
| `merges` | (no existe) | fusionar invitados | `guests:edit`, `contact:edit` |
| `contact` | ver phone, Instagram y Telegram en las respuestas, y los `reason` de eventos sin redactar | escribir phone, Instagram y Telegram (en las rutas de `guests:edit`) | `guests:edit` |
| `bans` | la lista de vetados | vetar y desvetar | |
| `registrations` | listar las solicitudes de un meetup (contacto redactado sin `contact:read`) | aprobar, rechazar, marcar contactado | `contact:edit` |
| `events` | las cuatro rutas de auditoria, con todos los eventos | (no existe: la auditoria no se edita) | |
| `stats` | las 8 rutas de estadisticas | (no existe) | |
| `weather` | `GET meetups/{m}/weather` | `POST meetups/{m}/weather/refresh` | |
| `sync` | (no existe) | `POST meetups/{m}/sync` | |
| `members` | `GET members` | (no existe: gestionar miembros es solo de usuarios) | |

Y `registrations:create`: `POST /integrations/registrations`. Es independiente de `registrations:read` y `registrations:edit`: el formulario del sitio no lee ni revisa solicitudes, y quien las revisa no las crea. Ademas es exclusivo: combinado con cualquier otra clave da 422 al crear o editar (test guardian). Si no, un token con `registrations:create` y `registrations:read` podria mandar una solicitud con cualquier telefono y leer en sus `signals` (`guest_id`, `guest_banned`, `already_rsvped`, `app/schemas/registrations.py:49-77`) a que invitado pertenece, sin `contact:read`.

Son 22 claves: `organization:read`, `meetups:read`, `meetups:edit`, `rsvps:read`, `rsvps:edit`, `payments:edit`, `guests:read`, `guests:edit`, `merges:edit`, `contact:read`, `contact:edit`, `bans:read`, `bans:edit`, `registrations:read`, `registrations:edit`, `registrations:create`, `events:read`, `stats:read`, `weather:read`, `weather:edit`, `sync:edit`, `members:read`.

### 4.3 Reglas del catalogo

- **Edit incluye Read** del mismo recurso. Se guarda solo lo que se pide, normalizado: si llegan `guests:read` y `guests:edit`, se guarda `guests:edit`. Los permisos efectivos se calculan al leer (`effective_permissions(stored)`, en `app/core/token_permissions.py`): lo guardado, mas el `:read` de cada `:edit` que tenga lectura. `create` no incluye nada.
- **`requires`**: un token con `payments:edit` sin `rsvps:read` (o sin `rsvps:edit`, que lo incluye), con `merges:edit` sin `guests:edit` y `contact:edit`, con `contact:edit` sin `guests:edit`, o con `registrations:edit` sin `contact:edit`, da 422 al crear o editar. Las razones son las del spec de roles (seccion 3.2): cambiar el tipo exime del cobro; una fusion copia telefono, Instagram y Telegram (`app/services/guest_merge.py`). Aprobar una solicitud escribe contacto: crea un invitado con el telefono de la solicitud y reemplaza el Telegram de un invitado existente, con `GUEST_TELEGRAM_CHANGED` (docstring en `app/services/registrations.py:324-336`, escritura del Telegram en `:384-395`). Por eso `registrations:edit` pide `contact:edit` (que a su vez pide `guests:edit`) y no solo `contact:read`: asi se cumple que solo `contact:edit` escribe contacto (8.2). Los `requires` se evaluan sobre los permisos efectivos.
- **Al leer tambien**: igual que `resolve_permissions` del spec de roles, `effective_permissions` descarta claves desconocidas (rollback de codigo con datos nuevos) y las que no cumplen sus `requires`, con un warning en el log una vez por token y ventana de 5 minutos (no en cada request: un token roto llamando 1200 veces llenaria el log). El descarte se repite hasta que no cambia nada (punto fijo): en una sola pasada en el orden del catalogo, una fila `{merges:edit, contact:edit}` conservaria `merges:edit` (chequeado mientras `contact:edit` seguia) y despues descartaria `contact:edit` por faltarle `guests:edit`, y el token podria fusionar sin `contact:edit`. Con el catalogo de hoy esa fila ya se descarta en una pasada (`merges:edit` pide `guests:edit` directo), asi que el test del punto fijo usa un catalogo falso donde X va antes que Y, X pide Y, y a Y le falta lo suyo: una implementacion de una sola pasada tiene que fallarlo. **Orden del calculo**: el punto fijo corre sobre las claves guardadas, no sobre las efectivas. En cada vuelta, una clave guardada sobrevive si sus `requires` se cumplen con las guardadas que siguen vivas mas los `:read` que esas implican; recien al final se suman los `:read` de las sobrevivientes. Si se sumaran antes, una fila `{contact:edit}` sin `guests:edit` perderia `contact:edit` pero conservaria el `contact:read` implicado (que no pide nada), y el token seguiria viendo telefonos; lo mismo con `{merges:edit, contact:edit}`. Test: una fila guardada `{contact:edit}` sola da un conjunto efectivo vacio, y ese token ve `phone: null`. Asi una fila mal escrita no da acceso, y una respuesta tipada `list[ApiTokenPermission]` no falla con una clave vieja.
- **Ninguna clave gestiona tokens, miembros ni roles**, y no se puede agregar una: un test guardian lo prueba (15.1).
- **Claves compartidas con el catalogo de roles**: `guests:edit` existe en los dos. Tiene que significar lo mismo: en el spec de roles (3.2) son `guests/mazmo`, `guests/manual`, link y unlink de Mazmo, `PATCH guests/{id}` y `refresh-mazmo`, y en este catalogo tambien. El test guardian compara las dos columnas de la tabla de rutas (6.5) para cada clave que este en los dos enums.

### 4.4 Por que estas lineas

- `refresh-mazmo` va en `guests:edit` y no en `sync:edit` para que `guests:edit` sea igual al del spec de roles (4.3). `sync:edit` queda para traer la lista de un meetup.
- Crear un meetup va en `meetups:edit` y no en `sync:edit`: crea un recurso, aunque lo traiga de Mazmo.
- `geocode` va en `meetups:edit`: solo sirve para poner la ubicacion, que es `meetups:edit`.
- `GET meetups/{m}/stats` va en `meetups:read`: hoy lo ve cualquier miembro, a diferencia de `stats/*`.
- `merges` es un recurso aparte (y no parte de `guests:edit`) para que el tope del creador sea uno a uno con `guests:merge` del spec de roles (8.2).
- El contacto es un recurso aparte, con Read y Edit separados. En el spec de roles es un solo permiso (`guests:contact`, ver y editar), porque hoy es una sola regla. Para un token, ver sin poder escribir es lo comun (un tablero), y Read/Edit es el modelo del catalogo.

### 4.5 Plantillas

En codigo (`TOKEN_TEMPLATES` en `app/core/token_permissions.py`), con una clave estable y la lista de permisos. Velvet pone nombre y descripcion. Una plantilla solo llena el formulario: el usuario puede cambiar todo antes del resumen, como en Cloudflare.

| Clave | Para que | Permisos | Restricciones sugeridas |
|-------|----------|----------|-------------------------|
| `website_registrations` | el formulario del sitio (el token de hoy, "Crear solicitudes") | `registrations:create` | sin IP: un Worker no tiene IP propia. En una subrequest de la misma zona `CF-Connecting-IP` es la IP del visitante (y el Worker la puede cambiar con `x-real-ip`); entre zonas es una IP fija compartida por todos los Workers, `2a06:98c0:3600::103` (`/fundamentals/reference/http-headers/#cf-connecting-ip-in-worker-subrequests`). Ponerla en `in` dejaria pasar a cualquier Worker de Cloudflare: Velvet lo avisa junto al campo de IP |
| `door_app` | una app de puerta | `meetups:read`, `rsvps:edit`, `guests:read`, `bans:read` | vence en 90 dias |
| `cashier` | cobro en la puerta | `meetups:read`, `payments:edit`, `rsvps:read` | vence en 90 dias |
| `read_only` | tablero o exportacion | todos los `:read` menos `contact:read` y `members:read` | |
| `analytics` | BI | `stats:read`, `meetups:read`, `weather:read` | |
| `audit_export` | llevar la auditoria a otro lado | `events:read` | IP fija sugerida |
| `mazmo_sync_cron` | un cron que sincroniza | `meetups:read`, `sync:edit` | IP fija sugerida |
| `registrations_bot` | un bot que revisa solicitudes | `registrations:edit`, `contact:edit`, `guests:edit` | vence en 30 dias |

Las restricciones sugeridas son texto de Velvet, no datos del backend.
Un test (15.1) valida que cada plantilla cumpla `requires` y no tenga claves repetidas.

## 5. Modelo de datos

### 5.1 `api_tokens`

Columnas nuevas en `OrgApiToken` (`app/models/models.py:840`):

```python
not_before: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
ip_in: list[str] = Field(default_factory=list, sa_column=Column(ARRAY(String(49)), nullable=False, server_default="{}"))
ip_not_in: list[str] = Field(default_factory=list, sa_column=Column(ARRAY(String(49)), nullable=False, server_default="{}"))
```

- `expires_at` se queda con ese nombre (no se renombra a `expires_on` de Cloudflare): ya esta en la API, en Velvet y en los tokens que existen.
- Las IP se guardan como texto CIDR normalizado (`str(ipaddress.ip_network(value, strict=True))`), no como `CIDR[]` de Postgres: el chequeo es en Python (9.1), las listas son cortas, y un `ARRAY(String)` sigue el precedente de `permissions`. 49 caracteres alcanza para un IPv6 con prefijo.
- `server_default="{}"` va en el modelo y en la migracion: la base de tests sale de `create_all` (trap de `CLAUDE.md`).
- `permissions` no cambia de tipo. Sus valores pasan a ser los del catalogo nuevo, normalizados (4.3) y en el orden del catalogo.

### 5.2 Limites

- Hasta 20 entradas en `ip_in` y 20 en `ip_not_in`.
- Hasta 50 tokens no borrados por org (409 en el 51). Cloudflare permite 500 por cuenta; aca la lista de Velvet no pagina.

### 5.3 Quien hizo algo, cuando fue un token

Cada columna de 3.4 suma una hermana `*_token_id`, nullable, con FK compuesto a `api_tokens (id, org_id)` como `fk_event_log_actor_token_org` (`app/models/models.py:960-964`):

| Tabla | Columna nueva | FK |
|-------|---------------|----|
| `meetup_rsvps` | `checked_in_by_token_id`, `paid_by_token_id` | `fk_meetup_rsvps_checkin_token_org`, `fk_meetup_rsvps_paid_token_org` |
| `organization_bans` | `banned_by_token_id` | `fk_organization_bans_token_org` |
| `registration_requests` | `decided_by_token_id`, `contacted_by_token_id` | `fk_registration_requests_decided_token_org`, `fk_registration_requests_contacted_token_org` |
| `guest_displayname_history` | `actor_token_id` | `fk_guest_displayname_history_actor_token`, simple a `api_tokens.id`: la tabla no tiene `org_id` (`app/models/models.py:718-724`); el guest ya ata la fila a su org. Que el token sea de la org del guest lo garantiza el helper (el `ActorRef` sale del `OrgActor` de la ruta), con un test |

- Las tres primeras tablas ya tienen `org_id`. Postgres no chequea un FK compuesto si una de sus columnas es nula (MATCH SIMPLE), asi que las filas de hoy no cambian.
- Sin `ON DELETE`: los tokens se borran de forma logica (`app/routers/api_tokens.py:241-244`).
- Como mucho una de las dos esta llena (`user` o `token`): se escribe con el helper de 6.4 y, ademas, un `CHECK (num_nonnulls(<x>_id, <x>_token_id) <= 1)` por par, en el modelo y en una migracion (la base de tests sale de `create_all`). Los `CHECK` no van en la migracion del PR A sino en una chica del PR que primero escribe cada par (B para `organization_bans`, C para `meetup_rsvps`, `registration_requests` y `guest_displayname_history`), por el rollback (17). Cada `CHECK` entra al modelo en el mismo PR que su migracion, no antes: si entrara al modelo en el PR A, la base de tests (`create_all`) tendria un `CHECK` que produccion no tiene. Las filas viejas con las dos nulas lo cumplen. En `guest_displayname_history` el par es `actor_id` y `actor_token_id`.
- Las relaciones nuevas son `viewonly`, con `primaryjoin` y `foreign_keys` explicitos, como `EventLog.actor_token` (`app/models/models.py:983-989`): el FK compuesto incluye `org_id`, que ya escriben otras relaciones. Sin eso falla `tests/test_guest_org_integrity.py`, que no admite warnings de mappers.
- Donde hoy se trata `paid_by_id` o `checked_in_by_id` como campo protegido, la hermana tambien. El upsert de sync no los pisa porque su `ON CONFLICT DO UPDATE` solo escribe `rsvp_time`, `cancelled_rsvp` y `source`: esa lista es la que protege, y no se le suma nada. La lista de exclusion de `model_dump` (`app/services/sync.py:317-326`) es para las filas nuevas, que nunca traen actor; las columnas nuevas se suman ahi para que un insert nunca las mande. Ademas: la copia de la fusion (`app/services/guest_merge.py:197`, `paid_by_token_id` junto con `paid_by_id`), el deshacer check-in (`app/routers/meetups.py:856`) y el deshacer pago (`app/routers/meetups.py:1147`), que ponen las dos en `None`. La regla 2 de `CLAUDE.md` ("el upsert NUNCA sobrescribe...") suma las columnas nuevas.

### 5.4 Contador de limite

```python
class ApiTokenRateWindow(SQLModel, table=True):
    __tablename__ = "api_token_rate_windows"
    token_id: uuid.UUID = Field(foreign_key="api_tokens.id", primary_key=True)
    bucket: str = Field(max_length=16, primary_key=True)  # "general" o "external"
    window_start: datetime = Field(sa_column=Column(DateTime(timezone=True), primary_key=True))
    count: int
```

Ver 10.

### 5.5 Migracion

Una sola, `0036_api_token_scopes.py`, con `down_revision = "0035"` (la revision de `0035_org_roles.py`, PR #52 de roles). Si este PR se mergeara antes que #52, toma `0035` y #52 pasa a `0036`: el segundo en mergearse ajusta numero, `down_revision` y su `tests/test_migration_00NN.py`. Los `CHECK` de 5.3 van en migraciones chicas posteriores (`0037` y siguientes, una por PR B y C).
Agrega las columnas de 5.1 con su default, las de 5.3 con sus FK, y la tabla de 5.4.
No toca datos: el token de hoy tiene `permissions = {registrations:create}`, que sigue siendo una clave valida, y las columnas nuevas quedan en `NULL` o `{}`, que significa "sin restriccion".
`downgrade()` borra la tabla, los FK y las columnas en orden inverso. Dos cosas se perderian sin aviso: un token con claves nuevas deja esas claves en el array, y el codigo viejo valida `list[ApiTokenPermission]` al serializar (`app/schemas/api_tokens.py:42`) y daria 500 en `GET api-tokens`; y borrar `not_before`, `ip_in` e `ip_not_in` deja sin restriccion a un token que la tenia. Por eso `downgrade()` primero falla con un mensaje si algun token no borrado tiene una clave distinta de `registrations:create`, un `not_before`, un filtro de IP, o si alguna columna `*_token_id` de 5.3 tiene datos (borrarlas perderia quien hizo esas acciones, que quedan en `event_log.actor_token_id` igual). Borrar tokens no limpia esas columnas: una vez que un token escribio, el downgrade del PR A queda bloqueado salvo que se acepte perder esa atribucion con un script de `scripts/` que las pone en `NULL` (loguea cuantas filas). Sin el `downgrade` hecho con la imagen nueva, la imagen vieja no arranca: su servicio `migrate` no conoce la revision `0036` y `app` depende de que `migrate` termine bien (`docker-compose.yml`, `depends_on: service_completed_successfully`). El runbook lo dice y dice como borrarlos antes (deshabilitar no alcanza: un token deshabilitado sigue en `GET api-tokens`, `app/routers/api_tokens.py:137-139`, y el codigo viejo daria 500 al serializarlo).

## 6. Una dependencia para usuario o token

### 6.1 Que se decide primero

Las dos credenciales llegan en `Authorization: Bearer ...`.
Un secreto de token empieza con `vnt_` (`app/services/api_tokens.py:23`) y un JWT nunca (empieza con `eyJ`).
Esa es la unica bifurcacion.

### 6.2 Piezas

En `app/core/deps.py`:

```python
oauth2_scheme_optional = OAuth2PasswordBearer(tokenUrl="/auth/token", auto_error=False)
# api_token_scheme ya existe con auto_error=False (app/core/deps.py:44)


@dataclass(frozen=True)
class RequestPrincipal:
    """Who is calling: a user (JWT) or an API token. Exactly one is set."""
    user: User | None
    token: TokenPrincipal | None


def get_request_principal(
    request: Request,
    jwt: str | None = Depends(oauth2_scheme_optional),
    bearer: HTTPAuthorizationCredentials | None = Depends(api_token_scheme),
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
    now: datetime = Depends(get_now),
) -> RequestPrincipal:
    """A vnt_ secret goes the token way (9, 10); anything else the JWT way (same 401 and 403 as today)."""


@dataclass(frozen=True)
class OrgActor:
    """Who acts on org_id in this request, already checked against the route's rule."""
    org_id: uuid.UUID
    user: User | None
    token: TokenPrincipal | None

    def actor_ref(self) -> ActorRef: ...      # for services and EventLog (6.4)
    def log_fields(self, user_key: Literal["staff", "admin"]) -> dict[str, str]: ...  # for structlog (12)


def require_org_access(
    user: UserRule,
    token: ApiTokenPermission,
    *,
    external: int = 0,  # weight in the external bucket; 0 = not external
) -> OrgAccessDependency:
    """Dependency factory: the actor, if a user meets `user` or a token has `token` in org_id. 403 otherwise."""
```

- `OrgAccessDependency` es una clase chica con `async def __call__(self, actor: OrgActor) -> OrgActor` y un atributo `check` con la funcion sync. El `Depends(check)` tiene que ser por instancia, asi que `__init__` pone `self.__signature__` con un `inspect.Parameter("actor", ..., default=Depends(check))` (FastAPI lee la firma con `inspect.signature`, que usa `__signature__`). Si `__call__` llamara `self.check` a mano, `app.dependency_overrides[const.check]` no se aplicaria. Asi `basedpyright` strict no se queja de un atributo puesto en una funcion (`reportFunctionMemberAccess`), y el test por permiso usa `app.dependency_overrides[const.check]`.
- `UserRule` es hoy `MEMBER` o `ADMIN` (lo mismo que `get_org_member` y `get_org_admin`, con el bypass de SITE_ADMIN). Cuando llegan los roles, pasa a `OrgPermission | None` (7.3).
- La rama usuario no puede declarar `Depends(get_org_member)` ni `Depends(get_org_access)`: FastAPI resuelve toda dependencia declarada, y esas cuelgan de `oauth2_scheme` con `auto_error=True`, asi que un request con token daria 401 antes de llegar a la rama. La rama usuario llama funciones planas con la sesion: antes de roles, un helper `_org_membership(session, user, org_id)` (con el PR #52 compara `membership.role_row.system_key` y no `membership.role`) que comparten `get_org_member`, `get_org_admin` y `require_org_access`; con roles, `resolve_org_access(session, user, org_id) -> OrgAccess` (7.3).
- Sin header, la rama JWT responde como hoy el `oauth2_scheme` con `auto_error=True`: 401 `{"detail": "Not authenticated"}` con `WWW-Authenticate: Bearer`, no el "Could not validate credentials" de un JWT invalido. El recorrido de equivalencia (15.1) lo compara.
- `token` no es opcional: una ruta solo usuario no usa `require_org_access`. Una ruta solo usuario sigue con `get_org_admin` o `get_site_admin` (desde el PR 2 de roles, `require_org_permission(...)` o `get_org_access`, todas solo JWT), y un token recibe el 401 de hoy (`get_current_user`). Asi su OpenAPI sigue mostrando solo `OAuth2PasswordBearer`.
- Las dos ramas devuelven los mismos status que hoy para un usuario: 401 sin header o JWT invalido, 403 sin aprobar o deshabilitado (`app/core/deps.py:73-82`), 403 sin membresia. El texto de los detail se reusa: la logica de `get_current_user` y `get_approved_user` se mueve a dos helpers privados (`_user_from_jwt`, `_check_approved`) que llaman las dos cadenas, asi no se duplica.
- Token de otra org: 403 `"Cannot use this API token here: it belongs to another organization. Use a token created in organization <org_id>."` No dice cual es la org del token.
- Token sin el permiso: 403 con el patron de `CLAUDE.md`: `"Cannot call '<summary>': this API token lacks the '<permiso>' permission. Ask an organization admin to edit the token in the organization's API tokens settings."`. Como una constante sirve a varias rutas, el mensaje cita el `summary` de la ruta, leido en runtime de `request.scope["route"].summary` (todas las rutas tienen `summary`, regla de `CLAUDE.md`), tal cual, entre comillas: muchos `summary` son frases nominales ("Weather of a meetup (org member)", los de stats) y no encajan despues de "Cannot". La tabla de 6.5 no tiene columna de accion: `Cannot call 'List a meetup's registration requests, with signals': ...`.
- FastAPI cachea `get_request_principal` por request, asi que `contact_scope`, `require_org_access` y `stats_scope` comparten una sola autenticacion y un solo registro de uso.
- `require_org_access(...)` crea una funcion por combinacion. Se construyen una vez al importar (constantes, por ejemplo `GUESTS_READ = require_org_access(UserRule.MEMBER, ApiTokenPermission.GUESTS_READ)`), como pide el spec de roles para `require_org_permission` (5.2), para que el cache y el `openapi.json` sean estables.

### 6.3 `contact_scope` y `stats_scope`

`contact_scope` (`app/core/contact.py:31`) es dependencia de router en `guests`, `meetups`, `events` y `registration_requests`, y de ruta en `organizations`.
Hoy depende de `get_approved_user`, asi que con un token cortaria todo con 401 antes de llegar a la ruta.
Pasa a depender de `get_request_principal`:

```python
async def contact_scope(org_id: uuid.UUID, principal: RequestPrincipal = Depends(get_request_principal),
                        session: Session = Depends(get_session)) -> None:
    CONTACT_VISIBLE.set(can_see_contact(principal, org_id, session))
```

- `can_see_contact(principal: RequestPrincipal, org_id, session)` es la unica firma (con roles, `session` se cambia por el `OrgAccess | None` de `get_org_access_for`, 7.3) y sigue siendo el unico lugar que decide: usuario, `is_org_admin` como hoy; token, `principal.token.org_id == org_id` y `contact:read` en sus permisos efectivos. Deny by default: un token sin `contact:read` ve `null`, igual que un STAFF.
- `contact_scope` es async (por el `ContextVar`, `app/core/contact.py:39-40`) y su `is_org_admin` consulta la base en el event loop, como hoy. Se acepta en v1 (una consulta por PK); con roles lo reemplaza `get_org_access_for`, sync y cacheada (7.3), y `contact_scope` solo lee su resultado.
- `contact_scope` no chequea membresia ni org: si el token es de otra org, ve sin contacto, y el 403 lo da `require_org_access`.
- Las rutas solo usuario que hoy tienen `contact_scope` (`PATCH /organizations/{org_id}` y `POST`, `PATCH`, `DELETE members`, `app/routers/organizations.py:184`, `:258`, `:315`, `:363`) pasan a `contact_scope_user`. Antes de roles es la version de hoy, con `get_approved_user`, que arma un `RequestPrincipal(user=..., token=None)` para llamar a `can_see_contact` con su firma nueva, y el recorrido de equivalencia no ve cambios. Despues del PR 2 de roles se arma sobre `get_org_access` (7.3), y un no miembro en `PATCH /organizations/{org_id}` recibe el 403 de membresia en vez de "Site admin privileges required.", como ya acepta 5.3 del spec de roles. Si no, su OpenAPI mostraria tambien el esquema de token.
- `_require_contact_access` (`app/routers/guests.py:151`) recibe el `OrgActor`: usuario, `can_see_contact`; token, `contact:edit`. Como `can_see_contact` cambia de firma en el PR B, ese PR adapta tambien las llamadas a `_require_contact_access` (`app/routers/guests.py:192`, `:285`, `:785`) (con un `RequestPrincipal` armado del usuario), aunque el router `guests` pase recien en D. El detail `contact_admin_only` no cambia (Velvet lo usa).
- `stats_scope` (`app/routers/stats.py:66`) cambia su `_admin: User = Depends(get_org_admin)` (`:79`) por la constante `STATS_READ`, y cada una de las 8 rutas cambia tambien su propio `_admin` (`:113`, `:128`, `:143`, `:158`, `:173`, `:188`, `:203`, `:228`) por la misma constante, para que el 401 y 403 sigan ganando a su 404 y 422 tambien con un token.

### 6.4 Rutas y services

- Cada ruta de la tabla 3.2 cambia `staff: User = Depends(get_org_member)` (o `get_org_admin`) por `actor: OrgActor = Depends(CONSTANTE)`.
- `app/services/actors.py` (sin FastAPI) define `ActorRef(user_id: int | None, token_id: uuid.UUID | None)`, que lanza `ValueError` en `__post_init__` si no hay exactamente uno (se arma solo desde `OrgActor.actor_ref()`), con `event_fields()` (`{"actor_id": ..., "actor_token_id": ...}`) y `row_fields(prefix)` (`{f"{prefix}_id": ..., f"{prefix}_token_id": ...}`, por ejemplo `checked_in_by`).
- Cada `EventLog(actor_id=staff.id, ...)` de esas rutas (hoy 45 construcciones en `app/`, la mayoria en los routers de 3.2) pasa a `EventLog(**actor.actor_ref().event_fields(), ...)`. Las de sync con `actor_id=None` (`app/services/sync.py:510-513`) no cambian.
- Los services que reciben `actor_id: int` (`approve_request`, `reject_request`, `mark_contacted`, `app/routers/registration_requests.py:161`, `:194`, `:232`) pasan a recibir `actor: ActorRef` y escriben las dos columnas.
- Los `assert admin.id is not None` de esas rutas se van: `ActorRef` ya lleva un `int | None`.
- Otros lectores de actores: `_ban_list` (`app/services/stats/operations.py:276-292`) hace outer join solo por `EventLog.actor_id`; suma `actor_token_id` y el nombre del token en `BanRow` y en `BanRowPublic` (`app/schemas/stats.py:521`); Velvet los muestra en la pestania de operaciones. Los filtros de `app/routers/events.py:327` y `:393` llaman `is_org_admin(current_user, ...)`: con un token pasan a "todos los tipos" y "cualquier usuario" (3.2), sin llamar `is_org_admin` (no hay usuario).
- Las respuestas que arman el actor a mano necesitan cargar tambien los tokens: `request_users` (`app/services/registrations.py:494`) suma un `request_tokens` para `decided_by_token` y `contacted_by_token` (`app/routers/registration_requests.py:68-71`), `GET guests/banned` suma un `selectinload` de la relacion `banned_by_token` (`app/routers/organizations.py:414`) y `_to_banned_guest_public` la usa (`:663`, `:674-675`). Sin eso salen siempre `null`.
- Respuestas: `CheckInResponse.checked_in_by` y `PaymentResponse.paid_by` (`app/schemas/guests.py:185`, `:193`) pasan a `CheckedInByPublic | None` y suman `checked_in_by_token` y `paid_by_token: EventActorTokenPublic | None` (el schema que ya usan los eventos). `GuestDisplaynameHistoryPublic` suma `actor_token`, y su docstring pasa a "actor and actor_token are None for SYNC and BACKFILL entries". Igual en `banned_by` (`app/schemas/guests.py:283-285`) y `decided_by` y `contacted_by` (`app/schemas/registrations.py:91-94`). Sin defaults (leccion de reviews).
- Estadisticas de operacion: `_staff` (`app/services/stats/operations.py:211-226`) agrupa por `checked_in_by_id`. Suma `checked_in_by_token_id` al `group_by` con un outer join a `api_tokens` por el nombre; `StaffCheckins` y su schema `StaffCheckinsPublic` (`app/schemas/stats.py:500`) suman `token_id` y `token_name`, y la clave de orden (`app/services/stats/operations.py:226`) pasa a personas, tokens y "sin registro". Velvet muestra la fila del token en la pestania de operaciones (14.4). Una fila de token va antes de la fila "sin registro" y despues de las personas. Sin esto, los check-ins de una app de puerta se juntan con los "sin registro".

### 6.5 Tabla de rutas y guardian

`tests/test_route_permissions.py` (el test de 5.3 del spec de roles) es una tabla escrita a mano: ruta, regla de usuario, permiso de token (o `USER_ONLY`) y el peso `external` (0 si no llama afuera, 1, o 5 para `refresh-mazmo` y `sync`, 10.1; `POST meetups/` pesa 1).
Recorre `app.routes` y falla si una ruta con `{org_id}` no esta en la tabla, si su dependencia no coincide, o si el `security` de su operacion en `app.openapi()` no es el esperado: rutas con token, `[{"OAuth2PasswordBearer": []}, {"ApiToken": []}]` (FastAPI pone una entrada por esquema, y en OpenAPI la lista es un "cualquiera de"); rutas solo usuario, solo `OAuth2PasswordBearer`.
Si este trabajo va antes que el de roles, crea el test con la columna de token y la regla de usuario de hoy; el spec de roles suma su columna.

## 7. Relacion con el spec de roles

### 7.1 Un catalogo o dos

**Dos catalogos, con un puente.** Se mantiene lo que dice el spec de roles en 7.2 (catalogos separados) y se cambia lo que deja fuera de alcance (el tope del creador).

- Un rol describe a una persona en la puerta: lecturas fijas de miembro y acciones (`door:checkin`, `meetups:manage`). Un token describe a una integracion: lecturas y ediciones por recurso, cada una apagable, como Cloudflare. Usar las claves de roles para tokens obliga a un token a tener todas las lecturas de miembro, que es justo lo que un token chico (`registrations:create`, `events:read`) no tiene que tener.
- Usar las claves de tokens para roles cambia el modelo del spec de roles (lecturas configurables, que su seccion 12 deja fuera a proposito).
- El puente es `creator_needs` (4.1): por cada permiso de token, los `OrgPermission` que necesita quien lo da.
- Las claves que estan en los dos enums significan lo mismo (4.3).

### 7.2 Puente (`creator_needs`)

| Permiso de token | Necesita el creador |
|------------------|---------------------|
| `organization:read`, `meetups:read`, `rsvps:read`, `guests:read`, `bans:read`, `registrations:read`, `weather:read` | nada (base de miembro, 3.1 del spec de roles) |
| `meetups:edit` | `meetups:import` y `meetups:manage` |
| `rsvps:edit` | `door:checkin` |
| `payments:edit` | `payments:manage` y `door:guest_type` |
| `guests:edit` | `guests:edit` |
| `merges:edit` | `guests:merge` |
| `contact:read`, `contact:edit` | `guests:contact` |
| `bans:edit` | `guests:ban` |
| `registrations:edit` | `registrations:review` |
| `registrations:create` | nada mas que `api_tokens:manage` (no hay accion de usuario equivalente) |
| `events:read` | `events:view_all` |
| `stats:read` | `stats:view` |
| `weather:edit` | `meetups:manage` |
| `sync:edit` | `meetups:import` |
| `members:read` | `members:manage` |

Un test guardian (15.1) comprueba que el puente cubre cada `ApiTokenPermission` y que cada ruta de la tabla 6.5 con token pide, para usuarios, algo contenido en el `creator_needs` de su permiso de token (si un token puede hacer X, su creador tambien).

### 7.3 Orden de entrega

Los dos trabajos tocan la dependencia de cada ruta (el PR 2 de roles y los PR B, C y D de este).
Recomendado: **roles PR 1 y PR 2 primero** (sin cambio de comportamiento), despues este trabajo. Asi `require_org_access` nace con `OrgPermission | None` del lado usuario y cada ruta cambia una sola vez.

Si este va primero: `UserRule` es `MEMBER | ADMIN`, y el PR 2 de roles cambia el lado usuario de cada constante de 6.2 (no la firma de las rutas). El tope del creador (8.2) vale "es ADMIN de la org o SITE_ADMIN", que es lo mismo que pide hoy gestionar tokens.

En los dos casos:

- El spec de roles define `get_org_access` como dependencia con `Depends(get_approved_user)` (su 5.1). Esa forma no sirve dentro de `require_org_access` ni de `contact_scope` (6.2: FastAPI no puede elegir una rama). El spec de roles tiene que separar la logica en una funcion plana `resolve_org_access(session, user, org_id) -> OrgAccess`, que envuelve `get_org_access` para las rutas solo usuario y que llaman `require_org_access` y `contact_scope`. `contact_scope_user` se arma sobre `get_org_access`, para que el orden de los 403 que describe 5.3 de roles en `PATCH /organizations/{org_id}` se mantenga. En `events.py` (`:327`, `:393`), el spec de roles cambia `is_org_admin` por `access: OrgAccess = Depends(get_org_access)`, que es solo JWT: con tokens, esas rutas leen `get_org_access_for` y usan `access.can(EVENTS_VIEW_ALL)` solo si hay usuario. Su guardian (5.3 de roles) pasa a "depende de `get_org_access` o de `require_org_access`", y su `contact_scope` (5.1 de roles) depende de `get_request_principal`, no de `get_org_access`. El cache de una consulta por request (5.2 de roles) se mantiene con una dependencia cacheada `get_org_access_for(org_id, principal)` (sync, depende de `get_request_principal`), que resuelve el `OrgAccess` del usuario una vez (o `None` para un token) y que reciben `contact_scope` y `_check_org_access`. `can_see_contact` toma ese resultado en vez de la sesion.
- `can_see_contact` toma el `RequestPrincipal` (este spec) y, con roles, el usuario se resuelve con `resolve_org_access(...).can(GUESTS_CONTACT)`.
- `api_tokens:manage` sigue reservado a ADMIN (spec de roles 3.2), asi que el tope del creador se cumple siempre en v1, pero queda escrito y testeado.
- El spec de roles tiene que cambiar su 7.2 (el tope del creador entra, con este puente), la linea "Roles para API tokens o limitar un token a los permisos de su creador" de su 12, y su 5.1 y 5.3 (funcion plana `resolve_org_access`, `contact_scope` y guardian, ver arriba). Lo hace el PR 0 de este trabajo (17), antes del PR 2 de roles.

## 8. Seguridad y escalada

### 8.1 Reglas

1. Solo un usuario con sesion gestiona tokens: las rutas de `api_tokens.py` siguen con `get_org_admin`, y desde el PR 2 de roles (que borra `get_org_admin`) con `require_org_permission(API_TOKENS_MANAGE)`, que tambien es solo JWT. Un token no puede crear, ver, editar, rollear ni borrar tokens, tampoco el suyo. No existe `api_tokens:*` en `ApiTokenPermission`, y el test guardian falla si alguien lo agrega.
2. Tampoco gestiona miembros, roles, push, la org (SITE_ADMIN) ni `/staff/*`: son solo usuario (3.2, 3.3).
3. Un token nunca tiene mas que su creador: al crear (todas las claves) y al editar permisos (las claves que se agregan, 13.2), cada permiso necesita su `creator_needs` en los permisos de quien hace el cambio (`effective_permissions_of(user, org_id)`, que hoy es "todo" para ADMIN y SITE_ADMIN). Si falta algo, 403: `"Cannot grant '<permiso>': you lack '<OrgPermission>' in organization <org_id>. Ask an organization admin to create this token."`.
4. El tope se evalua al crear y al editar, no en cada request: el token es de la org, no de la persona, y sigue funcionando si su creador se va o cambia de rol, como un account token de Cloudflare. Ver decisiones (18.4).
5. Editar permisos de un token lo hace quien lo edita, con su propio tope, no el del creador original.
6. Un roll (secreto nuevo), volver a activar un token (`status: active`), y aflojar restricciones (cualquier cambio de `ip_filter` que no sea solo agregar entradas a `not_in` o solo sacar entradas de `in` sin vaciarla, sacar `not_before`, alargar o sacar `expires_at`) pasan por el tope sobre **todos** los permisos efectivos del token: cada una vuelve a poner en uso algo que quien la hace podria no poder dar. En v1 siempre pasa (solo ADMIN gestiona tokens), pero queda escrito y testeado a nivel service, con un editor falso cuyos permisos efectivos no incluyen uno del token (por HTTP el test pasaria aunque no hubiera tope): roll, `status: active`, sacar `not_before`, alargar o sacar `expires_at` y ampliar `ip_filter` dan cada uno el error de tope; un `PATCH` que solo saca un permiso que el editor no tiene, no. Asi sirve para cuando `api_tokens:manage` se abra (19).
7. Cada token esta atado a una org (`org_id`). No hay tokens de varias orgs.

### 8.2 Datos de contacto

`contact:read` y `contact:edit` son los unicos que muestran o escriben telefono, Instagram y Telegram. Niegan por defecto: un token sin ellos ve `null` (6.3).
Las rutas que escriben contacto de invitados sin que el cuerpo lo diga (aprobar una solicitud, fusionar) estan detras de permisos que piden `contact:edit` (4.3). **Texto libre con telefonos**: el codigo trata el `reason` de un veto como contacto (`BannedGuestPublic._ban_reason` lo pasa por `redact_phone_in_reason`, `app/schemas/guests.py:287-291`). Hoy hay tres lugares que lo devuelven sin redactar. Los dos primeros solo los ve hoy un admin, que ve contacto; el tercero ya filtra hoy a un STAFF:

- la lista de vetos de las estadisticas: `_ban_list` devuelve `EventLog.reason` crudo (`app/services/stats/operations.py:276-292`), `BanRowPublic.reason` no tiene serializer (`app/schemas/stats.py:521-526`) y el router `stats` no tiene `contact_scope`;
- el 409 de vetar a alguien ya vetado cita `existing_ban.reason` (`app/routers/organizations.py:511`), alcanzable con `bans:edit`;
- el 409 de desvincular a alguien vetado cita `active_ban.reason` (`app/routers/guests.py:653-654`), alcanzable con `guests:edit`. Desvincular es una ruta de miembro (`get_org_member`, `app/routers/guests.py:604`), asi que **hoy un STAFF ve un telefono escrito en el motivo de un veto**. Redactarlo es una de las dos excepciones buscadas a "ningun usuario gana ni pierde acceso" (1; la otra es el patron mas amplio, abajo): un STAFF deja de ver algo que la regla de contacto de `CLAUDE.md` ya dice que no tiene que ver. El recorrido de equivalencia (15.1) excluye ese `detail` de la comparacion, y `tests/test_contact_visibility.py` suma un caso STAFF que lo afirma redactado. Ver decisiones (18.15).

Con `stats:read` (cuyo creador solo necesita `stats:view`, no `guests:contact`) y las plantillas `read_only` y `analytics`, el primero filtraria telefonos. El PR B suma `contact_scope` al router `stats`, un `field_serializer` con `redact_phone_in_reason` en `BanRowPublic.reason`, y pasa los dos `reason` de los 409 por `redact_phone_in_reason` (los dos routers ya tienen `contact_scope`). El recorrido de contacto (15.1) suma las rutas de stats y los dos 409. En texto libre escrito a mano (motivos de veto, de deshacer check-in o pago) solo se redactan telefonos (`redact_phone_in_reason`, `app/core/contact.py:50-54`): un `@telegram` o un Instagram tipeado en un motivo no se oculta.

**El patron de hoy no alcanza.** `_PHONE_IN_REASON = r"\+[\d*]{4,}"` (`app/core/contact.py:24`) solo encuentra un `+` seguido de digitos sin espacios: sirve para los telefonos que escribe el propio codigo (normalizados o con `mask_phone`), pero `+54 9 11 5555-1234`, `+54 911 5555 1234` y `11 5555-1234`, como los tipea una persona en un motivo, pasan enteros. Con tokens, esos motivos le llegan a una integracion de terceros sin `contact:read` por `bans:read`, `events:read` y `stats:read` (y las plantillas `read_only`, `analytics` y `audit_export`). Hoy ya le llegan a un STAFF. El PR B suma un segundo patron para texto libre, aplicado en `redact_phone_in_reason` (que reusan `redact_event_reason`, `BannedGuestPublic` y `BanRowPublic`): candidatos `(?<![\w-])\+?\(?\d[\d\s().*-]*\d(?![\w-])` (con bordes, para no cortar dentro de un UUID, un `id=` o un `mazmo_user_id=12345678`), y un `sub` con callback que solo reemplaza el candidato si tiene **8 o mas digitos** contados (no caracteres: `turno 2 - 3 - 4 - 5` queda igual). El patron de hoy corre primero (los telefonos que escribe el codigo, con `+`). Despues, antes del patron amplio, se protegen los pares `clave=numero` sin `+` de las claves que escribe el codigo (`(?:id|mazmo_user_id|guest_id|meetup_id)=\d{1,9}(?!\d)`, con a lo sumo 9 digitos para que `id=1155551234` tipeado no quede protegido; como `id=12345678` o `mazmo_user_id=12345678`: el `=` no esta en `[\w-]`, asi que el borde solo no alcanza; una clave cualquiera no, para que `tel=1155551234` tipeado por una persona se redacte), los UUID (`[0-9a-f]{8}-[0-9a-f]{4}-...`) y las fechas y horas ISO (`\d{4}-\d{2}-\d{2}`, con hora opcional), que el codigo escribe en muchos `reason` (`Registration request {id} approved`, `app/services/registrations.py:162`, `:379`, `:422`, `:443`, `:486`; la fusion, `app/routers/guests.py:902`; los tokens, `app/routers/api_tokens.py:81`). `tests/test_contact_visibility.py` suma esos tres formatos tipeados (hoy usa solo `PHONE = "+5491155551234"`, `:40`), para STAFF y para un token sin `contact:read`, y casos que no se tocan: un `reason` con fecha ISO, uno con UUID, uno con `mazmo_user_id=12345678`; y uno que si se redacta: `tel=1155551234`. Es un cambio tambien para usuarios (la segunda excepcion buscada a "ningun usuario pierde acceso", junto con el 409 de desvincular): un STAFF deja de ver telefonos tipeados en motivos de vetos, de eventos y de estadisticas. El recorrido de equivalencia (15.1) siembra sus motivos sin telefonos tipeados para que esos campos no cambien, y los casos con telefono viven en `tests/test_contact_visibility.py`. Ver decisiones (18.16). `contact:read` controla eso y los `reason` de eventos que ya redacta `redact_event_reason`, nada mas. Otros textos libres que podrian tener un telefono tipeado (`alias` y `referred_by` de una solicitud, el `displayname` de un invitado) no se redactan, como hoy: son datos que la persona eligio mostrar, y redactar un nombre romperia la puerta. Se acepta. La excepcion es el `reason` de `GUEST_DISPLAYNAME_CHANGED` (`app/routers/guests.py:564`, `:838`): pasa por el patron amplio como cualquier motivo de evento, y un displayname con 8 o mas digitos queda redactado en el log de auditoria aunque se vea en el resto. Tambien se acepta: es raro y solo esconde de mas.

La unica escritura de contacto sin `contact:edit` es `registrations:create`, que guarda el telefono y el Telegram de quien pide en `registration_requests` (`app/routers/integrations.py:58-71`): es el formulario del sitio, y no puede leer nada.
Ademas:

- Ninguna plantilla de lectura general los trae (4.5).
- El resumen de Velvet los muestra con un aviso propio (14.3).
- Un token con `contact:*` tiene que tener vencimiento, a lo sumo 365 dias desde ahora (422 si no). Ver decisiones (18.5).
- `redact_event_reason` (`app/core/contact.py:57`) sigue igual: depende de `CONTACT_VISIBLE`, que ya decide `can_see_contact`.

## 9. Restricciones

### 9.1 Filtro de IP

- `ip_in` vacio: cualquier IP. Con algo: la IP tiene que estar en algun rango de `ip_in`. En los dos casos, si esta en algun rango de `ip_not_in`, se rechaza.
- Una IP de origen IPv4 escrita como IPv6 mapeada (`::ffff:1.2.3.4`) se normaliza con `.ipv4_mapped` antes de comparar: si no, no entra en `1.2.3.0/24`. Por lo mismo, un rango IPv4 mapeado (`::ffff:0:0/96` y subredes) es 422 al guardar, con el rango IPv4 equivalente en el mensaje.
- Entrada estricta: `ipaddress.ip_network(value, strict=True)`. Un rango con bits de host (`10.0.0.5/24`) es 422 con el rango correcto en el mensaje. Una IP sola se manda como `/32` o `/128`, como en Cloudflare; Velvet completa el sufijo al escribir.
- IP de origen: la API esta detras de Cloudflare Tunnel (`docker-compose.yml:100-109`) y uvicorn solo confia en headers de proxy de `127.0.0.1` (su default, `Dockerfile:47`), asi que `request.client.host` es la IP del contenedor `cloudflared`. La IP real viene en `CF-Connecting-IP`. Un setting nuevo, `client_ip_header: str | None = None` en `app/core/config.py`, vale `CF-Connecting-IP` en el compose (`docker-compose.yml`, servicio `app`). Con el setting en `None` (dev y tests) se usa `request.client.host`.
- Se confia en ese header porque el unico camino de afuera a la app es el tunel: el puerto 8000 solo escucha en `127.0.0.1` del servidor (`docker-compose.yml:75-76`). Desde adentro, cualquier proceso del servidor y cualquier contenedor de la red del compose (`db`, `weather-worker`, `backup`, `cloudflared`) llega a `app:8000` y puede poner `CF-Connecting-IP`. Se acepta: esos contenedores son nuestros, y quien controla uno ya llega a la base, que es mas que un token.
- Si `client_ip_header` no esta configurado con `json_logs=True` (produccion), la app loguea un warning al arrancar y todo token con filtro de IP falla cerrado (403): detras del tunel `request.client.host` es siempre `cloudflared`, y un filtro solo con `not_in` no bloquearia nada en silencio. Un token sin filtro (el del sitio) sigue andando. Test con `json_logs=True` y el setting en `None`.
- Header configurado pero ausente, o IP que no se puede parsear: un token con filtro se rechaza (falla cerrado); uno sin filtro pasa.
- Rechazo: 403 `"Cannot use this API token from this IP address. Ask an organization admin to update the token's IP filter."`. Es 403 y no 401 porque quien llama mostro el secreto. No se dice cual es la IP ni el filtro.
- `GET /api-tokens/verify` no aplica el filtro de IP, como Cloudflare (2). Sirve para que una integracion chequee su configuracion desde donde sea.

### 9.2 Ventana de validez

- `not_before`: antes de esa hora el token responde 401, igual que uno vencido. `not_before` puede estar en el pasado (es lo mismo que no tenerlo).
- `expires_at`: como hoy (`app/schemas/api_tokens.py:19-22`, `app/services/api_tokens.py:81`).
- Con los dos, `not_before < expires_at` (422 si no).
- Todo en UTC con zona (`DateTime(timezone=True)`). Una fecha sin zona es 422.
- `GET /api-tokens/verify` si aplica la ventana: un token fuera de su ventana no esta activo.

### 9.3 Un solo lugar que autentica un token

Hoy hay dos caminos con token: `get_token_principal` (`app/core/deps.py:175`), que usan `require_token_permission` (la ruta del sitio, `app/routers/integrations.py:41`) y verify (`app/routers/api_tokens.py:265`), y desde el PR B la rama token de `get_request_principal`.
Si la IP, la ventana y el limite vivieran solo en `get_request_principal`, un token del sitio con `ip_in` se usaria desde cualquier IP en `POST /integrations/registrations`, y el sitio no contaria en el limite.
Por eso todo vive en un service, y los tres caminos lo llaman:

```python
# app/services/api_tokens.py
def authenticate_token(session: Session, secret: str, now: datetime, client_ip: str | None, *,
                       purpose: Literal["api", "verify"], limits: RateLimits) -> TokenAuthResult: ...
```

`now` lo pasan las dependencias desde `get_now` (una dependencia nueva que devuelve `datetime.now(UTC)`), incluida `get_token_principal`, que hoy llama `datetime.now(UTC)` directo (`app/core/deps.py:186`): los tests de ventana y de limite la overridean. `purpose` decide las tres diferencias de verify en un solo argumento, para que no se puedan combinar mal: `"api"` chequea la IP, consume el cupo `general` y llama `touch_last_used`; `"verify"` no chequea la IP, consume el cupo `verify` y no toca `last_used_at`.

Hace, en este orden:

1. Busqueda por hash, actual o anterior en gracia (`find_valid_token`, `app/services/api_tokens.py:73`, que ya llama `is_well_formed` en `:75`, asi que no se repite), con `not_before <= now` (o nulo) sumado a su filtro. Si no hay token, `NotFound` (401).
2. Filtro de IP, solo con `purpose="api"`. Si falla, `IpDenied` (403).
3. Cupo `general` con `purpose="api"`, cupo `verify` con `purpose="verify"` (10.2). Si se pasa, `RateLimited` (429).
4. Solo con `purpose="api"`: `touch_last_used` (`:91`) y commit, como hoy.

- Despues del paso 1 toma una foto del token (id, org_id, nombre, permisos efectivos) como hace hoy `get_token_principal` (`app/core/deps.py:194-197`): los commits de los pasos 3 y 4 expiran el objeto ORM (`expire_on_commit`), y leer `token.name` despues haria otro `SELECT`.
- Devuelve la foto y el estado del cupo (para los headers), o el motivo del rechazo. El service no conoce FastAPI: los status y los `detail` los pone la dependencia.
- `get_token_principal` llama `authenticate_token(..., purpose="api")`; verify pasa a una dependencia propia, `get_token_principal_any_ip`, con `purpose="verify"` (9.1), que **no** consume el cupo `general` sino uno propio, `verify` (30 cada 5 minutos), y **no** llama `touch_last_used`. Si no, alguien con el secreto robado y una IP bloqueada podria agotar el cupo de la integracion legitima llamando a verify, y su uso refrescaria `last_used_at` y taparia el abuso. Test: un token con filtro llama verify 31 veces desde una IP bloqueada (la 31 da 429) y despues una llamada normal desde una IP permitida da 200; otro test: verify deja `last_used_at` igual que antes. La rama token de `get_request_principal` usa `purpose="api"`.
- `TokenPrincipal.permissions` (`app/core/deps.py:195`) pasa a llevar `effective_permissions(token.permissions)`, no el array crudo: asi `require_token_permission` y `require_org_access` ven el `:read` implicito de cada `:edit`.
- Entra en el PR A, con el contador (17): ningun filtro se puede guardar antes de que se aplique.

Un rechazo por IP no consume limite: si alguien con el secreto robado llama desde una IP bloqueada, no le agota el cupo a la integracion legitima.

## 10. Limite de requests

### 10.1 Cupos

| Cupo | Cuenta | Por defecto |
|------|--------|-------------|
| `general` | todo request autenticado con el token | 1200 cada 5 minutos (el de Cloudflare) |
| `external` | ademas, las rutas con `external` en la tabla 6.5 (Mazmo, clima, geocoding) | 30 cada 5 minutos |
| `verify` | solo `GET /api-tokens/verify`, en vez de `general` (9.3) | 30 cada 5 minutos |

- El cupo cuenta requests, no llamadas a Mazmo: `refresh-mazmo` y `sync` hacen muchas cada una (`app/services/mazmo.py:333-358`). Por eso esas dos pesan 5; `POST meetups/` hace una sola (`fetch_event_details`, `app/routers/meetups.py:272-273`) y pesa 1 en el cupo `external` (6 refrescos completos cada 5 minutos); el peso va en la tabla de 6.5.
- El cupo `external` protege a Mazmo, que puede limitar por CDN (`app/core/config.py:79`), y al servicio de clima. Lo consume `require_org_access(..., external=<peso>)`, despues del chequeo de permiso.
- Los usuarios con JWT no tienen limite nuevo: fuera de alcance (16).
- Settings `api_token_rate_general`, `api_token_rate_external` y `api_token_rate_verify` en `app/core/config.py`, para poder ajustarlos sin codigo.

### 10.2 Como se cuenta

- Ventana fija de 5 minutos (`window_start` redondeado), contada en Postgres (5.4): la app corre con 2 workers de uvicorn (`Dockerfile:47`) y un contador en memoria contaria la mitad.
- Una sola sentencia: `INSERT ... VALUES (:token_id, :bucket, :window_start, :weight) ON CONFLICT (token_id, bucket, window_start) DO UPDATE SET count = api_token_rate_windows.count + :weight RETURNING count`, con `weight = 1` en `general` y `verify` y el peso de la ruta en `external` (6.5). Test: una llamada de peso 5 deja `r` en `limite - 5`. Es atomica, sin lock de fila explicito.
- **Cada incremento hace su propio commit, enseguida** (`consume_rate(session, ...)` en `app/services/api_tokens.py`, que termina en `session.commit()`, como `touch_last_used`). Si el incremento quedara en la transaccion del request: el cupo `external` se desharia cuando la ruta falla (un 502 o 504 de Mazmo), justo el caso que tiene que limitar; el lock de fila del `ON CONFLICT` quedaria tomado durante la llamada a Mazmo; y un 429 no contaria. El cupo `general` se consume antes de `touch_last_used`, y el `external` en `require_org_access`, antes del cuerpo de la ruta y antes de cualquier `lock_org`.
- Se cuenta tambien el request que se rechaza por limite: el incremento ya hizo commit cuando se ve que se paso.
- Limpieza: `consume_rate` borra, en el mismo commit y una vez por ventana nueva de cada token y cupo (cuando el `count` que devuelve el upsert es igual a `weight`, es decir cuando el `INSERT` no choco), las ventanas de ese token **y ese cupo** de mas de una hora (`WHERE token_id = :t AND bucket = :bucket AND window_start < :cutoff`): si borrara las de todos los cupos, dos ventanas nuevas de cupos distintos del mismo token, en los dos workers, borrarian las mismas filas en distinto orden y podrian dar deadlock (500). Asi tambien se limpian los tokens que solo llaman a verify, que no toca `last_used_at`.
- Headers, como Cloudflare: `Ratelimit: "general";r=<restantes>;t=<segundos>` y `Ratelimit-Policy: "general";q=1200;w=300`, con una entrada por cupo consumido (`"general";..., "external";...`); con 429, ademas `Retry-After: <segundos hasta la proxima ventana>`. Un `Response` inyectado en la dependencia no sirve: FastAPI descarta sus headers cuando la dependencia lanza `HTTPException` (el 429) y cuando la ruta devuelve un `Response` propio (`POST /integrations/registrations` devuelve `Response(202)`, `app/routers/integrations.py:88`). Entonces: el 429 lleva los tres headers en `HTTPException(headers=...)`, y para las respuestas que pasan, cada cupo consumido guarda su estado en `request.state.rate_limits[bucket]` (un dict: en una ruta `external` estan los dos) y `RequestContextMiddleware` lo lee con `getattr(request.state, "rate_limits", None)` (un request con JWT no lo tiene) y (`app/middleware/request_context.py`) escribe los headers al final si la respuesta no los trae ya (un 429 los trae en su `HTTPException`), como ya hace con `X-Request-ID` (`:61`). CORS no cambia: solo admite los dominios de club-vanta (`app/main.py:145-157`) y Velvet no usa tokens; los clientes de tokens son servidores.
- 429: `"Cannot process this request: API token '<nombre>' used more than <limite> units of its '<cupo>' quota in 5 minutes. Retry after <n> seconds."`, con el limite del setting del cupo.
- El token del sitio comparte el cupo general: 1200 solicitudes cada 5 minutos es mucho mas que el formulario real. Si el sitio sufre spam, el limite corta al token y no a la API. Ver decisiones (18.7).

## 11. Audit trail

- Toda accion hecha con un token escribe su `EventLog` con `actor_token_id` y `actor_id = NULL`, en el mismo commit (regla 3 de `CLAUDE.md`), con el helper de 6.4. Los tipos de evento no cambian: un `CHECK_IN` es un `CHECK_IN`, lo haga quien lo haga.
- `events:read` de un token tampoco devuelve los eventos de miembros y roles del spec de roles (`ORG_MEMBER_*`, `ORG_ROLE_*`, su seccion 8): describen la gestion de miembros, que en tokens gatea `members:read` (cuyo creador necesita `members:manage`, mas que `events:view_all`). Van en el mismo `exclude_types`, con test.
- `events:read` de un token no devuelve los eventos `API_TOKEN_*`: su `reason` describe la configuracion de otros tokens (permisos, ventana, filtro), y un token no ve como estan armados los tokens (8.1 regla 1). El id y el nombre de un token si se ven, como actor de un evento (`actor_token`, `app/routers/events.py:179-181`) o en los `*_by_token`: dicen quien hizo algo, no que puede hacer. `_build_event_query` (`app/routers/events.py:99`) suma un parametro `exclude_types: set[str]`, aplicado despues del filtro `type=`, y las cuatro rutas (`:201`, `:247`, `:297`, `:353`) lo pasan cuando el actor es un token. Test: un token con `events:read` y `type=API_TOKEN_CREATED` recibe una lista vacia.
- Las lecturas no escriben eventos (igual que hoy para usuarios). `last_used_at` sigue siendo el rastro de uso.
- Gestion de tokens: `API_TOKEN_CREATED` nombra permisos, ventana y si tiene filtro de IP (`created with meetups:read, rsvps:edit; not_before 2027-01-01T00:00Z; expires 2027-03-01T00:00Z; ip filter 2 in, 0 not_in`). `API_TOKEN_UPDATED` nombra lo que cambio (`granted payments:edit; revoked bans:read; ip filter changed`). No se escriben las IP en el `reason`: el filtro se ve en el token, y el `reason` lo lee cualquiera con `events:view_all`.
- `reason` sigue cortado a 500 caracteres (`app/routers/api_tokens.py:81`). Con muchas claves no entra todo: si la lista de permisos pasa de 300 caracteres, el `reason` nombra los primeros y "and N more", y el resto se ve en el token.
- `GET events/` ya muestra `actor_token` (`app/routers/events.py:179-181`). El filtro `actor_id` (`:219`) no encuentra eventos de tokens; un filtro `actor_token_id` queda fuera de alcance.

## 12. Logs sin secretos

- Nunca se loguea el secreto, el header `Authorization` ni el hash. SQLAlchemy pone los parametros en sus mensajes de error y en el `echo` (`app/core/database.py:17-21`): el engine pasa a `create_engine(..., hide_parameters=not settings.debug)`, asi un error de base en `find_valid_token` no deja el hash en un traceback de produccion. `RequestContextMiddleware` (`app/middleware/request_context.py:39-61`) no loguea headers, y sigue asi.
- `require_org_access(...)` arma dos piezas: `_check_org_access`, sync, que hace todo el I/O (la membresia del usuario, el cupo `external`) y devuelve el `OrgActor`; y la dependencia que usan las rutas, un `async def` fino que depende de la primera y solo llama `structlog.contextvars.bind_contextvars(actor_kind="token", token_id=..., org_id=...)` (o `actor_kind="user", user=<username>`), asi cada log del request lo lleva sin tocar cada `log.info`. No puede hacerlo `get_request_principal`: es sync (hace consultas, y en un `async def` bloquearian el event loop), y FastAPI corre las dependencias sync en un threadpool con una copia del contexto, asi que el bind no llegaria a la ruta. Es la misma trampa que documenta `app/core/contact.py:39-40`. El wrapper async no hace I/O. `require_token_permission` (la ruta del sitio) sigue el mismo patron: su chequeo sync y un wrapper async que hace el bind.
- Los `log.info(..., staff=staff.username)` y `admin=admin.username` de las rutas de 3.2 pasan a `**actor.log_fields(key)`: para un usuario, la misma clave que usa hoy esa ruta, que la ruta pasa (`staff` o `admin`; siete rutas de admin loguean hoy `staff=`, por ejemplo `app/routers/meetups.py:1230` y `app/routers/guests.py:975`, y siguen asi, para no romper consultas de OCI Logging), y para un token `{"token_id": ..., "token_name": ...}`.
- Rechazos, sin secreto: un secreto mal formado (falla `is_well_formed`) va a nivel debug, porque cualquiera puede mandar `Bearer vnt_basura`; uno bien formado pero desconocido, a warning, como mucho una vez por minuto por proceso; fuera de ventana (sin `token_id`: `find_valid_token` filtra la ventana en SQL y un token vencido se ve igual que uno desconocido), IP rechazada (`token_id` y la IP, que es de un servidor de la integracion; como mucho una vez por minuto por token y proceso, porque un rechazo por IP no consume cupo y un secreto filtrado usado desde una IP bloqueada llenaria el log), limite (`token_id`, `bucket`, una vez por ventana para no llenar el log), permiso faltante (`token_id`, permiso, ruta).
- Telefono y Telegram siguen con `mask_phone` y `mask_telegram`.

## 13. API para Velvet

### 13.1 Catalogo

`GET /organizations/{org_id}/api-tokens/catalog` (solo usuario, la misma regla que las rutas de tokens):

```jsonc
{
  "permissions": [
    { "key": "guests:edit", "resource": "guests", "level": "edit",
      "implies": ["guests:read"], "requires": [], "grantable": true }
  ],
  "templates": [
    { "key": "door_app", "permissions": ["meetups:read", "rsvps:edit", "guests:read", "bans:read"] }
  ],
  "limits": { "max_ip_entries": 20, "contact_max_days": 365 }
}
```

- `grantable` es el tope del creador (8.1 regla 3) para quien pide el catalogo: Velvet deshabilita lo que no puede dar. Hoy siempre `true`.
- Orden de `permissions`: el del catalogo, que es el de la grilla.
- `{token_id:uuid}` en las rutas de tokens (`app/routers/api_tokens.py:147`, `:193`, `:230`) ya evita que `catalog` choque con un id.

### 13.2 Crear y editar

`POST /organizations/{org_id}/api-tokens`:

```jsonc
{
  "name": "Puerta Alter",
  "permissions": ["meetups:read", "rsvps:edit"],
  "not_before": null,                      // opcional
  "expires_at": "2027-03-01T00:00:00Z",    // opcional, como hoy
  "ip_filter": { "in": ["203.0.113.7/32"], "not_in": [] }  // opcional; sin el, sin filtro
}
```

`PATCH /organizations/{org_id}/api-tokens/{token_id:uuid}` suma `permissions` (la lista completa que queda, no un diff), `not_before` (`null` lo saca) e `ip_filter` (reemplaza las dos listas), a lo que ya acepta (`app/schemas/api_tokens.py:71-81`).

- El `PATCH` es parcial (`model_fields_set`) y `expires_at: null` saca el vencimiento. Por eso las reglas que cruzan campos se chequean en el service **sobre el token resultante** (lo guardado con el cuerpo aplicado), no sobre el cuerpo: `requires`, `contact:*` con vencimiento de 365 dias o menos, `not_before < expires_at`. Si no, un token con contacto podria sacarse el vencimiento con `{"expires_at": null}`, sumar `contact:read` sin mandar `expires_at`, o mover `not_before` despues de un `expires_at` que ya tenia.
- Un `PATCH` que solo ajusta (deshabilitar, o solo renombrar) no pasa por los chequeos cruzados ni por el tope: deshabilitar un token comprometido tiene que andar aunque su fila rompa una regla nueva o vieja. Test con una fila sembrada que rompe un `requires`.
- El tope del editor (8.1 regla 3) se chequea sobre las claves que el cambio agrega, y sobre todas si el `PATCH` reactiva el token o afloja una restriccion (8.1 regla 6): el `PATCH` manda la lista completa, y un editor sin X que solo saca Y no tiene por que recibir 403 por X.
- `ip_filter: null` en un `PATCH` es 422: el tipo del campo en el request no es nullable (las columnas son `NOT NULL`, 5.1, y un `None` daria `IntegrityError`). Para sacar el filtro se manda `{"in": [], "not_in": []}`. `permissions: null`, `name: null` y `status: null` tambien son 422, con test cada uno (hoy `name: null` y `status: null` se ignoran en silencio, `app/routers/api_tokens.py:211-215`; el service nuevo no copia la regla "null saca el valor" a columnas `NOT NULL`). En el schema van como `X | None = None` con un validator que rechaza un `null` explicito, y `json_schema_extra` que saca `null` del tipo en OpenAPI. `permissions: []` tambien es 422 (crear pide al menos uno, `app/schemas/api_tokens.py:61`). Los dos con test.
- Crear valida lo mismo con el cuerpo entero.
- Las fechas son `AwareDatetime` de Pydantic: una fecha sin zona es 422. Hoy `_future_or_none` (`app/schemas/api_tokens.py:19-22`) compara una fecha sin zona con `datetime.now(UTC)` y lanza `TypeError` (500); el PR A lo corrige.
- El limite de 50 tokens (5.2) se cuenta despues de `lock_org(session, org_id)`, para que dos altas simultaneas no lo pasen.

Errores nuevos: 422 clave desconocida, `requires` faltante, CIDR invalido o con bits de host, mas de 20 entradas, ventana al reves, `contact:*` sin vencimiento o con mas de 365 dias; 403 tope del creador; 409 mas de 50 tokens.

### 13.3 Respuesta

`ApiToken` (`app/schemas/api_tokens.py:35`) suma, sin defaults:

```jsonc
{ "not_before": null, "ip_filter": { "in": [], "not_in": [] } }
```

`permissions` sale de `effective_permissions` filtrado a lo guardado (sin los `:read` implicitos), para que Velvet muestre lo que se eligio; la grilla marca los implicitos.

`ip_filter` no es un atributo del modelo (las columnas son `ip_in` e `ip_not_in`) e `in` es palabra reservada de Python. Es un schema anidado `ApiTokenIpFilter` con `in_: list[str] = Field(alias="in")` y `not_in: list[str]`, `validate_by_name=True`, `validate_by_alias=True` y `serialize_by_alias=True` (`populate_by_name` esta en camino de deprecarse en Pydantic 2.11+), y `ApiToken` lo arma con un `model_validator(mode="before")` desde `ip_in` e `ip_not_in` para que `from_attributes` siga funcionando. `_created` (`app/routers/api_tokens.py:72-73`) hace `model_dump()` y vuelve a construir: tiene que hacer `model_dump(by_alias=True)`, (con `validate_by_name` tambien andaria con `in_`, pero `by_alias` deja el dict igual a la respuesta), y el `model_validator` deja pasar sin tocar un dict que ya trae `ip_filter` (cuando recibe el ORM devuelve un dict con todos los campos de `ApiToken`, no solo `ip_filter`). El bucle generico de `update_api_token` (`app/routers/api_tokens.py:211-218`, `getattr(token, field)`) no sirve para `ip_filter` ni para los chequeos sobre el token resultante: lo reemplaza un service `update_token` en `app/services/api_tokens.py`. Un test compara el cuerpo exacto de crear, listar y rollear con filtro de IP.

### 13.4 OpenAPI

- Ejemplos en `app/openapi_examples/api_tokens_examples.py` (catalogo, crear con restricciones, los 422 y 403 nuevos), combinados con `merge_error_responses`.
- Cada ruta con token documenta el 403 de permiso, el 403 de otra org, el 403 de IP y el 429 (un `TOKEN_ERROR_RESPONSES` comun, armado el mismo con `merge_error_responses`, nunca con `**`). `merge_error_responses` junta ejemplos por clave con `dict.update` (`app/openapi_examples/_error_responses.py:50`): los tres 403 y el 429 usan claves de ejemplo distintas (`token_lacks_permission`, `token_other_org`, `token_ip_denied`, `token_rate_limited`), o uno desaparece del `openapi.json`.
- El esquema `ApiToken` (`app/core/deps.py:44`, `scheme_name="ApiToken"`) suma `description`: "API token de la org (`vnt_...`). Cada ruta dice que permiso pide."
- `openapi.json` se regenera en cada PR de backend (leccion de reviews).

## 14. Velvet

### 14.1 Hoy

`src/features/organizations/components/CreateApiTokenDialog.tsx` es un dialogo con nombre, una lista de checkboxes de `API_TOKEN_PERMISSIONS` (`src/features/organizations/lib/apiTokens.ts:9-12`, una sola entrada) y una fecha de vencimiento (`expiresAtFromDate`, `:33-37`, fin del dia local). Al crear muestra `ApiTokenSecretDialog`.

### 14.2 Crear

El dialogo pasa a un flujo de pasos (una pagina de ajustes de la org si no entra en un dialogo en el telefono):

1. **Punto de partida**: las plantillas del catalogo (13.1) como tarjetas, y "Empezar de cero".
2. **Permisos**: una grilla recurso x nivel. Cada fila es un recurso (agrupados: Meetups y puerta, Invitados, Solicitudes, Datos, Organizacion) y tiene un selector "Sin acceso / Leer / Editar". Los recursos sin `read` (`payments`, `merges`, `sync`) muestran "Leer" deshabilitado; los sin `edit` (`organization`, `events`, `stats`, `members`) muestran "Editar" deshabilitado. `registrations` tiene ademas un interruptor aparte "Crear desde el sitio". Elegir algo con `requires` prende lo que falta y lo dice en un texto chico (como la seccion de roles, 9.2 de su spec); el backend lo valida igual. Lo que no es `grantable` se ve deshabilitado con "No lo podes dar".
3. **Restricciones**: listas "Permitir desde" y "Bloquear desde" con validacion de CIDR en el cliente y `/32` o `/128` automatico; "Valido desde" y "Vence" como fecha y hora local, mandadas en UTC, con la zona escrita al lado. `expiresAtFromDate` sigue para el caso de solo fecha; `notBeforeFromDate` es el inicio del dia local.
4. **Resumen**: el nombre, la lista de permisos efectivos agrupada (los implicitos con "incluido por Editar"), las restricciones, y avisos: contacto ("Este token puede ver telefonos e Instagram de todos los invitados"), sin vencimiento, Editar sin filtro de IP. "Volver" y "Crear token".
5. El `ApiTokenSecretDialog` de hoy.

### 14.3 Lista y edicion

- `ApiTokenRow` muestra los permisos como chips (los primeros tres y "+N"), el filtro de IP como "IP: 2 rangos", y la ventana.
- "Editar" abre los pasos 2 a 4 con los datos del token. Guardar manda un `PATCH` con **solo los campos que cambiaron** (el `PATCH` ya es parcial): si mandara `expires_at` sin cambios, un token vencido no se podria renombrar ni deshabilitar, porque `FutureExpiry` rechaza una fecha pasada (`app/schemas/api_tokens.py:19-22`). `permissions` e `ip_filter`, si cambiaron, van enteros.

### 14.4 Tipos y textos

- `npm run generate:api` despues de cada PR de backend. `ApiTokenPermission` sale del `openapi.json`.
- `API_TOKEN_PERMISSIONS` (`src/features/organizations/lib/apiTokens.ts:9`) pasa a un objeto `satisfies Record<ApiTokenPermission, ...>` con el texto de cada uno: un permiso nuevo en el backend rompe el typecheck hasta sumar su texto.
- Nombres y descripciones de recursos, niveles y plantillas en `src/lib/i18n`, en castellano y en ingles como el resto.
- Las pantallas que muestran quien hizo un check-in, un pago, un veto, una decision o un cambio de nombre (historial de nombres) muestran el nombre del token cuando `*_by` (o `actor`) es `null` y `*_by_token` (o `actor_token`) no. La pestania de operaciones de estadisticas muestra la fila de cada token (`token_name` de `StaffCheckinsPublic`).

## 15. Tests

### 15.1 Backend

- **Guardianes del catalogo** (`tests/test_token_catalog.py`): cada `ApiTokenPermission` tiene spec; los recursos `api_tokens`, `roles` y `push` no existen, y `members` solo tiene `members:read` (lista blanca, no prefijos); cada `requires` apunta a una clave existente; cada plantilla cumple `requires`; con roles, cada clave tiene `creator_needs` y las claves compartidas con `OrgPermission` tienen las mismas rutas.
- **Tabla de rutas** (`tests/test_route_permissions.py`, 6.5): cada ruta con `{org_id}` esta en la tabla, con su dependencia y su `security` de OpenAPI.
- **Un test por permiso de token**: un token con ese permiso (mas su cierre de `requires`) pasa (`_check_org_access` es un closure por constante y FastAPI guarda el callable al importar, asi que un `patch` del modulo no lo intercepta: cada constante es un `OrgAccessDependency` con su funcion sync en `.check` (6.2), y el test la envuelve con `app.dependency_overrides[const.check]` (un wrapper con `functools.wraps(original)`, para que FastAPI lea la firma original por `__wrapped__` e inyecte las mismas subdependencias) para registrar que devolvio un `OrgActor`, y el status no es 401 ni 403. Un 404 de Starlette por una URL mal armada, `{"detail": "Not Found"}`, no llega a ninguna dependencia: el spy lo detecta y el test falla) en las rutas cuyo permiso esta en `effective_permissions` de ese conjunto (un `rsvps:edit` pasa tambien en las de `rsvps:read`) y recibe 403 en todas las demas rutas con token. Parametrizado sobre `TOKEN_PERMISSIONS`. Las rutas `external` corren con Mazmo (`patch` en el punto de importacion, como dice `CLAUDE.md`), el clima y el geocoding mockeados. Las rutas que solo cambian con contacto (`contact:*`) las cubre el recorrido de contacto.
- **Solo usuario**: un token valido de la org recibe 401 en cada ruta `USER_ONLY` de la tabla (miembros, tokens, catalogo, `PATCH` org) y en `/auth/userinfo`, `/users/`, `/push/*`.
- **Equivalencia para usuarios**: el recorrido de usuarios (STAFF, ADMIN, no miembro, SITE_ADMIN no miembro) da el mismo status, el mismo `detail` en los errores y el mismo cuerpo, sin contar las claves `*_token` nuevas (`checked_in_by_token`, `paid_by_token`, `banned_by_token`, `decided_by_token`, `contacted_by_token`, `actor_token` del historial de nombres, `token_id` y `token_name` de `StaffCheckinsPublic` y los campos de token de `BanRowPublic`), antes y despues del cambio de dependencias. Si el spec de roles ya hizo su recorrido de equivalencia, se reusa; si no, este trabajo lo crea, en verde contra `main` en su primer commit.
- **Contacto** (`tests/test_contact_visibility.py`): suma un recorrido con un token sin `contact:read` (todo `null`, `reason` redactado), otro con `contact:read` (todo visible), y la escritura: `PATCH guests/{id}` con `phone` y `guests:edit` sin `contact:edit` da `contact_admin_only`; con `contact:edit`, 200.
- **Otra org**: un token de la org A en cada ruta de la org B, 403, sin contacto en ningun cuerpo.
- **Escrituras con token**: check-in deja `checked_in_by_id` nulo y `checked_in_by_token_id` con el token, y el `EventLog` con `actor_token_id`; deshacer limpia las dos; lo mismo para pago, veto, aprobar, rechazar, contactado. La fusion copia `paid_by_token_id`. El upsert de sync no pisa las columnas nuevas.
- **Estadisticas de operacion**: los check-ins de un token salen en su propia fila, con el nombre del token.
- **IP**: en los tests `request.client.host` es `"testclient"`, que no es una IP: con `client_ip_header=None` todo token con filtro fallaria cerrado. Los tests de IP usan `TestClient(app, client=("203.0.113.7", 50000))` o fijan `client_ip_header` con `get_settings` overrideado y mandan el header. `in` vacio pasa; `in` con la IP pasa; fuera de `in`, 403; dentro de `in` y de `not_in`, 403; IPv6; header configurado y ausente con filtro, 403, sin filtro, 200; verify ignora el filtro. Con `client_ip_header` en `CF-Connecting-IP` se lee el header y no `request.client.host`.
- **Ventana**: antes de `not_before`, 401 (tambien verify); despues, 200; `not_before >= expires_at`, 422.
- **Validacion**: CIDR con bits de host, mas de 20 entradas, clave desconocida, `requires` faltante, `contact:*` sin vencimiento o a mas de 365 dias, 51 tokens: cada uno su status.
- **Tope del creador**: test del service con un editor ficticio sin un `OrgPermission` (como el de escalada del spec de roles); por ruta, ADMIN y SITE_ADMIN pueden dar todo.
- **Limite**: el request 1201 de una ventana da 429 con `Retry-After`; la ventana siguiente vuelve a 200; el cupo `external` corta antes en una ruta externa y no en una comun; un rechazo por IP no cuenta; los headers `Ratelimit` y `Ratelimit-Policy` estan. Los cupos se bajan con `get_settings` overrideado para no hacer 1200 requests. La hora sale de una dependencia `get_now` (devuelve `datetime.now(UTC)`) que `get_request_principal` y `get_token_principal` pasan a `authenticate_token`; el test la overridea para cruzar el borde de la ventana sin dormir.
- **Concurrencia del contador**: las filas del fixture `session` no se ven desde otra conexion (trap de `CLAUDE.md`), y el FK de `api_token_rate_windows.token_id` fallaria. El test siembra y commitea el usuario creador, la org y el token desde una conexion propia de `test_engine`, y los borra en un `finally` (si no, un test que falla deja filas en la base de tests compartida). El upsert vive en `_increment_rate(session, ...)`, sin commit, y `consume_rate` lo llama y hace commit: el test usa `_increment_rate`. Despues: la conexion 1 incrementa sin commit; en un thread, la conexion 2 incrementa la misma ventana con `SET LOCAL lock_timeout`; el test espera a que la 2 este bloqueada (`pg_stat_activity.wait_event_type = 'Lock'` para su pid) antes de que la 1 haga commit, porque si no los dos incrementos pueden correr en secuencia y dar 2 igual; la 2 termina y devuelve 2. Dos incrementos en secuencia darian 2 aunque el upsert no fuera atomico, asi que no prueban nada.
- **Commit del contador**: el fixture `client` comparte la transaccion del test y no hace rollback cuando la ruta falla (`tests/conftest.py:195-213`), asi que mirar la cuenta desde la misma sesion pasaria aunque el incremento no hiciera commit. Ademas, `session.commit()` en el fixture no cierra la transaccion de afuera (`join_transaction_mode` por defecto de SQLAlchemy 2.0), asi que otra conexion no veria la fila aunque el codigo este bien. El test override `get_session` con una `Session(test_engine)` real, siembra y commitea la org y el token, y al final borra las filas de `api_token_rate_windows` antes del token y de la org (el FK lo exige). Siembra tambien el usuario creador (`api_tokens.created_by_id` es `NOT NULL`) y, con roles, los `org_roles` de la org (`ensure_system_roles`), y los borra en orden inverso. Llama una ruta `external` que falla con 502 (Mazmo mockeado con `MazmoAPIError`) y lee la cuenta desde otra conexion: tiene que estar. Lo mismo con un 429. Ademas, un spy sobre `session.commit` afirma que `consume_rate` hizo commit antes del cuerpo de la ruta.
- **Token del sitio y restricciones**: un token con solo `registrations:create` y un `ip_in` que no incluye a quien llama recibe 403 en `POST /integrations/registrations`; con la IP, 202; el cupo `general` le corta con 429 y `Retry-After`, y la respuesta 202 lleva `Ratelimit`.
- **Logs con el actor**: `structlog.testing.capture_logs()` saca todos los processors, `merge_contextvars` incluido, asi que sin mas no ve nada de lo que se bindeo. Se usa `capture_logs(processors=[structlog.contextvars.merge_contextvars])` y se afirma `actor_kind == "token"`, una clave que solo pone el bind (no `log_fields`), en un log de la ruta.
- **Token del sitio sin cambios**: un token con solo `registrations:create`, sembrado con la forma vieja antes de la migracion (`run_downgrades_after`, `tests/migration_helpers.py`), sigue creando solicitudes despues de `alembic upgrade head`, y verify da 200. El cuerpo de `GET api-tokens` lo muestra con `not_before: null` e `ip_filter` vacio.
- **Migracion**: upgrade y downgrade; el downgrade falla con un token con claves nuevas; `compare_metadata` sin drift propio (trap de migraciones de `CLAUDE.md`); la cadena real en una base descartable.
- **Logs**: con `capture_logs(processors=[structlog.contextvars.merge_contextvars])`, ningun evento de un request con token contiene el secreto ni el header; el test afirma ademas que capturo al menos un evento, para no pasar con una lista vacia: el `log.info` de la propia ruta despues de una escritura con un token valido, que no tiene limite de frecuencia (el warning de rechazo se loguea como mucho una vez por minuto por proceso, y otro test anterior podria haberlo gastado).
- **Una autenticacion por request**: un listener `before_cursor_execute` sobre `session.connection()` cuenta las consultas de busqueda por hash y los `UPDATE` de `last_used_at` sobre `api_tokens` (no las que cargan `actor_token` para mostrar) en `GET guests/{id}`, con un token por su secreto actual: una de busqueda y como mucho una de `last_used_at`. Con el secreto anterior en gracia son dos busquedas (`find_valid_token` prueba primero `secret_hash`, `app/services/api_tokens.py:83-87`): el test lo afirma aparte.
- **PATCH sobre el estado resultante** (13.2): un token con `contact:read` y vencimiento recibe 422 con `{"expires_at": null}`; un token sin vencimiento recibe 422 al sumar `contact:read` sin mandar `expires_at`; mover `not_before` despues del `expires_at` guardado es 422. Un editor sin X que solo saca Y no recibe 403.
- Tests existentes que cambian: `tests/test_api_token_auth.py:116` (`test_verify_updates_last_used_at_at_most_once_per_minute`: verify ya no toca `last_used_at`, 9.3; pasa a probar eso con `POST /integrations/registrations`; el runbook avisa que verify ya no refresca `last_used_at`, porque `club-vanta-com/infra/README.md:164` lo usa a mano para chequear el token); `tests/test_api_token_auth.py:151-160` (`test_jwt_routes_reject_api_token` espera 401 en `GET guests/` y `GET meetups/`: desde los PR C y D un token sin el permiso recibe 403, y el test se parte en dos: el token del sitio, con solo `registrations:create`, recibe 403 en `GET guests/` y `GET meetups/` (la proteccion de hoy: un token del sitio filtrado no lee invitados), y un token con todos los permisos recibe 401 en rutas solo usuario); `tests/test_api_token_auth.py:140-143` llama `require_token_permission(...)` directo y espera que lance (con el wrapper async devuelve una coroutine y no lanza: el test pasa a llamar `.check`, la parte sync); `tests/test_org_admins.py:95` (`tests/test_org_roles.py` con el PR #52) llama `can_see_contact(user, org_id, session)` con la firma vieja.
- Los tests que comparan cuerpos exactos se actualizan por los campos nuevos (`ApiToken`, `CheckInResponse`, `PaymentResponse`, vetos, solicitudes). Suite completa antes de cada commit.

### 15.2 Velvet

- Unit de la grilla: `requires` prende lo que falta, apagar algo requerido apaga lo que depende, los implicitos se marcan, `grantable: false` deshabilita.
- Unit de CIDR: `/32` automatico, IPv6, bits de host.
- Cypress de componente: cada plantilla llena la grilla; el resumen muestra los avisos de contacto, sin vencimiento y Editar sin IP; crear manda el cuerpo exacto; editar manda solo los campos que cambiaron (`permissions` e `ip_filter` enteros si cambiaron, 14.3); renombrar un token vencido funciona.
- Cypress de `ApiTokenRow` con permisos, IP y ventana.
- Los componentes que muestran `checked_in_by`, `paid_by`, `banned_by` y `decided_by` con un actor token.

## 16. Fuera de alcance

- Recursos dentro de la org (un token solo para un meetup), como las zonas de Cloudflare.
- Tokens de usuario (que actuan como una persona) o de varias orgs.
- Que un token gestione tokens, miembros o roles.
- Limite de requests para usuarios con JWT.
- Filtro `actor_token_id` en `GET events/`.
- Reevaluar el tope del creador en cada request o deshabilitar tokens cuando su creador pierde permisos (ver 18.4).
- Pestanas JSON y Terraform en el resumen; URLs de plantilla.
- Avisar por push o mail cuando un token esta por vencer.

## 17. Entrega en PRs chicos

Cada PR de backend se deploya antes del PR de Velvet que lo usa, y deja todo funcionando solo. El token del sitio sigue andando en todos.

| PR | Repo | Que | Cambia comportamiento |
|----|------|-----|-----------------------|
| A | backend | Catalogo nuevo en `app/core/token_permissions.py` (enum, specs, `effective_permissions`, plantillas, guardianes); migracion de 5.1, 5.3 y 5.4 juntas (una sola revision); `not_before`, `ip_filter` y validaciones en crear y `PATCH` (13.2); `GET .../api-tokens/catalog`; tope del creador; `authenticate_token` (9.3) con IP, ventana y el cupo `general` con sus headers (10), usado por `get_token_principal` y verify; `client_ip_header` en settings y en el compose; eventos de 11 para gestion; logs de 12. Ninguna ruta nueva acepta tokens todavia, pero el token del sitio ya respeta su filtro de IP y su cupo | si: tokens con permisos nuevos se pueden crear (sin rutas que los usen) y restringir |
| B | backend | `get_request_principal`, `require_org_access` (con el cupo `external`), `can_see_contact` por principal, `contact_scope`, `contact_scope_user`, `ActorRef`, respuestas con `*_by_token` y sus loaders, tabla de rutas de 6.5 (en B las rutas de `meetups`, `guests` y `registration_requests` figuran como `USER_ONLY`, con `contact_scope_user`; C y D les ponen su permiso). Routers que pasan enteros: `organizations` (sus rutas con token), `stats` (con `stats_scope`) y `events`. Primer commit: recorrido de equivalencia de usuarios en verde contra el codigo viejo | si: tokens en esas rutas |
| C | backend | Routers `meetups` y `registration_requests` enteros (lecturas y escrituras); columnas `checked_in_by_token_id`, `paid_by_token_id`, `decided_by_token_id`, `contacted_by_token_id` y `guest_displayname_history.actor_token_id` en uso (aprobar escribe historial, `app/services/registrations.py:364`), con `GuestDisplaynameHistoryPublic.actor_token` y su loader; la copia de `paid_by_token_id` en la fusion (`app/services/guest_merge.py:197`, porque desde C un token puede marcar pagos y una fusion de usuario perderia el actor); migracion chica con sus `CHECK`; estadisticas de operacion; regla 2 de `CLAUDE.md` actualizada | si: tokens de puerta, cobro, meetups y solicitudes |
| D | backend | Router `guests` entero, con `contact:edit` en `_require_contact_access` y `merges:edit`, y sus escrituras de historial con `actor_token_id`; `banned_by_token_id` ya entra en B con `bans:edit` (con su `CHECK`) | si: tokens de invitados |
| E | velvet | Tipos, grilla, plantillas, restricciones, resumen, edicion, actores token en las pantallas | si |
| 0 | backend | Docs: los cambios al spec de roles de 7.3, antes del PR 2 de roles | no |
| F | backend | Docs: la seccion de integraciones del README | no |

El PR A actualiza en `CLAUDE.md` la linea que dice que las rutas de integraciones se autentican con `require_token_permission` o `get_token_principal` (verify pasa a `get_token_principal_any_ip`). El PR B corrige tambien dos textos que dejan de ser ciertos: "Un API token no pasa por ninguna ruta con JWT" (`CLAUDE.md`, seccion "Telefonos, lock por org e integraciones") y "JWT routes never accept an API token" (`app/core/deps.py:17-18`). Pasan a decir que las rutas con `require_org_access` aceptan los dos, y las demas solo JWT.

- **`contact_scope` es una sola funcion para cuatro routers.** En el PR B, los routers que todavia no pasan (`meetups`, `registration_requests`, `guests`) cambian su dependencia de router a `contact_scope_user`, y cada uno vuelve a `contact_scope` en su propio PR (C o D). Asi ningun router queda a medias.
- **Un router con `contact_scope` como dependencia de router pasa entero en un solo PR.** `contact_scope` es dependencia de router en `guests` (`app/routers/guests.py:89`), `meetups` (`app/routers/meetups.py:132`), `events` (`app/routers/events.py:53`) y `registration_requests` (`app/routers/registration_requests.py:49`). Cuando pasa a `get_request_principal`, todas las rutas del router anuncian el esquema `ApiToken` en OpenAPI; si la mitad siguiera con `get_org_member`, esas rutas autenticarian el token (y le contarian el uso y el cupo) para despues dar 401, y la tabla de 6.5 tendria que describir un estado intermedio. En `organizations`, `contact_scope` es de ruta (`app/routers/organizations.py:159` y siguientes), asi que cada ruta elige `contact_scope` o `contact_scope_user`.
- El PR A tiene la migracion de columnas y tablas (los `CHECK` van aparte, 5.3). Las columnas `*_token_id` no se escriben hasta el PR que abre su ruta.
- El PR E de Velvet se deploya enseguida despues del C: antes, `StaffList.tsx:15-20` (pestania de operaciones) usa `user_id ?? "none"` como clave y "sin registro" como texto, y una fila de token saldria como un segundo "sin registro" con clave repetida. Mientras tanto, el runbook dice no crear tokens de puerta. Entre E y D, la grilla de Velvet ofrece `guests:edit`, `merges:edit` y `contact:edit`, cuyas rutas todavia responden 401 a un token: el runbook dice no crear tokens con esos recursos hasta deployar D.
- Velvet necesita `generate:api` despues de A (campos nuevos en `ApiToken`) y despues de B y C (`checked_in_by` y los demas nullable): un `openapi.json` viejo rompe el PR de Velvet (leccion de reviews).
- Rollback de B, C o D: los tokens con permisos nuevos dejan de servir en esas rutas (401), pero las filas que escribio un token quedan con `*_token_id`. El codigo viejo, al deshacer un check-in o un pago, limpia solo la columna de usuario (`app/routers/meetups.py:856`, `:1147`) y deja el token; el siguiente check-in de una persona escribiria las dos, y el `CHECK` daria `IntegrityError` (500 en la puerta). Por eso el rollback de B o C empieza con el `downgrade` de su migracion chica (saca sus `CHECK`) con la imagen nueva. Mientras corre la imagen vieja, puede seguir dejando filas con las dos columnas llenas (un check-in de token deshecho y rehecho por una persona). Entonces el `upgrade()` de cada migracion chica limpia antes de agregar el `CHECK`, cada vez que corre: `*_token_id = NULL` donde la columna de usuario esta llena, y `checked_in_by_token_id = NULL` donde `has_arrived` es falso y `paid_by_token_id = NULL` donde `has_paid` es falso. Asi volver a avanzar no falla en `migrate` (que frena el arranque de `app`, `docker-compose.yml`). El runbook lo dice. D no agrega `CHECK`. Rollback de A: hace falta el downgrade con la imagen nueva, que falla si hay tokens con claves nuevas o con restricciones (5.5): el runbook dice borrarlos antes (5.5).
- Orden con los PR de roles: ver 7.3. Numero de migracion: 5.5 (`0036` despues de `0035_org_roles`). Si el PR B de roles (o cualquier otro) agrega migraciones en el medio, el que se mergea segundo toma el siguiente numero libre y ajusta `down_revision`.

## 18. Decisiones que el owner tiene que confirmar

Cada una con el default recomendado. Si no se dice nada, se implementa el default.

1. **Catalogos separados con puente (7.1)**. Default: si, dos enums (`OrgPermission` para roles, `ApiTokenPermission` para tokens), con `creator_needs` como puente y las claves compartidas con el mismo significado. Alternativa: un solo catalogo con niveles, que cambia el spec de roles.
2. **Tamano del catalogo (4.2)**: 22 claves en 14 recursos, con `merges`, `contact`, `sync` y `payments` como recursos propios. Default: asi. Alternativa: juntar `merges` en `guests:edit` y `sync` en `meetups:edit` (20 claves).
3. **Contacto separado en Read y Edit para tokens (4.4)**, aunque en roles es un solo permiso. Default: si.
4. **El tope del creador se evalua al crear y editar, no en cada request (8.1)**: el token sigue si su creador se va o pierde permisos, como Cloudflare. Default: si. Alternativa: deshabilitar los tokens de un creador cuando pierde lo que dio.
5. **Vencimiento obligatorio para tokens con `contact:*`, a lo sumo 365 dias (8.2)**. Default: si. Alternativa: solo un aviso en el resumen.
6. **IP real desde `CF-Connecting-IP` (9.1)**, confiando en que la app solo se alcanza por el tunel. Default: si, con `client_ip_header` en el compose.
7. **Cupos de requests (10.1)**: 1200 cada 5 minutos general y 30 cada 5 minutos para rutas que llaman a Mazmo, clima o geocoding, el token del sitio incluido. Default: asi, ajustables por setting.
8. **Escrituras con token guardan el token en columnas propias (5.3)** y las respuestas pasan `checked_in_by`, `paid_by` y similares a nullable. Default: si. Alternativa: dejar las escrituras de puerta y cobro solo para usuarios.
9. **`GET /api-tokens/verify` ignora el filtro de IP y respeta la ventana (9.1, 9.2)**, como Cloudflare. Default: si.
10. **Limite de 50 tokens por org y 20 entradas por lista de IP (5.2)**. Default: si.
11. **Orden: PR 1 y 2 de roles antes que el PR B de este trabajo (7.3)**. El PR A puede ir antes que roles. Default: si.
12. **Editar permisos de un token existente con `PATCH` (13.2)**, como Cloudflare, en vez de obligar a crear otro. Default: si, con evento que nombra lo que se dio y se saco.
13. **Ninguna plantilla de lectura trae contacto ni miembros (4.5)**. Default: si.
14. **`registrations:edit` pide `contact:edit`, y este `guests:edit` (4.3)**: un bot que revisa solicitudes puede tambien crear y editar invitados y su contacto. Es lo que hace falta para que aprobar (que crea invitados y escribe Telegram) no sea una excepcion a "solo `contact:edit` escribe contacto". Con roles, quien tiene `registrations:review` sin `guests:edit` no puede crear ese token. Default: si. Alternativa: `registrations:edit` pide solo `contact:read` y se acepta la excepcion.
15. **Redactar el telefono del motivo de veto en el 409 de desvincular tambien para STAFF (8.2)**: hoy un STAFF lo ve. Default: si, es cerrar una fuga. Alternativa: redactar solo para tokens.
16. **Patron de telefonos mas amplio en texto libre (8.2)**, para todos los que no ven contacto, STAFF incluido: oculta tambien telefonos con espacios y guiones, y puede ocultar de mas algun numero largo que no sea un telefono. Default: si. Alternativa: para un token sin `contact:read`, los `reason` escritos a mano salen en `null`.
17. **`registrations:create` es exclusivo (4.2)**: un token con esa clave no puede tener ninguna otra, para que no sirva de oraculo de telefonos (crear una solicitud y leer sus `signals`). Default: si. Alternativa: permitir combinarla y aceptar el oraculo, que un STAFF ya tiene por el formulario publico.

## 19. Dudas abiertas

- Si algun dia `api_tokens:manage` se abre a otros roles, Cloudflare deja que esos miembros vean solo los tokens que crearon (`/changelog/post/2026-10-01-account-api-token-provisioning/`). Aca no hace falta mientras sea solo de ADMIN.
