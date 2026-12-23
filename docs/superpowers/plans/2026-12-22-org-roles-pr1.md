# Plan: roles PR 1 (catalogo, `org_roles`, `role_id`)

Spec: `docs/superpowers/specs/2026-12-20-org-custom-roles-design.md`, seccion 11, fila del PR 1.
Ninguna regla de acceso cambia: ADMIN y STAFF deciden lo mismo que hoy, ahora leidos desde `org_roles.system_key`.
La API no cambia: `openapi.json` tiene que salir igual.

## Diferencias con el spec (el spec es de antes de push)

- La migracion es `0035` (`down_revision = "0034"`, `0034_web_push.py` ya existe) y su test `tests/test_migration_0035.py`.
- `is_org_admin`, `user_admin_org_ids` y `org_admin_recipient_ids` viven hoy en `app/services/org_admins.py`.
  Segun 7.3 pasan a `app/services/org_roles.py` con el filtro `OrgRoleRow.system_key == ADMIN`, y `org_admins.py` se borra.
  `tests/test_org_admins.py` pasa a `tests/test_org_roles.py`.
  `CLAUDE.md` ("Avisos push") nombra `org_admins.py`: se actualiza.
- No se toca nada de API tokens (`ApiTokenPermission`, `api_tokens.py`, `integrations.py`).
- `OrgMemberPublic.role` y `OrgMembershipPublic.role` siguen tipados `str` en este PR (el valor sale de `system_key`): pasarlos a `OrgRole` cambia `openapi.json` y va con los campos nuevos del PR 3.

## Tareas (TDD: test primero en cada una)

1. **Catalogo** `app/core/permissions.py`: `OrgPermission` (15 claves de 3.2), `OrgPermissionGroup` (`door, guests, meetups, registrations, audit, stats, admin`), `PermissionSpec` (dataclass frozen: `group`, `reserved_for_admin`, `requires: frozenset[OrgPermission]`, `staff_default`), `PERMISSIONS`, y `STAFF_DEFAULT_PERMISSIONS` derivado.
   Test guardian `tests/test_permission_catalog.py`: cada permiso tiene spec, cada `requires` apunta a uno no reservado, ningun reservado es `staff_default`, el conjunto STAFF por defecto es exactamente `{door:checkin, guests:edit, meetups:import}`, y ese conjunto es el que siembra la migracion 0035 (la migracion lo escribe a mano, el test lo compara).
2. **Modelo** (`app/models/models.py`): `OrgRoleRow` como 4.1 (`created_at` con `DateTime(timezone=True)`), con una propiedad `legacy_role -> OrgRole` (`ADMIN` si `system_key == ADMIN`, si no `STAFF`).
   `UserOrganization`: sale `role`, entra `role_id` (index), FK compuesto `fk_user_organizations_role_org`, relacion `role_row` y los `overlaps` de 4.2. Docstrings de `PossibleRoles`, `OrgRole` y `UserOrganization` actualizados.
3. **Migracion 0035** (`alembic/versions/0035_org_roles.py`), SQL escrito a mano (no importa codigo de `app`):
   upgrade: `create_table org_roles` (UQ `(id, org_id)`, indice parcial, indice `lower(name)`, CHECK, `ix_org_roles_org_id`), insertar Admin y Staff por org (`gen_random_uuid()`, Staff con los tres permisos), `ADD COLUMN role_id` nulo, llenarlo desde `role`, `DO $$` que falla con mensaje accionable si queda alguno nulo (cuenta y roles raros), `SET NOT NULL`, `ix_user_organizations_role_id`, FK compuesto, `role` nullable.
   downgrade: `ADD COLUMN IF NOT EXISTS role VARCHAR(32)`, `UPDATE` de todas las filas desde `system_key`, `SET NOT NULL`, drop FK, indice, `role_id`, `org_roles`.
4. **Filtro de drift** `app/core/alembic_filters.py`: excepcion de columna `("user_organizations", "role")` con comentario que nombra el PR 6. Test en `tests/test_alembic_autogenerate.py` (control sin filtro: la columna aparece; con filtro: no). Verificar que los indices de expresion y parcial no dan diferencias en los tests de `compare_metadata` (`0027` a `0031`); si dan, saltearlos por nombre.
5. **Service** `app/services/org_roles.py`: `ensure_system_roles(session, org_id) -> dict[OrgRole, OrgRoleRow]` (idempotente, sin commit), `get_system_role(session, org_id, key) -> OrgRoleRow` (busca; si falta llama `ensure_system_roles`), y las tres funciones de push movidas (join `UserOrganization` -> `OrgRoleRow`, `system_key == ADMIN`). `is_org_admin` conserva el bypass de SITE_ADMIN.
6. **deps.py**: `get_org_admin` lee `membership.role_row.system_key` con `joinedload` (una consulta, como hoy); `is_org_admin` llama a `org_roles.is_org_admin`.
7. **Rutas** (`app/routers/organizations.py`): `create_organization` llama `ensure_system_roles` en el mismo commit; `GET members` con `selectinload(role_row)`; `POST` y `PATCH members` empiezan con `lock_org`, buscan el rol de sistema con `get_system_role` y escriben `role_id`; las respuestas y el 409 de `POST` usan `legacy_role`; el log `new_role` sigue con el string pedido. `DELETE members` no cambia.
8. **userinfo**: `OrgMembershipPublic` toma `role` de `data.role_row.legacy_role`; `app/routers/auth.py` suma `selectinload(UserOrganization.role_row)`.
9. **Seed** `scripts/seed_e2e.py`: `_upsert_org` llama `ensure_system_roles` al crear; las membresias usan `get_system_role(...).id`. `tests/test_seed_e2e.py:34` lee `m.role_row.system_key`.
10. **Helpers de tests**: `make_org` llama `ensure_system_roles` al crear; `make_org_member(role: OrgRole | OrgRoleRow)`. `tests/migration_helpers.py` suma `make_org_pre_roles` y `make_member_pre_roles` (SQL crudo, forma vieja); `tests/test_migration_0027.py::_seed_old_shape` los usa.
11. **Test de migracion** `tests/test_migration_0035.py`: sembrar en forma vieja (2 orgs, ADMIN y STAFF), upgrade, comprobar roles (nombres, `system_key`, permisos Staff), `role_id` de cada miembro, `role` nullable; un `role` raro hace fallar el upgrade con el mensaje (dentro de `session.begin_nested()`); downgrade despues de bajar un ADMIN a STAFF solo por `role_id` deja `role = 'STAFF'` y `NOT NULL`, y borra `org_roles`.
12. **Tests de comportamiento**: `POST /organizations/` crea Admin y Staff; `ensure_system_roles` arma lo que falta y no duplica; `POST`/`PATCH members` escriben `role_id` y responden el `role` legado; un PATCH de ADMIN a STAFF saca al usuario de los destinatarios de push (prueba que nada lee la columna vieja); `GET /auth/userinfo` sigue igual; `POST members` y `PATCH members` toman el lock de org (patron de `test_merge_waits_for_org_lock`).
13. **Cierre**: `basedpyright`, `ruff check`, `ruff format --check`, suite completa contra la Postgres propia (puerto 5434), `openapi.json` regenerado (tiene que salir igual), prueba de la cadena real (`alembic upgrade 0034`, sembrar ADMIN y STAFF, `upgrade head`, mirar `role_id`, `downgrade 0034`, mirar `role`), review del diff, PR.

## Hallazgos del review del plan (aplicados)

- Runbook del PR 1 (spec 4.2, 4.3, 11): va en el cuerpo del PR. Chequeo de solo lectura antes de mergear (`select role, count(*) from user_organizations group by role`), chequeo despues del deploy de orgs sin sus dos roles de sistema, y el orden del rollback (`alembic downgrade 0034` en `app-1`, `docker stop`, redeploy del sha viejo).
- Alembic no compara `postgresql_where` ni siempre los indices de expresion: `tests/test_migration_0035.py` afirma `pg_get_indexdef` de `uq_org_roles_org_system_key` y `uq_org_roles_org_name`.
- La prueba de la cadena real suma un miembro con un `role` raro: `upgrade head` falla, y pasa al sacarlo.
- Separadores nuevos en ASCII (`# -- X --`).
- `CLAUDE.md`: el bullet de `lock_org` suma `POST` y `PATCH` de miembros.

## Premisa del deploy (seccion 4.2, "Sin verificar")

Verificada con un compose local (Docker Compose 5.8.1) con un `migrate` que duerme 12 s y un `app` que depende de el con `service_completed_successfully`, cambiando la configuracion de los dos: `docker compose up -d` recrea los contenedores en la fase de creacion y frena el `app` viejo **antes** de arrancar `migrate`. La API esta caida durante `migrate`; no hay ventana con las dos versiones. Una migracion que falla deja la API caida (`migrate` con `restart: on-failure` y `app` sin arrancar).
