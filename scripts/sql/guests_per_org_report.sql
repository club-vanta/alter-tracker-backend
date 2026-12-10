-- Pre-migration report for migration 0027 (guests per organization).
-- Read-only: only SELECT and \echo. Valid against the schema BEFORE 0027
-- (guest_mazmo_profile exists, guests has no org_id, meetup_rsvps has no
-- org_id). Run it on a restored copy of production, never on production:
--
--   psql -d <db> -f scripts/sql/guests_per_org_report.sql
--
-- What to look for: sections 3b, 4 and 4b must show 0 where marked, and 6c should. Anything else
-- is information about what the migration will do, not an error.
--
-- "Reference" of a guest to an org, as the migration defines it:
--   - an RSVP (the org of its meetup),
--   - an organization_bans row,
--   - an event_log row with guest_id and org_id both set.

\pset null '(null)'

\echo
\echo '== 1. Guests by number of orgs they are referenced from =='
\echo 'Bucket 0 are the orphans of section 2. 2 and 3+ are split into one guest per org.'
WITH refs AS (
    SELECT r.guest_id, m.org_id
    FROM meetup_rsvps r JOIN meetups m ON m.id = r.meetup_id
    UNION
    SELECT guest_id, org_id FROM organization_bans
    UNION
    SELECT guest_id, org_id FROM event_log WHERE guest_id IS NOT NULL AND org_id IS NOT NULL
),
per_guest AS (
    SELECT g.id, count(refs.org_id) AS n_orgs
    FROM guests g LEFT JOIN refs ON refs.guest_id = g.id
    GROUP BY g.id
)
SELECT CASE WHEN n_orgs >= 3 THEN '3+' ELSE n_orgs::text END AS orgs,
       count(*) AS guests,
       sum(CASE WHEN n_orgs >= 2 THEN n_orgs - 1 ELSE 0 END) AS copies_to_create
FROM per_guest
GROUP BY 1
ORDER BY 1;

\echo
\echo '== 2a. Orphans: total, and the rows that go with them =='
\echo 'Orphan: no RSVP, no ban and no event with org_id. Deleted with their history, profile and events.'
WITH refs AS (
    SELECT r.guest_id FROM meetup_rsvps r
    UNION SELECT guest_id FROM organization_bans
    UNION SELECT guest_id FROM event_log WHERE guest_id IS NOT NULL AND org_id IS NOT NULL
),
orphans AS (
    SELECT id FROM guests WHERE id NOT IN (SELECT guest_id FROM refs)
)
SELECT (SELECT count(*) FROM orphans) AS orphan_guests,
       (SELECT count(*) FROM guest_displayname_history WHERE guest_id IN (SELECT id FROM orphans)) AS history_rows,
       (SELECT count(*) FROM event_log WHERE guest_id IN (SELECT id FROM orphans)) AS events,
       (SELECT count(*) FROM guest_mazmo_profile WHERE guest_id IN (SELECT id FROM orphans)) AS profiles;

\echo
\echo '== 2b. Orphans: detail =='
WITH refs AS (
    SELECT r.guest_id FROM meetup_rsvps r
    UNION SELECT guest_id FROM organization_bans
    UNION SELECT guest_id FROM event_log WHERE guest_id IS NOT NULL AND org_id IS NOT NULL
)
SELECT g.id,
       g.displayname,
       g.mazmo_user_id,
       (SELECT count(*) FROM guest_displayname_history h WHERE h.guest_id = g.id) AS history_rows,
       (SELECT count(*) FROM event_log e WHERE e.guest_id = g.id) AS events
FROM guests g
WHERE g.id NOT IN (SELECT guest_id FROM refs)
ORDER BY g.displayname, g.id;

\echo
\echo '== 3a. Events with org_id NULL, by event_type =='
\echo 'These take the org of their guest during the migration (except the orphans'' events, counted in 2a).'
SELECT event_type,
       count(*) AS events,
       count(*) FILTER (WHERE guest_id IS NULL) AS without_guest_id
FROM event_log
WHERE org_id IS NULL
GROUP BY event_type
ORDER BY event_type;

\echo
\echo '== 3b. Events with org_id NULL and guest_id NULL (MUST BE 0) =='
\echo 'Any row here makes the migration abort at its NOT NULL check on event_log.org_id.'
SELECT count(*) AS events_without_org_and_guest
FROM event_log
WHERE org_id IS NULL AND guest_id IS NULL;

\echo
\echo '== 4. Events whose org_id differs from the org of their meetup (MUST BE 0) =='
\echo 'Any row here makes fk_event_log_meetup_org fail and the migration abort.'
SELECT count(*) AS events_with_other_org_than_meetup
FROM event_log e
JOIN meetups m ON m.id = e.meetup_id
WHERE e.org_id IS NOT NULL AND e.org_id <> m.org_id;

\echo
\echo '== 4b. Events with org_id NULL and a meetup_id (MUST BE 0) =='
\echo 'The migration gives them the org of their guest or actor, which can differ from the org of the meetup:'
\echo 'fk_event_log_meetup_org would fail and the migration abort. If not 0, list them and compare with the meetup org.'
SELECT count(*) AS null_org_events_with_meetup
FROM event_log
WHERE org_id IS NULL AND meetup_id IS NOT NULL;

\echo
\echo '== 5. Foreign keys the migration drops and replaces =='
\echo 'The migration looks them up by table and column, not by name. Compare the definitions with what it assumes.'
SELECT c.conrelid::regclass AS table_name,
       c.conname,
       pg_get_constraintdef(c.oid) AS definition
FROM pg_constraint c
WHERE c.contype = 'f'
  AND c.conrelid IN ('meetup_rsvps'::regclass, 'organization_bans'::regclass, 'event_log'::regclass)
ORDER BY c.conrelid::regclass::text, c.conname;

\echo
\echo '== 6a. Guests of several orgs: original org and where the rest goes =='
\echo 'The original org is the one with the oldest reference; it keeps the row and its id.'
WITH refs AS (
    SELECT r.guest_id, m.org_id, r.rsvp_time AS at
    FROM meetup_rsvps r JOIN meetups m ON m.id = r.meetup_id
    UNION ALL SELECT guest_id, org_id, banned_at FROM organization_bans
    UNION ALL SELECT guest_id, org_id, "timestamp" FROM event_log
        WHERE guest_id IS NOT NULL AND org_id IS NOT NULL
),
guest_orgs AS (
    SELECT guest_id, org_id, min(at) AS first_ref FROM refs GROUP BY guest_id, org_id
),
original AS (
    SELECT DISTINCT ON (guest_id) guest_id, org_id
    FROM guest_orgs ORDER BY guest_id, first_ref, org_id
)
SELECT o.name AS original_org,
       count(*) AS shared_guests
FROM original
JOIN organizations o ON o.id = original.org_id
WHERE original.guest_id IN (SELECT guest_id FROM guest_orgs GROUP BY guest_id HAVING count(*) > 1)
GROUP BY o.name
ORDER BY o.name;

\echo
\echo '== 6b. Actors that decision 10 clears (actor_id becomes NULL) =='
\echo 'Only for guests of several orgs. An actor is cleared when they are a member of another org of the guest and not of the original org.'
\echo 'null_org_events_to_original: events that had no org_id and end up in the original org.'
\echo 'events_actor_cleared: of those, the ones whose actor is cleared. Events that already had an org keep their actor.'
\echo 'history_actor_cleared: MANUAL_EDIT / MAZMO_LINK history rows of the original guest whose actor is cleared.'
WITH refs AS (
    SELECT r.guest_id, m.org_id, r.rsvp_time AS at
    FROM meetup_rsvps r JOIN meetups m ON m.id = r.meetup_id
    UNION ALL SELECT guest_id, org_id, banned_at FROM organization_bans
    UNION ALL SELECT guest_id, org_id, "timestamp" FROM event_log
        WHERE guest_id IS NOT NULL AND org_id IS NOT NULL
),
guest_orgs AS (
    SELECT guest_id, org_id, min(at) AS first_ref FROM refs GROUP BY guest_id, org_id
),
original AS (
    SELECT DISTINCT ON (guest_id) guest_id, org_id
    FROM guest_orgs ORDER BY guest_id, first_ref, org_id
),
-- Org the migration gives to a null-org event: the only org of the guest where
-- the actor is a member; none or several fall back to the original org.
null_org_events AS (
    SELECT e.id, e.actor_id, e.guest_id, orig.org_id AS original_org_id,
           COALESCE(
               (
                   SELECT (array_agg(go.org_id))[1]
                   FROM guest_orgs go
                   JOIN user_organizations uo ON uo.org_id = go.org_id AND uo.user_id = e.actor_id
                   WHERE go.guest_id = e.guest_id
                   HAVING count(*) = 1
               ),
               orig.org_id
           ) AS target_org_id
    FROM event_log e
    JOIN original orig ON orig.guest_id = e.guest_id
    WHERE e.org_id IS NULL
),
cleared_events AS (
    SELECT n.id
    FROM null_org_events n
    WHERE n.target_org_id = n.original_org_id
      AND n.actor_id IS NOT NULL
      AND EXISTS (
          SELECT 1 FROM guest_orgs go
          JOIN user_organizations uo ON uo.org_id = go.org_id AND uo.user_id = n.actor_id
          WHERE go.guest_id = n.guest_id AND go.org_id <> n.original_org_id
      )
      AND NOT EXISTS (
          SELECT 1 FROM user_organizations uo
          WHERE uo.user_id = n.actor_id AND uo.org_id = n.original_org_id
      )
),
cleared_history AS (
    SELECT h.id
    FROM guest_displayname_history h
    JOIN original orig ON orig.guest_id = h.guest_id
    WHERE h.source IN ('MANUAL_EDIT', 'MAZMO_LINK') AND h.actor_id IS NOT NULL
      AND EXISTS (
          SELECT 1 FROM guest_orgs go
          JOIN user_organizations uo ON uo.org_id = go.org_id AND uo.user_id = h.actor_id
          WHERE go.guest_id = h.guest_id AND go.org_id <> orig.org_id
      )
      AND NOT EXISTS (
          SELECT 1 FROM user_organizations uo
          WHERE uo.user_id = h.actor_id AND uo.org_id = orig.org_id
      )
)
SELECT (SELECT count(*) FROM null_org_events n
        WHERE n.target_org_id = n.original_org_id
          AND n.guest_id IN (SELECT guest_id FROM guest_orgs GROUP BY guest_id HAVING count(*) > 1))
           AS null_org_events_to_original,
       (SELECT count(*) FROM cleared_events) AS events_actor_cleared,
       (SELECT count(*) FROM cleared_history) AS history_actor_cleared;

\echo
\echo '== 6c. Actors outside every org of the guest (should be 0; if not, decide before cutover) =='
\echo 'Null-org events and MANUAL_EDIT / MAZMO_LINK history rows whose actor is not SITE_ADMIN and is a member'
\echo 'of none of the orgs of the guest. Decision 10 does not clear them: they stay in the original org with the'
\echo 'actor visible there. The plan assumes staff of one org never edited a guest only seen by another org.'
WITH refs AS (
    SELECT r.guest_id, m.org_id
    FROM meetup_rsvps r JOIN meetups m ON m.id = r.meetup_id
    UNION SELECT guest_id, org_id FROM organization_bans
    UNION SELECT guest_id, org_id FROM event_log WHERE guest_id IS NOT NULL AND org_id IS NOT NULL
),
outsiders AS (
    -- Actors that are not SITE_ADMIN, paired with a guest none of whose orgs they belong to.
    SELECT DISTINCT g.guest_id, u.id AS actor_id
    FROM (SELECT DISTINCT guest_id FROM refs) g
    CROSS JOIN users u
    JOIN user_roles ro ON ro.id = u.role_id
    WHERE ro.name <> 'SITE_ADMIN'
      AND NOT EXISTS (
          SELECT 1 FROM refs
          JOIN user_organizations uo ON uo.org_id = refs.org_id AND uo.user_id = u.id
          WHERE refs.guest_id = g.guest_id
      )
)
SELECT (SELECT count(*) FROM event_log e
        JOIN outsiders o ON o.guest_id = e.guest_id AND o.actor_id = e.actor_id
        WHERE e.org_id IS NULL) AS null_org_events_outside_actor,
       (SELECT count(*) FROM guest_displayname_history h
        JOIN outsiders o ON o.guest_id = h.guest_id AND o.actor_id = h.actor_id
        WHERE h.source IN ('MANUAL_EDIT', 'MAZMO_LINK')) AS history_rows_outside_actor;

\echo
\echo '== 7. Profiles of guests without mazmo_user_id (informational) =='
\echo 'guest_mazmo_profile rows whose guest has mazmo_user_id NULL. mazmo_profiles is keyed by account, so the'
\echo 'migration drops them. Orphans among them are already counted in 2a (profiles).'
SELECT count(*) AS profiles_without_account,
       count(*) FILTER (WHERE p.guest_id NOT IN (
           SELECT r.guest_id FROM meetup_rsvps r
           UNION SELECT guest_id FROM organization_bans
           UNION SELECT guest_id FROM event_log WHERE guest_id IS NOT NULL AND org_id IS NOT NULL
       )) AS of_which_orphans
FROM guest_mazmo_profile p
JOIN guests g ON g.id = p.guest_id
WHERE g.mazmo_user_id IS NULL;
