# Avisos push de solicitudes nuevas

**Fecha:** 2026-12-20
**Estado:** decisiones de producto del usuario cerradas (2026-12-20). Revisado por un agente contra el codigo el 2026-12-20 y corregido (lock sin rollback, filas sin aviso no cuentan para MIN_GAP, variables VAPID vacias en los tests, SITE_ADMIN con orgs cargando, apagado del loop, puerto invalido, SW registrado al cargar). Segunda ronda de review el 2026-12-20 aplicada (MIN_GAP solo sobre avisos enviados, validacion de claves, orden de locks con finalizar, test de migracion, limite de suscripciones, redirects, gracia de apagado, alineado con la seccion 7.3 del spec de roles). Listo para plan (`docs/superpowers/plans/2026-12-20-web-push.md`).
**Repos:** `alter-tracker-backend` (rama `feat/web-push`), `velvet` (rama `feat/web-push`). `club-vanta-com` no cambia.

## Objetivo

Hoy un ADMIN se entera de una solicitud nueva de `/anotate` solo si abre Velvet: el aviso "N solicitudes pendientes" del dashboard se refresca cada 60 segundos con la pagina abierta (`velvet/src/features/dashboard/DashboardPage.tsx:24-28`). Este cambio le manda una notificacion del navegador (Web Push) a cada ADMIN de la org del meetup cuando entran solicitudes nuevas por la web, aunque tenga Velvet cerrado.

## Decisiones del usuario (2026-12-20)

1. Les llega solo a los ADMIN de la org duena del meetup de la solicitud.
2. Un solo evento genera un push: una solicitud nueva que entra por la web (`POST /integrations/registrations`). Nada mas.
3. Agrupado: si entran varias juntas, un solo aviso ("3 solicitudes nuevas para Alter #12"), no uno por solicitud.
4. Opt-in: Velvet le pide a cada ADMIN que active los avisos, aclarando que no es para spam sino para avisar cuando alguien se anota por la web. Se puede desactivar. "Ahora no" se respeta sin insistir en cada carga.
5. Tocar el aviso abre el meetup en la pestana Solicitudes (`?tab=requests`).
6. Claves VAPID en un secret aparte de OCI Vault, `alter-tracker-backend-vapid`, creado con OpenTofu. La privada se genera en un pipe directo al Vault y nunca se imprime. El backend arranca y anda igual sin claves (push apagado).
7. iPhone: Web Push solo anda en una PWA instalada (iOS 16.4 o mas). Velvet necesita un manifest y la UI explica el paso "Agregar a inicio".

## No objetivos

- Avisos por otros eventos (aprobaciones, check-ins, bans, staff pendiente). Decision 2.
- Avisos a STAFF, ni a un SITE_ADMIN que no es ADMIN miembro de la org (ver "Quien recibe").
- Funcionar offline, cachear la app o cualquier otra capacidad de PWA mas alla de instalarla y recibir push. El service worker no tiene handler de `fetch`.
- Un boton de "probar aviso". Seria un segundo tipo de push (decision 2); queda como idea para despues.
- Roles configurables por org. Esta feature deja la decision "quien recibe" en una sola funcion para que esa feature la cambie (ver "Quien recibe").

## Anti-objetivos (fracaso aunque funcione)

- Que un push lleve telefono, Instagram, Telegram o alias de la persona.
- Que un ADMIN de otra org, un STAFF o un usuario deshabilitado reciba un aviso de una org que no administra.
- Que un reinicio o un deploy mande dos veces el mismo aviso, o que habilitar push mande de golpe avisos de solicitudes viejas.
- Que `POST /integrations/registrations` tarde mas o falle por culpa del push.
- Que la clave privada VAPID aparezca en el state de tofu, en un log, en `deploy.log`, en la terminal o en el repo.
- Que el backend no arranque, o un deploy falle, porque no hay claves VAPID.

## Codigo existente que importa

- Las solicitudes se crean solo en `create_registration_request` (`app/services/registrations.py:104-165`), llamada solo desde `create_registration` (`app/routers/integrations.py:38-88`), que hace commit en la linea 77 y loguea despues (78-86). Toda fila de `registration_requests` viene de la web, asi que "solicitud nueva por la web" es "fila nueva en `registration_requests`".
- Modelo `RegistrationRequest`: `app/models/models.py:840-892` (`created_at` en 889-891, `status` en 882). Las vence `expire_pending_requests` al finalizar (`registrations.py:168-177`).
- Quien es admin hoy: `get_org_admin` (`app/core/deps.py:126-158`), `is_org_admin` (`deps.py:161-168`) y `can_see_contact` (`deps.py:171-173`). Las tres consideran ADMIN a un SITE_ADMIN aunque no sea miembro (`deps.py:135-136`, `163-164`). En Velvet, `useIsOrgAdmin` hace lo mismo (`velvet/src/domain/session/OrgContext.tsx:102-108`) y el SITE_ADMIN ve todas las orgs como ADMIN (`OrgContext.tsx:37-42`). `GET /auth/userinfo` le devuelve `org_memberships` vacio a un SITE_ADMIN (`app/routers/auth.py:154-156`), asi que Velvet no puede saber si es ADMIN miembro de una org.
- Membresia: `UserOrganization` (`models.py:409-424`), `role` es `OrgRole` como string. Usuario: `User.is_approved` y `User.is_disabled` (`models.py:349`, `353`).
- Procesos: la imagen corre `uvicorn ... --workers 2` (`Dockerfile`, ultima linea). El `lifespan` de FastAPI existe y no hace nada al cerrar (`app/main.py:36-49`). Hay un worker aparte, `app/jobs/weather_worker.py`, en su propio contenedor (`docker-compose.yml:83-92`), con pasadas cada 30 minutos (`weather_worker.py:53`).
- Los tests usan `with TestClient(app)` (`tests/conftest.py:198`), asi que el `lifespan` corre en cada test que usa `client`.
- Locks: `lock_org` usa `pg_advisory_xact_lock` (`app/services/org_lock.py:26-28`).
- Settings: `app/core/config.py:17-110`, singleton en `get_settings` (113-118).
- Secrets: `oci_vault_secret.app` con `{}` y `ignore_changes` (`infra/oci/vault.tf:23-43`); `oci_vault_secret.tunnel_token` escrito por tofu (`vault.tf:45-59`); nombres en `infra/oci/locals.tf:12-13`; metadata de la instancia en `infra/oci/compute.tf:71-84` (comentario 77-78: cambiarla no reemplaza la instancia); la policy de lectura cubre todo el vault (`infra/oci/identity.tf:19-20`); `deploy.sh` lee con `read_secret` (`scripts/deploy.sh:48-56`) y exporta (67-74); `meta` falla si la clave no esta (`deploy.sh:34-36`, `jq -er`). Variables de compose en `docker-compose.yml:23-26` (`x-app-env`) y `68-81` (`app`). Doc en `README.md:94-129`.
- Velvet: SPA en Cloudflare Pages (`velvet/wrangler.toml`: `pages_build_output_dir`), `public/_redirects` con `/* /index.html 200`, sin manifest ni service worker (`velvet/public/` solo tiene `favicon.svg`, `icons.svg` y `_redirects`; `velvet/index.html` no tiene `<link rel="manifest">`). La pestana del meetup vive en `?tab=` (`velvet/src/features/meetups/hooks/useMeetupTab.ts:12-14`). El meetup se pide con la org activa (`velvet/src/features/meetups/api/useMeetup.ts:8-23`), y la org activa sale de `localStorage` (`OrgContext.tsx:49-57`). Los tests de Cypress fallan ante cualquier request sin stub (`velvet/cypress/support/commands/api.ts:137`, usado en `e2e.ts:7` y `component.tsx:86`), y `cy.loginAs` agrega los stubs de sesion en cada test (`velvet/cypress/support/commands/session.ts:62-74`).

## Diseno

### Flujo completo

1. `/anotate` hace `POST /integrations/registrations`. El handler no cambia: guarda la fila con `notified_at = NULL` y responde 202. No toca push.
2. En cada proceso de la API corre un despachador (tarea del `lifespan`) que cada 15 segundos, en un thread, abre una sesion y toma un advisory lock de transaccion con `pg_try_advisory_xact_lock`. Si no lo consigue (el otro worker de uvicorn lo tiene), no hace nada en esa vuelta.
3. Con el lock, busca meetups con solicitudes sin avisar que ya estan "a punto" (ventana y espacio minimo, abajo), las marca `notified_at = now` y hace commit. Ese commit es el que reclama el aviso.
4. Despues del commit (lock suelto), arma un payload por meetup y lo manda a cada suscripcion de cada ADMIN de la org. Un 404 o 410 borra esa suscripcion.
5. El service worker de Velvet muestra la notificacion con `tag` por meetup. Tocarla abre `/meetups/<meetup_id>?tab=requests&org=<org_id>`; Velvet cambia a esa org si hace falta.

### Donde corre el envio

Opciones evaluadas:

| Opcion | Costo | Problema |
|---|---|---|
| A. Contenedor nuevo `push-worker` (misma imagen, como `weather-worker`) | Un proceso mas, unos 30 MiB (el `weather-worker` usa 28.6 MiB, medido con `docker stats` el 2026-12-20; la maquina tiene 2.5 GB disponibles) | Un servicio mas que desplegar, monitorear y documentar para un loop de pocas lineas |
| B. Meterlo en el proceso de `weather-worker` | Cero | Mezcla dos trabajos en un modulo y un contenedor con nombre de clima; una pasada de clima (hasta 50 meetups a 1 por segundo, `weather_worker.py:51-52`) demoraria los avisos |
| C. Tarea del `lifespan` en la API, con advisory lock | Cero procesos, cero memoria extra | Corre en los 2 workers de uvicorn: hace falta el lock. El envio no puede bloquear el event loop |
| D. `BackgroundTasks` en el handler | Cero | No puede esperar la ventana de agrupado y se pierde si el proceso se reinicia |

**Eleccion: C.** La API es el unico proceso que existe siempre que pueden entrar solicitudes; no suma contenedor ni memoria. El costo es una consulta trivial cada 15 segundos por worker. El envio y las consultas van en `asyncio.to_thread`, asi que el event loop de la API no se bloquea, y el handler de `/integrations/registrations` no cambia (anti-objetivo de latencia). Si algun dia el volumen crece, el mismo `run_tick` se puede correr desde un contenedor (opcion A) sin tocar la logica: la tarea del lifespan es solo el loop.

En tests el despachador no arranca: solo arranca si hay configuracion VAPID valida, y los tests no la tienen (ver plan, Task A1 Step 3: `tests/conftest.py` vacia las variables VAPID antes de importar la app, porque los tests leen el mismo `.env`; y Task A7).

### Agrupado

Numeros elegidos:

| Constante | Valor | Por que |
|---|---|---|
| `TICK_SECONDS` | 15 | Latencia aceptable sin cargar la base |
| `BATCH_WINDOW` | 60 s | Se espera 60 segundos desde la primera solicitud sin avisar del meetup, asi una rafaga (alguien comparte el link en un grupo) junta varias en un aviso. Ventana fija desde la primera, no "60 segundos de silencio": una rafaga larga no posterga el aviso para siempre |
| `MIN_GAP` | 5 min | Entre dos avisos del mismo meetup pasan al menos 5 minutos. Las que entran en ese lapso salen juntas en el aviso siguiente. Como maximo 12 avisos por hora por meetup |
| `STALE_AFTER` | 30 min | Una solicitud sin avisar mas vieja que esto se marca sin mandar nada. Cubre el caso "push estuvo apagado un rato y despues se prende": no salen avisos viejos de golpe |
| `TTL` | 12 h | Si el telefono esta apagado, el servicio de push guarda el aviso 12 horas; despues ya no sirve |

Un meetup esta "a punto" si `min(created_at)` de sus solicitudes sin avisar es `<= now - BATCH_WINDOW` y el ultimo aviso del meetup (`max(notified_at)`) es `NULL` o `<= now - MIN_GAP`. Latencia tipica: entre 60 y 75 segundos. Para que `max(notified_at)` sea de verdad "el ultimo aviso enviado", las filas que se marcan sin mandar nada (descartadas por viejas, o reclamadas ya decididas) quedan con `notified_at = created_at`, no `now`, y el ultimo aviso se calcula solo sobre las avisadas de verdad: `max(notified_at) FILTER (WHERE notified_at > created_at)`.

Orden de locks: antes de marcar las filas de un meetup se lee el meetup `FOR SHARE`, como hace `create_registration_request` (`app/services/registrations.py:128-130`), porque finalizar toma el meetup `FOR UPDATE` (`app/routers/meetups.py:1412`) y despues actualiza sus solicitudes (`registrations.py:168-177`). El descarte de filas viejas usa `FOR UPDATE SKIP LOCKED` ordenado por id, asi no espera ni se cruza con finalizar o con una fusion (`app/services/guest_merge.py:89`).

Del lado del cliente: `tag = "registration-requests:<meetup_id>"` y `renotify: true`. Un aviso nuevo del mismo meetup reemplaza al anterior en la bandeja en vez de apilarse, y vuelve a sonar porque trae solicitudes nuevas (`renotify` exige `tag`, MDN `Notification()`). Ademas el request al servicio de push lleva el header `Topic: <meetup_id.hex>` (32 caracteres, alfabeto base64url, RFC 8030 seccion 5.4): si el telefono esta offline, el servicio guarda solo el ultimo aviso de ese meetup en vez de entregar varios al volver.

### Que marca una solicitud como avisada (idempotencia)

Columna nueva `registration_requests.notified_at timestamptz NULL`, con indice parcial `WHERE notified_at IS NULL`.

Semantica "como mucho una vez": el `UPDATE ... SET notified_at = now ... RETURNING` y su commit pasan antes de mandar. Si el proceso muere entre el commit y el envio, ese aviso se pierde (queda un log del reclamo sin el log del envio); nunca se manda dos veces. Es la eleccion conservadora: un aviso duplicado es ruido para el ADMIN, uno perdido lo cubre el dashboard que ya muestra las pendientes.

Al reclamar se marcan todas las solicitudes sin avisar del meetup, tambien las ya decididas (un ADMIN que estaba en Velvet aprobo una antes de que salga el aviso). Si de las reclamadas ninguna sigue `PENDING`, no se manda nada.

La migracion pone `notified_at = created_at` en las filas existentes (en produccion hoy hay 0, consultado el 2026-12-20, pero la migracion no lo asume).

### Quien recibe

Funcion nueva `org_admin_recipient_ids(session, org_id)` en `app/services/org_admins.py`: usuarios con membresia `role = ADMIN` en la org, `is_approved` y no `is_disabled`. Un SITE_ADMIN que no es miembro ADMIN de la org **no** recibe: el bypass de SITE_ADMIN de `deps.py:135-136` es de acceso, y avisarle de todas las orgs de la base (hay orgs que no se exponen en nada publico, `CLAUDE.md` "Organizaciones") seria ruido. En produccion el unico SITE_ADMIN es ADMIN miembro de 2 orgs (consultado el 2026-12-20), asi que no pierde nada.

Para que la regla "quien es admin" quede en un lugar, `app/services/org_admins.py` tambien recibe `is_org_admin` (el cuerpo de `deps.py:161-168`, que queda como un wrapper con la misma firma) y una `user_admin_org_ids(session, user_id)`. Las tres usan el mismo filtro privado de membresia ADMIN. `get_org_admin` (`deps.py:126-158`) no cambia en esta feature (tiene mensajes 403 propios); la feature de roles configurables tiene que reemplazar estas funciones y `get_org_admin` juntas. El modulo lo dice en su docstring.

El modulo se llama `org_admins.py` y no `org_roles.py` a proposito: el spec de roles configurables (rama `docs/org-custom-roles`, `docs/superpowers/specs/2026-12-20-org-custom-roles-design.md`) ya planea un `app/services/org_roles.py` propio (seccion 4) y un permiso `registrations:review` (tabla de permisos). Cuando lleguen los roles, manda la seccion 7.3 de ese spec. Destinatarios y elegibilidad siguen siendo "miembro real de la org con el rol de sistema ADMIN" (el SITE_ADMIN que no es miembro sigue afuera), las funciones se mudan a `app/services/org_roles.py` y `org_admins.py` se borra. Ampliarlo a quien tenga `registrations:review` es una decision abierta del usuario en ese spec, no de este. `is_org_admin` conserva el bypass de SITE_ADMIN porque `can_see_contact` depende de el. Destinatarios y elegibilidad se resuelven juntos en un modulo para que cualquier cambio sea uno solo.

`eligible` (puede activar avisos) = `user_admin_org_ids` no vacio. Se calcula en el backend porque Velvet no ve las membresias de un SITE_ADMIN.

Se reevalua al mandar: un ADMIN que pasa a STAFF o se deshabilita deja de recibir aunque su suscripcion siga guardada.

### Suscripciones

Tabla nueva `push_subscriptions`:

| Columna | Tipo | Nota |
|---|---|---|
| `id` | uuid PK | |
| `user_id` | int FK `users.id`, indexada | Un usuario puede tener varios dispositivos |
| `endpoint` | varchar(2048), unique | Una suscripcion del navegador es de un solo usuario a la vez |
| `p256dh` | varchar(128) | Clave publica del navegador, base64url |
| `auth` | varchar(64) | Secreto de autenticacion, base64url |
| `lang` | varchar(2) | `es` o `en`, el idioma de Velvet al suscribirse |
| `created_at`, `updated_at` | timestamptz | |

- `PUT` es un upsert por `endpoint` (`ON CONFLICT (endpoint) DO UPDATE` de `user_id`, claves, `lang`, `updated_at`). Si otro usuario inicia sesion en el mismo navegador y vuelve a suscribirse, la suscripcion pasa a el. Al cerrar sesion Velvet borra la suscripcion del dispositivo (ver Velvet).
- Borrado fisico de filas (no son usuarios; la regla de soft delete es para `users`).
- Como mucho 10 suscripciones por usuario: al guardar la undecima se borra la de `updated_at` mas viejo.
- Las claves se validan al guardar: `p256dh` tiene que ser un punto P-256 sin comprimir (65 bytes, `0x04`) y `auth` 16 bytes. Una clave mala que llegara a la base fallaria en cada envio sin respuesta del servicio; si igual pasa (un error de validacion local de pywebpush o de `cryptography`), se trata como permanente y la fila se borra.
- Se borra una fila cuando el servicio de push responde 404 o 410 (la suscripcion ya no existe). Otros errores (400, 401, 403, 413, 429, 5xx, timeout, error de red) se loguean y la fila queda.
- Sin `EventLog`: activar avisos no es un evento de dominio de la org.

Proteccion SSRF: el servidor hace POST a una URL que manda el cliente. Se acepta solo `https`, sin puerto explicito, sin usuario, con host igual a o terminado en uno de: `fcm.googleapis.com` (Chrome, Edge Android, Opera, Samsung Internet), `push.services.mozilla.com` (Firefox), `notify.windows.com` (Edge en Windows), `push.apple.com` (Safari, iOS). Otro host responde 422 `unsupported_push_service`. Es una lista cerrada a proposito; un navegador que use otro servicio ve "este navegador no puede recibir avisos".

### Payload

Cifrado de punta a punta con `aes128gcm` (pywebpush, default): el servicio de push no lo puede leer. Igual se minimiza, porque se muestra en la pantalla bloqueada del telefono del ADMIN:

```json
{
  "v": 1,
  "title": "3 solicitudes nuevas para Alter #12",
  "body": "Pendientes de revisar: 5",
  "tag": "registration-requests:6f1c...",
  "url": "/meetups/6f1c...?tab=requests&org=2b9e..."
}
```

- Sin telefono, Instagram, Telegram ni alias. El alias es un apodo que eligio la persona, no un dato de contacto, pero en la pantalla bloqueada lo ve cualquiera que este al lado y no ayuda a decidir nada: el ADMIN igual abre Velvet para revisar. Decision de Claude (ver abajo).
- El nombre del meetup si va (es de la org, no de una persona), cortado a 60 caracteres con `...`.
- `url` es relativa: el service worker la resuelve contra su propio origen, asi funciona igual en produccion y en previews de Pages.
- El texto lo arma el backend en el idioma guardado en la suscripcion, en ASCII (regla 9 del `CLAUDE.md` del backend):

| | `es` | `en` |
|---|---|---|
| title, 1 nueva | `1 solicitud nueva para {meetup}` | `1 new request for {meetup}` |
| title, n nuevas | `{n} solicitudes nuevas para {meetup}` | `{n} new requests for {meetup}` |
| body | `Pendientes de revisar: {p}` | `Waiting for review: {p}` |

`n` = solicitudes reclamadas en este aviso que siguen `PENDING`; `p` = todas las `PENDING` del meetup en ese momento. El service worker solo muestra lo que llega: cambiar el texto no exige actualizar el service worker (que los navegadores actualizan cuando quieren).

### Claves VAPID y configuracion

- Settings nuevos: `vapid_public_key: str | None`, `vapid_private_key: SecretStr | None` (vacio se lee como `None`), `vapid_subject: str = "https://club-vanta.com"`.
- `get_vapid_config()` (cacheada) devuelve `VapidConfig(public_key, vapid, subject)` o `None`. Devuelve `None` y loguea una vez si falta alguna de las dos claves (`info`, "Web push disabled: no VAPID keys"), o si la privada no carga o no corresponde a la publica (`error`). Nunca lanza: el backend arranca igual (decision 6).
- Formato en el secret: JSON `{"public_key": "<base64url del punto P-256 sin comprimir, 87 caracteres>", "private_key": "<base64url del DER PKCS8>"}`. Verificado el 2026-12-20: la clave que sale de `openssl ecparam -name prime256v1 -genkey | openssl pkcs8 -topk8 -nocrypt -outform DER` en base64url la carga `py_vapid.Vapid.from_string` (py-vapid 1.9.4), su publica coincide con la de `openssl ec -pubout -conv_form uncompressed` y firma.
- Las dos claves van en el mismo secret, asi una rotacion las cambia juntas. La publica llega a Velvet por `GET /push/config`: Velvet no tiene variable de entorno nueva.
- Secret nuevo `alter-tracker-backend-vapid`. Tofu crea el contenedor con `{}` e `ignore_changes = [secret_content]`, igual que `oci_vault_secret.app` (`vault.tf:27-43`), y no como el del tunel (`vault.tf:47-59`), porque la clave privada no tiene que pasar por el state. El valor lo pone un script nuevo, `infra/oci/scripts/set-vapid-secret.sh`, que genera el par en variables, lo manda al Vault y solo imprime la publica.
- `deploy.sh` lee el nombre del secret de la metadata `vapid_secret_name` con `jq -r '... // empty'` (no con `meta`, que corta el deploy si falta). Sin metadata o con `{}`: push apagado y una linea en `deploy.log`. Con metadata pero error de lectura del Vault: el deploy falla, igual que con los otros secrets.
- Solo el servicio `app` recibe `VAPID_PUBLIC_KEY` y `VAPID_PRIVATE_KEY` (no `x-app-env`, que comparten `migrate`, `seed` y `weather-worker`).
- Libreria: `pywebpush` (web-push-libs, la referencia en Python). `webpush()` sincronica con `requests`, `timeout=(3, 3)`, sin seguir redirects (`max_redirects = 0`), `ttl=43200`, headers `Urgency: normal` y `Topic`; lanza `WebPushException` con `status_code` para respuestas mayores a 202 y deja pasar errores de red de `requests` (Context7, `/web-push-libs/pywebpush`). Se usa la version sincronica dentro del thread del tick; la async usa aiohttp y no aporta nada aca.

### API (contrato completo en el plan)

| Metodo y ruta | Auth | Respuesta |
|---|---|---|
| `GET /push/config` | `get_approved_user` | 200 `{enabled, public_key, eligible}` |
| `PUT /push/subscriptions` | `get_approved_user` | 204; 403 `push_not_eligible`; 409 `push_disabled`; 422 `unsupported_push_service` o validacion |
| `DELETE /push/subscriptions` | `get_approved_user` | 204 siempre (borra solo si la fila es del usuario) |

Los `detail` son codigos cortos que Velvet traduce, como en `registration_requests` (`app/routers/registration_requests.py:92-101`) e `integrations` (`integrations.py:57-76`).

### Logging

structlog, despues de cada accion. Nunca se loguea el endpoint completo (es una URL de capacidad) ni las claves: solo `subscription_id`, `user_id` y `endpoint_host`.

- `Push batch claimed` (org_id, meetup_id, new, pending)
- `Push sent` (subscription_id, status) en `debug`; `Push batch delivered` (meetup_id, sent, removed, failed) en `info`
- `Push subscription removed` (subscription_id, user_id, status 404/410)
- `Push delivery failed` (subscription_id, endpoint_host, status o error) en `warning`
- `Push tick crashed` con `log.exception`; el loop sigue.
- `Push subscription saved` / `Push subscription deleted` en el router (user_id, endpoint_host).

### Velvet

**Manifest y PWA minima.** `public/manifest.webmanifest` (`name` y `short_name` "Velvet", `start_url` `/dashboard`, `scope` `/`, `display` `standalone`, colores del tema oscuro, iconos PNG 192 y 512 hechos desde `favicon.svg`), `<link rel="manifest">`, `<link rel="apple-touch-icon">` (180 PNG), `<meta name="theme-color">` y `<meta name="apple-mobile-web-app-title" content="Velvet">` en `index.html`.

**Service worker escrito a mano**, `public/sw.js`, sin plugin. `vite-plugin-pwa` sirve para un SW propio sin precache (`strategies: "injectManifest"`, `injectionPoint: undefined`, Context7 `/vite-pwa/docs`), pero Velvet usa Vite 8 con rolldown y el SW necesario son unas 40 lineas: una dependencia y un plugin mas no se justifican. El SW:
- `install`: `skipWaiting()`. `activate`: `clients.claim()`. Sin handler de `fetch` (no cachea nada).
- `push`: parsea el JSON; si no puede, muestra igual "Velvet" con `url` `/dashboard` (Chrome y Safari exigen mostrar algo por cada push con `userVisibleOnly`). `showNotification(title, {body, tag, renotify: true, icon: "/icons/icon-192.png", data: {url}})`.
- La `url` se resuelve con `new URL(url, self.location.origin)`; si el origen no es el propio (incluido `//otro.sitio`), se usa `/dashboard`.
- `notificationclick`: cierra la notificacion, busca una ventana del mismo origen (`includeUncontrolled: true`), intenta `navigate(url)` y `focus()`; si no hay ventana o `navigate` falla, `clients.openWindow(url)`.
- No maneja `pushsubscriptionchange`: no tiene el JWT (vive en `localStorage`). Velvet resincroniza la suscripcion en cada carga.

Cloudflare Pages: `_redirects` aplica antes que los assets segun la doc ("Redirects are always followed, regardless of whether or not an asset matches"), pero hoy `/* /index.html 200` no tapa `/assets/*.js` ni `/favicon.svg`, asi que en la practica los archivos existentes ganan sobre el rewrite 200. El plan exige comprobarlo en un preview (`curl -sI .../sw.js` con `content-type` JavaScript) antes del merge. Si fallara, la salida es borrar `_redirects`: Pages ya cae a `index.html` cuando no encuentra un archivo y no hay `404.html` en la raiz (doc de Cloudflare, "Serving Pages"). `_headers` nuevo: `/sw.js` con `Cache-Control: no-cache` y `/manifest.webmanifest` con `Content-Type: application/manifest+json`.

**Feature nueva `src/features/notifications/`**, con `index.ts` que exporta `PushOptInBanner`, `NotificationsMenu` y `forgetThisDevice`:
- `lib/pushBrowser.ts`: un objeto con los metodos que tocan el navegador (`isSupported`, `permission`, `requestPermission`, `registration`, `register`, `getSubscription`, `subscribe`). Los tests lo stubbean con `cy.stub(pushBrowser, "...")`.
- `lib/pushSupport.ts`: detecta iPhone/iPad (incluido el iPad que dice ser Mac) y si corre instalada (`display-mode: standalone` o `navigator.standalone`).
- `lib/base64url.ts`, `lib/promptDismissal.ts` (clave `push_prompt_dismissed:<user_id>` en `localStorage`, "Ahora no" vale 30 dias).
- `api/usePushConfig.ts` (query `pushConfigKey(userId)`, `staleTime` 5 minutos), `api/usePushSubscriptionMutations.ts` (PUT y DELETE).
- `hooks/usePushDevice.ts`: estado del dispositivo, uno de `unsupported`, `needs-install`, `denied`, `off`, `on`, mas `busy`. `enable()` llama a `Notification.requestPermission()` primero y sin `await` previo (el pedido tiene que salir del gesto del usuario; Safari lo exige), despues registra `/sw.js`, espera `ready`, `subscribe({userVisibleOnly: true, applicationServerKey})` y hace el PUT. `disable()` hace `unsubscribe()` y el DELETE. Al montar con permiso `granted` y suscripcion existente: si la clave de la suscripcion no es la de `public_key` (rotacion) la borra y se vuelve a suscribir; si no, repite el PUT una vez por sesion (actualiza `lang` y el usuario dueno).
- `components/PushOptInBanner.tsx`: tarjeta arriba del dashboard, solo si `enabled && eligible`, estado `off` o `needs-install`, y sin "Ahora no" vigente. Con `denied` o `unsupported` no aparece (el menu lo explica). No es un aviso de solicitudes pendientes: la regla 8 del spec de registro ("ningun aviso suelto, separado del meetup", `velvet/docs/superpowers/specs/2026-12-11-registro-sin-mazmo-ui-design.md:18`) habla de esos avisos, no de este.
- `components/NotificationsMenu.tsx`: boton de campana en `TopBar` (`velvet/src/app/layout/components/TopBar.tsx:20-24`, al lado de `LanguageMenu`), solo con `enabled && eligible`. Muestra el estado del dispositivo y el boton para activar o desactivar; en `needs-install`, `denied` o `unsupported` muestra la explicacion. Es el lugar para desactivar despues (decision 4).
- Cierre de sesion: `LogoutButton` (`velvet/src/app/layout/components/LogoutButton.tsx:13-19`) llama a `forgetThisDevice()` (DELETE con el token todavia vigente, despues `unsubscribe()`, todo best effort y con timeout corto) antes de `logout()`. Asi un telefono compartido no le sigue avisando al usuario anterior.
- Click en el aviso con otra org activa: `MeetupDetailRoute` lee `?org=`; si esa org esta en `useOrg().orgs` y no es la activa, llama a `setActiveOrg` y saca el parametro de la URL (`replace`) antes de montar la pagina. Si no esta en la lista, lo ignora (y la pagina responde como hoy a un meetup de otra org).

**Textos (i18n)** en un modulo nuevo `src/lib/i18n/messages/notifications.ts`. Este archivo esta en ASCII por la regla del backend; en Velvet van con tildes. La columna "Tildes" lista exactamente las palabras que las llevan, con entidades HTML (`&aacute;` es a con tilde) para que este archivo siga en ASCII.

| Clave | es (ASCII) | Tildes | en |
|---|---|---|---|
| `pushOptInTitle` | Avisos de solicitudes nuevas | - | New sign-up alerts |
| `pushOptInBody` | Activa los avisos y te llega una notificacion cada vez que alguien se anota por la web para un Alter. Es lo unico que te vamos a mandar: nada de spam ni pavadas. | Activ&aacute;, notificaci&oacute;n, &uacute;nico | Turn on alerts to get a notification whenever someone signs up for an Alter on the website. That is the only thing we will ever send: no spam, no fluff. |
| `pushOptInEnable` | Activar avisos | - | Turn on alerts |
| `pushOptInLater` | Ahora no | - | Not now |
| `pushEnabling` | Activando... | usar el caracter de puntos suspensivos, como `adding` en `common.ts` | Turning on... (mismo caracter) |
| `pushIosInstall` | En iPhone los avisos solo andan con Velvet en la pantalla de inicio: toca Compartir, despues "Agregar a inicio", y abri Velvet desde ese icono, inicia sesion ahi y activalos. | toc&aacute;, despu&eacute;s, abr&iacute;, &iacute;cono, inici&aacute;, sesi&oacute;n, ah&iacute;, activalos sin tilde | On iPhone, alerts only work with Velvet on the Home Screen: tap Share, then "Add to Home Screen", open Velvet from that icon, sign in there and turn them on. |
| `pushDenied` | Bloqueaste las notificaciones de este sitio. Para recibir los avisos, habilitalas en los ajustes del navegador. | - | You blocked notifications for this site. To get alerts, allow them in your browser settings. |
| `pushUnsupported` | Este navegador no puede recibir avisos. Proba con Chrome, Firefox o Edge, o en iPhone con Velvet en la pantalla de inicio. | Prob&aacute; | This browser cannot receive alerts. Try Chrome, Firefox or Edge, or on iPhone, Velvet on the Home Screen. |
| `pushEnabledToast` | Listo: te vamos a avisar en este dispositivo cuando alguien se anote por la web. | - | Done: this device will get an alert when someone signs up on the website. |
| `pushDisabledToast` | Avisos desactivados en este dispositivo. | - | Alerts turned off on this device. |
| `pushEnableFailed` | No se pudieron activar los avisos. Proba de nuevo. | Prob&aacute; | Could not turn on alerts. Try again. |
| `pushMenuLabel` | Avisos de solicitudes | - | Sign-up alerts |
| `pushMenuOn` | Avisos activados en este dispositivo | - | Alerts on for this device |
| `pushMenuOff` | Avisos desactivados en este dispositivo | - | Alerts off for this device |
| `pushMenuTurnOff` | Desactivar avisos | - | Turn off alerts |

`pushMenuTurnOn` reusa `pushOptInEnable`. El nombre exacto del boton de iOS en castellano ("Agregar a inicio") hay que confirmarlo en un iPhone (ver riesgos).

### Orden de despliegue

1. **Backend (Parte A).** Merge a `main`: migra, el despachador no arranca, `GET /push/config` responde `enabled: false`. Velvet de `main` no lo llama. Sin cambios visibles.
2. **Secret (Parte I).** `tofu apply` (secret nuevo con `{}` y metadata), `set-vapid-secret.sh`, redeploy de `main`. `deploy.log` ya no dice "push disabled" y los logs del app dicen "Web push enabled".
3. **Velvet (Parte V).** Merge: aparece el banner para los ADMIN. Probar en Chrome de escritorio, en Android y en un iPhone con la PWA instalada.

Cada paso es reversible solo: sin el paso 2 el 3 no muestra nada (`enabled: false`); volver el secret a `{}` y redeployar apaga push sin tocar codigo.

## Decisiones tomadas por Claude

1. **Envio en un loop del `lifespan` de la API con advisory lock**, no un contenedor nuevo ni el `weather-worker` (ver "Donde corre el envio").
2. **Ventana fija de 60 s, espacio minimo de 5 min por meetup, tick de 15 s, TTL 12 h, descarte a los 30 min.**
3. **Como mucho una vez**: se marca antes de mandar. Un crash entre medio pierde un aviso; nunca lo duplica.
4. **El SITE_ADMIN sin membresia ADMIN no recibe** ni ve el opt-in.
5. **Sin alias en el payload**, solo nombre del meetup y conteos.
6. **Texto del aviso armado en el backend, en ASCII, por idioma de la suscripcion** (`lang`). Evita que el service worker tenga textos propios y que un cambio de copy dependa de que el navegador actualice el SW.
7. **Lista cerrada de hosts de push** contra SSRF.
8. **Borrar suscripcion solo con 404/410**; el resto se loguea.
9. **Secret VAPID con `{}` + `ignore_changes` (patron del secret `app`)**, no escrito por tofu como el del tunel, para que la privada no llegue al state. Clave privada como DER PKCS8 en base64url (una linea, pasa limpio por variables de entorno de compose).
10. **`vapid_subject = "https://club-vanta.com"`**, sin email, para no publicar una direccion personal en cada JWT.
11. **SW escrito a mano, sin `vite-plugin-pwa`**, sin `fetch` handler ni cache.
12. **Opt-in en dos lugares**: banner en el dashboard (se descarta 30 dias por usuario y dispositivo) y campana en la barra superior (siempre disponible para activar o desactivar).
13. **El click lleva `org` en la URL** y Velvet cambia la org activa; sin eso un ADMIN de dos orgs veria un 404.
14. **Cerrar sesion borra la suscripcion del dispositivo.**
15. **Sin `EventLog` para suscripciones**, sin boton de prueba, sin metricas de Prometheus nuevas (alcanzan los logs).
16. **Codigos cortos en `detail`** para los errores de push, como las rutas de solicitudes.

## Riesgos abiertos

- **iOS**: el texto "Agregar a inicio" depende del idioma y la version de iOS; confirmarlo en un iPhone real. Safari puede exigir un gesto del usuario para `subscribe()` aun con permiso dado. Para achicar el riesgo, Velvet registra `/sw.js` al cargar (para ADMIN con push habilitado) y el click solo espera el permiso y suscribe. Si la resuscripcion por rotacion falla en iOS, Velvet vuelve a mostrar el banner (estado `off`).
- **iOS y la sesion**: la app instalada en la pantalla de inicio no comparte `localStorage` con Safari, asi que el ADMIN tiene que iniciar sesion de nuevo ahi (el texto lo dice). Confirmarlo en el iPhone junto con el nombre del boton.
- **Pages y `_redirects`**: la doc dice que los redirects se aplican aunque el asset exista; la evidencia actual (los bundles cargan) dice lo contrario para el rewrite 200. Se verifica en el preview antes del merge.
- **Lista de hosts**: un navegador con otro servicio de push queda afuera hasta sumarlo.
- **Migracion 0034**: el spec de roles configurables tambien planea una 0034. El numero se renumera al mergear: la que entre segunda toma el siguiente libre y ajusta `down_revision` y su `tests/test_migration_00NN.py`.
- **Roles configurables**: esa feature tiene que reemplazar `app/services/org_admins.py` y `get_org_admin` juntas, y decidir que permiso da "recibir avisos de solicitudes".
- **Smoke de Velvet en CI**: corre contra la rama del backend con el mismo nombre (`velvet/CLAUDE.md:112`); hay que pushear `feat/web-push` del backend antes que el de Velvet.
- **Perdida de un aviso** si la API muere justo despues de reclamarlo, o si un deploy la para en medio de un envio (el apagado espera hasta 8 segundos, deja de mandar entre envios, y un envio en curso tarda como mucho 6; el servicio `app` pasa a tener 20 segundos de gracia). Aceptado, decision 3.
