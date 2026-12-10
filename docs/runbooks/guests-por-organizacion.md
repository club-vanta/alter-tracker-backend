# Runbook: guests por organizacion (migracion 0027)

Pasa los guests de globales a uno por organizacion: la migracion `alembic/versions/0027_guests_per_organization.py` parte en copias a los guests que aparecen en mas de una org, borra los huerfanos y mueve el perfil de mazmo a `mazmo_profiles`. El diseno y sus razones estan en `docs/superpowers/specs/2026-12-09-guests-por-organizacion-design.md` (secciones "Despliegue" y "Migracion de datos"); aca solo esta que hacer.

Todos los comandos se corren desde la raiz del repo, en la maquina del mantenedor, en el checkout de la rama con la migracion y dentro de `devenv shell`. Los de "en el servidor" pasan por `infra/oci/scripts/admin-ssh.sh` (Bastion, entra como `opc`). Los valores de ejemplo (nombres de contenedor, rutas) son los de produccion hoy: si algo cambio, corregilo antes de copiar. Lo que antes decia "a confirmar en el ensayo" se confirmo en el ensayo del 2026-12-10 contra un backup real.

El corte NO se hace el dia de un alter ni en las horas previas. Hasta que se haga, la filtracion entre orgs sigue abierta: no lo dejes para siempre.

## Parte 1: ensayo sobre una copia (sin tocar produccion)

Nada de esta parte escribe en produccion. El unico paso que toca el servidor es el backup, que solo agrega un archivo al bucket.

### 1. Hace un backup manual y anota su nombre

Es el mismo mecanismo del backup automatico (`docker/backup/backup.sh`: `pg_dump | gzip | rclone rcat` al bucket `alter-tracker-backend-db-backups`). `BACKUP_ONCE=1` hace un solo backup y sale.

```bash
infra/oci/scripts/admin-ssh.sh 'sudo docker exec -e BACKUP_ONCE=1 alter-tracker-backup-1 /backup.sh'
infra/oci/scripts/admin-ssh.sh 'sudo docker exec alter-tracker-backup-1 sh -c "rclone lsf \"\$BACKUP_REMOTE\" | sort | tail -3"'
```

La primera linea tiene que terminar con `Backup complete: backup-AAAAMMDD_HHMMSS.sql.gz`. La segunda lista los ultimos tres: el mas nuevo es el tuyo. Guardalo:

```bash
BACKUP=backup-AAAAMMDD_HHMMSS.sql.gz   # el nombre real, no este
```

Si la primera linea dice `Backup FAILED`, parate: sin backup no hay corte.

### 2. Baja el backup a tu maquina

```bash
infra/oci/scripts/admin-ssh.sh "sudo docker exec alter-tracker-backup-1 sh -c 'rclone cat \"\$BACKUP_REMOTE/$BACKUP\"'" > "/tmp/$BACKUP"
gzip -t "/tmp/$BACKUP" && echo OK
infra/oci/scripts/admin-ssh.sh "sudo docker exec alter-tracker-backup-1 sh -c 'rclone cat \"\$BACKUP_REMOTE/$BACKUP\"' | sha256sum"
sha256sum "/tmp/$BACKUP"
```

`gzip -t` tiene que dar `OK` y los dos `sha256sum` tienen que coincidir. En el ensayo del 2026-12-10 coincidieron: `admin-ssh.sh` pasa el binario por stdout sin corromperlo. Si alguna vez no coinciden, bajalo con tu perfil `DEFAULT` de OCI: `oci os object get --namespace ax7nqesq2qs0 --bucket-name alter-tracker-backend-db-backups --name "$BACKUP" --file "/tmp/$BACKUP"`.

Es un dump de produccion con datos de personas: bajalo solo a tu maquina y borralo al terminar el paso 7.

### 3. Levanta una base de ensayo y restaurale el backup

`scripts/restore_backup.sh` dropea y recrea `alter_event_tracker` en el contenedor que le digas con `DB_CONTAINER`. Por eso la base de ensayo es un Postgres aparte, nunca el de produccion ni tu `alter-tracker-postgres` de desarrollo. El usuario tiene que llamarse igual que el de produccion, porque el dump plano trae `OWNER TO <usuario>`.

```bash
DBUSER=$(infra/oci/scripts/admin-ssh.sh 'sudo docker exec alter-tracker-db-1 printenv POSTGRES_USER')
docker run -d --name guests-rehearsal -e POSTGRES_USER="$DBUSER" -e POSTGRES_PASSWORD=rehearsal \
  -p 127.0.0.1:55432:5432 postgres:18
until docker exec guests-rehearsal pg_isready -U "$DBUSER"; do sleep 1; done
DB_CONTAINER=guests-rehearsal scripts/restore_backup.sh --yes "/tmp/$BACKUP"
```

Al final el script imprime los conteos exactos de cada tabla. Guardalos como "antes", con el mismo archivo que usa para eso:

```bash
docker exec -i guests-rehearsal psql -U "$DBUSER" -d alter_event_tracker < scripts/sql/row_counts.sql > /tmp/counts-before.txt
```

### 4. Corre el reporte sobre la copia

```bash
docker exec -i guests-rehearsal psql -U "$DBUSER" -d alter_event_tracker -v ON_ERROR_STOP=1 \
  < scripts/sql/guests_per_org_report.sql | tee /tmp/guests-report.txt
```

Es solo lectura y esta escrito contra el esquema de antes de la migracion. Que mirar:

- Seccion 3b ("MUST BE 0"): eventos sin `org_id` y sin `guest_id`. Si no es 0, la migracion aborta. Listalos con `SELECT * FROM event_log WHERE org_id IS NULL AND guest_id IS NULL` y asignales una org con una migracion o un script de `scripts/` con test (nunca con un `UPDATE` suelto en produccion) ANTES del corte.
- Seccion 4 ("MUST BE 0"): eventos cuyo `org_id` no coincide con el de su meetup. Si no es 0, falla la FK `fk_event_log_meetup_org` y la migracion aborta. Mismo tratamiento.
- Seccion 4b ("MUST BE 0"): eventos con `org_id` nulo pero con `meetup_id`. La migracion les da la org de su guest o de su actor, que puede ser distinta de la del meetup: si no es 0, `fk_event_log_meetup_org` puede fallar y la migracion aborta. Compara cada uno con la org de su meetup y resolvelo como la 3b.
- Seccion 1: cuantos guests se parten (columna `copies_to_create`) y cuantos son huerfanos (bucket `0`).
- Seccion 2: los huerfanos con nombre. Mirala a ojo: se borran con su historial y sus eventos. Si alguno es una persona que conoces, es un dato a revisar antes de seguir.
- Seccion 5: las FKs que la migracion reemplaza. Tienen que ser las de `meetup_rsvps`, `organization_bans` y `event_log` sobre `guest_id` y `meetup_id` (`ON DELETE CASCADE` en las dos primeras, `SET NULL` en `event_log`). La migracion las busca por tabla y columna, no por nombre.
- Secciones 6a y 6b: actores que la decision 10 deja en `NULL`. Informativas.
- Seccion 6c ("should be 0"): eventos sin org y filas de historial `MANUAL_EDIT`/`MAZMO_LINK` cuyo actor no es `SITE_ADMIN` y no es miembro de ninguna org del guest. La decision 10 no los toca: quedan en la org original con el actor a la vista. El plan supone que el staff de una org nunca edito un guest que solo vio otra org. Si no es 0, decidi antes del corte que hacer con esas filas (dejarlas, o limpiar el actor con una migracion o un script de `scripts/` con test).
- Seccion 7: perfiles de guests sin `mazmo_user_id`. Informativa, la usa el paso 5.

Guarda lo que dice el reporte de la copia en el PR (conteos, no nombres).

### 5. Corre la migracion sobre la copia

```bash
env DATABASE_URL="postgresql+psycopg://$DBUSER:rehearsal@127.0.0.1:55432/alter_event_tracker" \
  JWT_SIGNING_KEY=ensayo uv run alembic upgrade head
```

Va con `uv run`, como `db-migrate`: `alembic` no esta en el `PATH` de `devenv shell`.

Esperado: alembic imprime antes `Context impl PostgresqlImpl` y `Will assume transactional DDL`, y la ultima linea es `Running upgrade 0026 -> 0027, guests per organization`. Si en cambio ves `RAISE EXCEPTION` con `Migration 0027 cannot continue` o `Migration 0027 verification failed`, es el fallo que describe la Parte 2: la migracion corre en una sola transaccion, asi que la copia queda como estaba. Resolve la causa y repeti desde el paso 3 (el restore pisa la copia).

Los conteos de despues y la comparacion:

```bash
docker exec -i guests-rehearsal psql -U "$DBUSER" -d alter_event_tracker < scripts/sql/row_counts.sql > /tmp/counts-after.txt
diff /tmp/counts-before.txt /tmp/counts-after.txt
```

Lo que tiene que pasar:

- `meetup_rsvps` y `organization_bans`: conteos IGUALES antes y despues.
- `guests`: antes, menos huerfanos (seccion 2a), mas copias (seccion 1).
- `guest_displayname_history`: siempre cambia. Es antes, menos el historial de huerfanos (2a), mas las filas `SYNC`/`BACKFILL` copiadas a cada copia, mas una fila `BACKFILL` por copia cuando el ultimo nombre copiado no coincide con el actual. Crece aproximadamente la cantidad de copias; el numero exacto lo verifica la propia migracion.
- `mazmo_profiles`: `guest_mazmo_profile` de antes, menos los perfiles de huerfanos (`profiles` de la 2a), menos los de guests sin `mazmo_user_id` que no son huerfanos (seccion 7: `profiles_without_account` menos `of_which_orphans`, para no restar dos veces un huerfano sin cuenta).
- `event_log`: antes, menos eventos de huerfanos (seccion 2a), mas un `GUEST_CREATED` por copia.
- `guest_mazmo_profile` desaparece y aparece `mazmo_profiles`; aparecen `guest_org_split_map` y `guest_org_split_orphans` (quedan como auditoria).

Si `diff` muestra algo que no podes explicar con esa lista, no hay corte.

### 6. Prueba la app contra la copia

Levanta la API contra la copia en otra terminal, en un puerto libre:

```bash
env DATABASE_URL="postgresql+psycopg://$DBUSER:rehearsal@127.0.0.1:55432/alter_event_tracker" \
  JWT_SIGNING_KEY=ensayo uv run uvicorn app.main:app --host 127.0.0.1 --port 8765
```

No hace falta la password de nadie: con la misma `JWT_SIGNING_KEY` se firma un token para cualquier usuario de la copia. Elegi un miembro de cada org que no sea `SITE_ADMIN` (la consulta da uno por org, con su cantidad de guests):

```bash
docker exec guests-rehearsal psql -U "$DBUSER" -d alter_event_tracker -At -c "
  select distinct on (o.id) o.id, o.slug, u.username, (select count(*) from guests g where g.org_id = o.id)
  from organizations o join user_organizations uo on uo.org_id = o.id join users u on u.id = uo.user_id
  left join user_roles ur on ur.id = u.role_id
  where not u.is_disabled and coalesce(ur.name, 'USER') <> 'SITE_ADMIN' order by o.id, u.id"
```

Para cada fila (`ORG` es el id, `NAME` el username):

```bash
TOKEN=$(JWT_SIGNING_KEY=ensayo DATABASE_URL=unused uv run python -c \
  "from app.core.security import create_access_token as c; print(c({'sub': '$NAME', 'role': 'USER'}))")
curl -s -H "Authorization: Bearer $TOKEN" "http://127.0.0.1:8765/organizations/$ORG/guests/" | jq .total
```

Bien: `total` igual a la cantidad de guests de esa org en la consulta, la suma de todas igual a `guests` en `counts-after.txt`, un `GET /organizations/$ORG/guests/<id de un guest de otra org>` da 404 y la lista de otra org con ese token da 403. Corta la API (Ctrl-C) antes del paso 7.

### 7. Borra la copia

```bash
docker rm -f guests-rehearsal
rm -f "/tmp/$BACKUP" /tmp/counts-before.txt /tmp/counts-after.txt /tmp/guests-report.txt
```

Anota en el PR cuanto tardo `alembic upgrade head` sobre la copia: es una cota baja del tiempo que la API va a estar sin responder durante el paso 10. La mediste en tu maquina de desarrollo; el servidor (A1, 1 OCPU) es mas lento, asi que dejale margen.

## Parte 2: el corte

Un solo corte, con Velvet en mantenimiento. No hace falta evitar que Velvet falle un rato: se avisa a los usuarios. El PR del backend no se mergea hasta este momento.

### 8. Avisa la ventana de mantenimiento

Avisale a los usuarios de Velvet dia y hora, y pedi que nadie cree guests durante la ventana. Alcanza con la duracion del paso 5 mas un margen generoso.

### 9. Hace el backup definitivo

El de la Parte 1 ya quedo viejo: el que vas a restaurar si algo sale mal es el de ahora, y un backup que no se probo no cuenta. Repeti los pasos 1, 2 y 3 enteros con el: backup manual y su nombre en `BACKUP`, descarga con `gzip -t` y `sha256sum`, y restore en la base de ensayo (volve a crearla: `docker rm -f guests-rehearsal` y de nuevo el paso 3) con los conteos de `row_counts.sql`. Despues compara esos conteos con los de produccion. `admin-ssh.sh` le pasa su stdin al comando remoto, asi que el mismo archivo SQL entra por `docker exec -i`:

```bash
docker exec -i guests-rehearsal psql -U "$DBUSER" -d alter_event_tracker < scripts/sql/row_counts.sql > /tmp/counts-backup.txt
infra/oci/scripts/admin-ssh.sh "sudo docker exec -i alter-tracker-db-1 sh -c 'psql -U \"\$POSTGRES_USER\" -d alter_event_tracker'" \
  < scripts/sql/row_counts.sql > /tmp/counts-prod.txt
diff /tmp/counts-backup.txt /tmp/counts-prod.txt
```

Tienen que dar las mismas tablas y los mismos conteos, salvo diferencias chicas en tablas que se escriben solas (`event_log`, `meetup_rsvps`, `guests`, `guest_displayname_history`, `meetup_weather`): son lo que se escribio en produccion despues del backup, por un sync o por alguien que no vio el aviso. Una tabla que falta, un conteo en 0 en la copia o una diferencia grande en `meetup_rsvps` u `organization_bans` quieren decir que el backup no sirve: no hay corte.

Los pasos 4 y 5 son opcionales: repetilos sobre esa copia si pasaron dias desde la Parte 1, porque los datos cambian y las secciones 3b, 4 y 4b tienen que seguir en 0 (y la 6c, ver el paso 4).

#### Borra la copia del backup definitivo

Igual que en el paso 7: la copia y el dump tienen datos de personas de produccion. Si vuelve a hacer falta, el rollback baja el dump de nuevo en el servidor (ver "Volver atras"), asi que solo guarda el nombre que esta en `BACKUP`.

```bash
docker rm -f guests-rehearsal
rm -f "/tmp/$BACKUP" /tmp/counts-before.txt /tmp/counts-after.txt /tmp/counts-backup.txt /tmp/counts-prod.txt /tmp/guests-report.txt
```

### 10. Mergea el backend

Mergear el PR a `main` dispara `cd.yml` (construye las imagenes) y despues `deploy.yml`, que corre en el servidor `alter-deploy <sha>`. En ese deploy el servicio `migrate` corre `alembic upgrade head`, y `seed`, `app` y `weather-worker` esperan a que termine bien (`depends_on: service_completed_successfully`).

```bash
gh run list --workflow cd.yml --limit 3
```

El deploy automatico corre como job dentro del run de `cd.yml` (`workflow_call`): `gh run list --workflow deploy.yml` solo muestra los deploys lanzados a mano.

Anota el sha que desplegaste y el sha anterior (el ultimo deploy bueno): lo vas a necesitar si hay que volver.

### 11. Verifica la migracion en el servidor

```bash
infra/oci/scripts/admin-ssh.sh 'sudo docker ps -a --format "{{.Names}} {{.Status}}" | grep alter-tracker'
infra/oci/scripts/admin-ssh.sh "sudo docker exec alter-tracker-db-1 sh -c 'psql -U \"\$POSTGRES_USER\" -d alter_event_tracker -At -c \"select version_num from alembic_version\"'"
```

Bien: `alter-tracker-migrate-1` en `Exited (0)`, `app` y `weather-worker` en `Up`, y `0027` en `alembic_version`.

#### Como se ve una verificacion fallida

La migracion verifica sola que cada RSVP, ban, evento y fila de historial sigue en su lugar; si algo no cierra, hace `RAISE EXCEPTION` y revierte TODO (corre en una transaccion): la base sigue en `0026` y los datos intactos. Lo que pasa alrededor es peor de lo que parece, porque `migrate` tiene `restart: on-failure` (`docker-compose.yml`) y `app`, `seed` y `weather-worker` dependen de `service_completed_successfully`:

- La API esta CAIDA desde que empieza el deploy: `docker compose up -d` recrea `app` (borra el contenedor viejo) y el nuevo queda en `Created`, sin arrancar, mientras `migrate` no termine bien.
- `migrate` se reinicia sin parar y `docker compose up -d` se queda colgado en `migrate Waiting`, asi que `deploy.sh` nunca llega al health check. El deploy queda en curso (el Run Command de `.github/scripts/oci-deploy.sh` vence a los 1200 s).
- El grupo de concurrencia `production-deploy` (`deploy.yml`) no cancela nada: un deploy de rollback que lances ahora ESPERA en cola hasta que este termine. Mientras no pares `migrate`, la API sigue caida.

Se ve asi:

```text
alter-tracker-migrate-1   Restarting (1) 3 seconds ago
alter-tracker-app-1       Created
```

El mensaje esta en los logs:

```bash
infra/oci/scripts/admin-ssh.sh 'sudo docker logs --tail 40 alter-tracker-migrate-1 2>&1 | grep -B2 -A2 "Migration 0027"'
```

Dice `Migration 0027 cannot continue: ...` (falta una org: secciones 3b y 4b del reporte) o `Migration 0027 verification failed: ...` (algo no cierra). Que hacer, en este orden:

1. Parar `migrate`, que es lo que destraba todo: `infra/oci/scripts/admin-ssh.sh 'sudo docker stop alter-tracker-migrate-1'`. Compose sale con `service migrate didn't complete successfully`, `deploy.sh` falla y el deploy termina en rojo.
2. Lanza el rollback: `gh workflow run deploy.yml -f sha=<sha anterior completo>` (el ultimo deploy bueno, el que anotaste en el paso 10). Si ya lo habias lanzado, estaba en cola y arranca solo ahora. Con el release anterior `alembic upgrade head` no tiene nada que hacer y `app` vuelve a levantar.
3. Confirma con el SELECT del paso 11 que `alembic_version` dice `0026`. No hace falta restaurar el backup: no se escribio nada.
4. NO mergees Velvet. `main` sigue teniendo la migracion rota: cualquier push a `main` vuelve a desplegar y a fallar igual (con la API caida otra vez) hasta que se mergee un arreglo o un revert de este merge. Frena los merges a `main` hasta entonces.
5. Con el mensaje del log, arregla la causa en una rama nueva, repeti la Parte 1 y recien despues vuelve a mergear.

### 12. Mergea Velvet

Primero regenera los tipos de la API contra el `openapi.json` del backend ya desplegado:

```bash
cd ../velvet   # la ruta real del repo de Velvet en tu maquina
npm run generate:api
```

Cloudflare Pages despliega solo al mergear a `main`. Mergea el PR de Velvet que ya tiene esos tipos.

### 13. Proba con una cuenta de cada org y cerra el mantenimiento

Entra a Velvet con un usuario de cada org: la lista de guests de cada una muestra solo los suyos, un RSVP existente sigue con su check-in y su pago, un ban sigue vigente. Si todo esta bien, avisa que termino el mantenimiento. Despues del corte guarda el nombre del backup del paso 9 por lo menos hasta el proximo alter.

## Volver atras

Solo si la migracion termino bien (`0027` en `alembic_version`) y despues aparece un problema serio. Si la migracion fallo, es el paso 11, no esto.

ADVERTENCIA: restaurar el backup del paso 9 pierde TODO lo escrito despues de ese backup: RSVPs, check-ins, pagos, bans, usuarios, guests creados en el servidor. Si ya paso un alter, hablalo antes.

```bash
infra/oci/scripts/admin-ssh.sh "set -e
  sudo docker exec alter-tracker-backup-1 sh -c 'rclone cat \"\$BACKUP_REMOTE/$BACKUP\"' > /tmp/$BACKUP
  gzip -t /tmp/$BACKUP
  sudo docker stop alter-tracker-app-1 alter-tracker-weather-worker-1 alter-tracker-backup-1
  sudo /opt/alter-tracker/current/scripts/restore_backup.sh --yes /tmp/$BACKUP
  rm -f /tmp/$BACKUP"
```

El dump se baja ANTES de parar `backup`, porque ese contenedor es el que sabe leer el bucket. Despues, desplegar el sha anterior (el release con la migracion `0026` como ultima):

```bash
gh workflow run deploy.yml -f sha=<sha anterior completo>
```

El deploy arranca todo de nuevo, incluido `backup`. Verifica que `alembic_version` dice `0026` y que `guest_mazmo_profile` existe. Despues, revertir el merge del backend en `main` y volver a poner a Velvet en su version anterior (revertir su merge); sin eso un deploy futuro vuelve a migrar.

El `downgrade()` de la migracion NO sirve para esto: se niega a correr si hubo guests partidos. La vuelta atras es el backup.
