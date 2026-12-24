"""
Sync service - orchestrates the full guest list refresh for a specific
meetup (sync_guests), and the Mazmo data refresh for every linked guest
of one organization (refresh_mazmo_guests).

Guests are per organization: both work only on the guests of their own
org (the meetup's org, or the org being refreshed) and never propagate a
name to the guest of another org with the same Mazmo account. The Mazmo
profile is per account and shared by every org.

Kept separate from the router so the logic can be unit-tested or called from
a scheduled job in the future without going through HTTP.

Upsert strategy
---------------
Guest table:
  INSERT ... ON CONFLICT (org_id, mazmo_user_id) DO UPDATE SET displayname = ...
  WHERE guests.displayname IS DISTINCT FROM EXCLUDED.displayname
  RETURNING id, displayname, (xmax = 0) AS was_insert - atomic against
  concurrent syncs of different meetups of the org sharing the same
  guest. Only displayname is ever updated; mazmo_handle and other
  identity fields never change via sync. Every row that appears in
  RETURNING (new insert or real displayname change) gets a
  GuestDisplaynameHistory row. Rows where was_insert is False (an
  existing guest's value changed) also get an
  EventLog(GUEST_DISPLAYNAME_CHANGED) with the org's org_id - a brand new
  guest's first value is not a "change" worth an audit event.

MeetupRsvp table:
  INSERT ... ON CONFLICT (meetup_id, guest_id) DO UPDATE - updates rsvp_time and
  reactivates cancelled RSVPs. NEVER touches check-in fields (has_arrived,
  arrival_time, arrival_order, checked_in_by_id, checked_in_by_token_id),
  payment fields (has_paid, paid_at, paid_by_id, paid_by_token_id), or
  guest_type. New rows are source=MAZMO; on conflict a WEB
  RSVP becomes MAZMO (Mazmo now lists the guest) and a WALKIN one stays
  WALKIN. Only MAZMO RSVPs missing from Mazmo's list get cancelled: WALKIN
  and WEB RSVPs never come from Mazmo.

MazmoProfile table:
  INSERT ... ON CONFLICT (mazmo_user_id) DO UPDATE - unconditional,
  unlike the Guest table's displayname upsert: every account in the sync
  batch gets its row refreshed (avatar_url, age, gender, pronoun,
  mazmo_suspended, mazmo_banned, mazmo_deleted, synced_at) on every sync,
  whether or not its displayname changed - these fields can change
  independently of displayname. Keyed by the Mazmo account, so syncs of
  several orgs with the same account share one row.

Both batch upserts insert their rows ordered by mazmo_user_id, so two
concurrent syncs (of different orgs on mazmo_profiles, or of the same org
on guests) lock the rows they share in the same order within each
statement. Each upsert runs as two statements (live accounts, then
anonymized ones), so a deadlock is still possible when Mazmo anonymizes
an account between the two syncs' fetches; Postgres then aborts one of
them and that sync can simply be retried.

Accounts Mazmo anonymized (is_anonymized(): deleted, or banned with
a hashed name) come back with a hashed displayname and cleared profile
fields. For them the Guest upsert only inserts (and restores a name an
older sync already replaced with the hash), and the MazmoProfile
upsert only updates the account flags and synced_at.

Both upserts live in module-level functions (upsert_guest_displaynames,
write_mazmo_profiles) so refresh_mazmo_guests and the guests router reuse
them as is. Neither commits: the caller owns the transaction.

Transactions and the org lock
-----------------------------
The meetup sync fetches from Mazmo first, without any lock (it can take
seconds). Then it takes the org's advisory lock (app.services.org_lock)
and writes guests, profiles and RSVPs in one transaction, which its single
commit ends, releasing the lock. A merge, a phone change or an approval of
the same org therefore never sees half a sync. The event details refresh
commits on its own afterwards, outside the lock.

refresh_mazmo_guests writes guests and profiles in one commit too, but
without the lock: its upsert is keyed by (org_id, mazmo_user_id) and it
never touches RSVPs.
"""

import uuid
from collections.abc import Set as AbstractSet
from datetime import UTC, datetime

import structlog
from sqlalchemy import case, literal_column
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlmodel import Session, col, func, select

from app.core.config import Settings
from app.domain_types import MazmoUserId
from app.models.models import (
    EventLog,
    EventType,
    Guest,
    GuestDisplaynameHistory,
    GuestDisplaynameSource,
    MazmoProfile,
    Meetup,
    MeetupRsvp,
    RsvpSource,
)
from app.schemas import GuestMazmoRefreshResponse, MazmoRsvpEntry, MazmoUserEntry, SyncResponse
from app.schemas.mazmo import is_anonymized
from app.services.mazmo import MazmoAPIError, MazmoClient, MazmoNetworkError
from app.services.org_lock import lock_org

log = structlog.get_logger(__name__)


class GuestSyncer:
    """
    Orchestrates a full guest list refresh from Mazmo for a specific meetup.

    Each method has a single responsibility and can be tested in isolation.
    Call `sync()` to run the full pipeline.
    """

    def __init__(self, session: Session, settings: Settings, meetup: Meetup) -> None:
        self._session = session
        self._settings = settings
        self._meetup = meetup

    # ── Public entry point ────────────────────────────────────────────────────

    async def sync(self) -> SyncResponse:
        """Run the full sync pipeline, refresh the event details and return a summary."""
        result = await self._sync_rsvps()
        await self._refresh_event_details()
        return result

    async def _sync_rsvps(self) -> SyncResponse:
        """
        Fetch RSVPs and users from Mazmo, then upsert guests, profiles and
        RSVPs under the org lock in a single transaction.

        The fetch runs before the lock: Mazmo can be slow, and the lock
        would stall every other guest write of the org meanwhile.
        """
        rsvps, user_details = await self._fetch_from_mazmo()

        if not rsvps:
            log.warning("Mazmo returned zero RSVPs", meetup_id=str(self._meetup.id))
            return SyncResponse(
                inserted=0,
                skipped=0,
                total_in_db=self._count_rsvps(),
            )

        guests_to_insert = self._build_guests(rsvps, user_details)

        if not guests_to_insert:
            log.warning("All RSVPs lacked user detail - nothing inserted.")
            return SyncResponse(
                inserted=0,
                skipped=len(rsvps),
                total_in_db=self._count_rsvps(),
            )

        # Everything from here to the commit is one transaction under the
        # org lock, released by that commit.
        lock_org(self._session, self._meetup.org_id)
        # Guests must be upserted (and their internal ids resolved) before
        # RSVPs can be built, since MeetupRsvp.guest_id is now the internal
        # UUID, not the raw mazmo_user_id. The id map is read inside the
        # lock, so it reflects any merge that finished before it.
        self._upsert_guests(guests_to_insert, _anonymized_ids(user_details))
        guest_id_map = self._fetch_guest_id_map(list(rsvps.keys()))
        write_mazmo_profiles(self._session, user_details, datetime.now(UTC))
        rsvps_to_upsert = self._build_rsvps(rsvps, user_details, guest_id_map)
        inserted = self._upsert_rsvps(rsvps_to_upsert)
        self._update_cancelled_rsvps(guest_id_map)

        total = self._count_rsvps()
        self._session.commit()

        log.info(
            "Sync complete",
            meetup_id=str(self._meetup.id),
            inserted=inserted,
            total_in_db=total,
        )
        return SyncResponse(inserted=inserted, skipped=0, total_in_db=total)

    # ── Private methods ───────────────────────────────────────────────────────

    async def _fetch_from_mazmo(
        self,
    ) -> tuple[dict[MazmoUserId, MazmoRsvpEntry], dict[MazmoUserId, MazmoUserEntry]]:
        """
        Step 1 & 2: Fetch RSVPs and user details from the Mazmo API.
        Returns both as a tuple so they can be used together by the caller.
        """
        async with MazmoClient(self._settings) as client:
            rsvps = await client.fetch_rsvps(self._meetup.mazmo_meetup_url)
            user_details = await client.fetch_users(list(rsvps.keys()))
        # Only accounts we asked for, as in refresh_mazmo_guests: an unexpected
        # extra entry must not create a guest or a profile.
        user_details = {mazmo_user_id: user for mazmo_user_id, user in user_details.items() if mazmo_user_id in rsvps}
        log.info(
            "Fetched RSVPs from Mazmo",
            rsvp_count=len(rsvps),
            meetup_id=str(self._meetup.id),
        )
        return rsvps, user_details

    async def _refresh_event_details(self) -> None:
        """
        Refresh the meetup's date, cover and excerpt from the Mazmo thread.

        Decoration, not core data: a Mazmo failure here is logged and the
        RSVP sync still succeeds with the values already stored.
        """
        try:
            async with MazmoClient(self._settings) as client:
                details = await client.fetch_event_details(self._meetup.mazmo_meetup_url)
        except (MazmoNetworkError, MazmoAPIError) as exc:
            log.warning("Could not refresh event details", meetup_id=str(self._meetup.id), error=str(exc))
            return

        self._meetup.date = details.date
        self._meetup.cover_url = details.cover_url
        self._meetup.excerpt = details.excerpt
        self._session.add(self._meetup)
        self._session.commit()

    def _build_guests(
        self,
        rsvps: dict[MazmoUserId, MazmoRsvpEntry],
        user_details: dict[MazmoUserId, MazmoUserEntry],
    ) -> list[Guest]:
        """
        Build Guest model instances (identity only) of the meetup's org
        from Mazmo data. Skips any RSVP whose user details couldn't be
        fetched.
        """
        guests: list[Guest] = []
        for user_id in rsvps:
            user = user_details.get(user_id)
            if user is None:
                log.warning("No user detail found for mazmo_user_id=%d - skipping", user_id)
                continue
            guests.append(
                Guest(
                    org_id=self._meetup.org_id,
                    mazmo_user_id=user_id,
                    mazmo_handle=user.username,
                    displayname=user.displayname,
                )
            )
        return guests

    def _fetch_guest_id_map(self, mazmo_user_ids: list[MazmoUserId]) -> dict[MazmoUserId, uuid.UUID]:
        """
        Resolve mazmo_user_id -> internal guest.id of the meetup's org for
        a batch of Mazmo IDs. Guests of other orgs with the same accounts
        are left out.

        Must run AFTER _upsert_guests, so it covers both guests that
        already existed and ones just inserted by that upsert.
        """
        rows = self._session.exec(
            select(Guest.mazmo_user_id, Guest.id)
            .where(Guest.org_id == self._meetup.org_id)
            .where(Guest.mazmo_user_id.in_(mazmo_user_ids))  # type: ignore[union-attr]
        ).all()
        # Guest.mazmo_user_id is nullable at the type level (manual guests have
        # none), but every row here matched the .in_() filter above, so it can
        # never actually be None - the guard just satisfies the type checker.
        return {MazmoUserId(mazmo_user_id): guest_id for mazmo_user_id, guest_id in rows if mazmo_user_id is not None}

    def _build_rsvps(
        self,
        rsvps: dict[MazmoUserId, MazmoRsvpEntry],
        user_details: dict[MazmoUserId, MazmoUserEntry],
        guest_id_map: dict[MazmoUserId, uuid.UUID],
    ) -> list[MeetupRsvp]:
        """
        Build MeetupRsvp model instances from Mazmo data.
        Skips any RSVP whose user details couldn't be fetched.
        """
        result: list[MeetupRsvp] = []
        for user_id, rsvp in rsvps.items():
            if user_id not in user_details:
                continue
            guest_id = guest_id_map.get(user_id)
            if guest_id is None:
                log.warning("No internal guest id found for mazmo_user_id=%d after upsert - skipping", user_id)
                continue
            result.append(
                MeetupRsvp(
                    meetup_id=self._meetup.id,
                    guest_id=guest_id,
                    org_id=self._meetup.org_id,
                    rsvp_time=rsvp.joinedAt,
                    cancelled_rsvp=False,
                )
            )
        return result

    def _upsert_guests(self, guests: list[Guest], anonymized_ids: AbstractSet[MazmoUserId] = frozenset()) -> None:
        """See upsert_guest_displaynames; upserts into the meetup's org."""
        upsert_guest_displaynames(self._session, self._meetup.org_id, guests, anonymized_ids)

    def _upsert_rsvps(self, rsvps: list[MeetupRsvp]) -> int:
        """
        Upsert RSVPs via Postgres ON CONFLICT DO UPDATE.
        Updates rsvp_time and reactivates cancelled RSVPs.
        NEVER touches check-in or payment fields.

        New rows are source=MAZMO (the model default). An existing WEB RSVP
        becomes MAZMO, since Mazmo now lists the guest; WALKIN stays WALKIN.
        Flushes without committing: _sync_rsvps owns the transaction.
        """
        if not rsvps:
            return 0

        rows = [
            r.model_dump(
                exclude={
                    "guest",
                    "meetup",
                    "has_arrived",
                    "arrival_time",
                    "arrival_order",
                    "checked_in_by_id",
                    "checked_in_by_token_id",
                    "has_paid",
                    "paid_at",
                    "paid_by_id",
                    "paid_by_token_id",
                }
            )
            for r in rsvps
        ]
        count_before = self._count_rsvps()

        # The sa.Table, not MeetupRsvp.source: see upsert_guest_displaynames.
        table = MeetupRsvp.__table__  # type: ignore[attr-defined]
        stmt = pg_insert(MeetupRsvp).values(rows)
        stmt = stmt.on_conflict_do_update(
            index_elements=["meetup_id", "guest_id"],
            set_={
                "rsvp_time": stmt.excluded.rsvp_time,
                "cancelled_rsvp": False,  # Re-RSVP reactivates
                "source": case(
                    (table.c.source == RsvpSource.WEB.value, RsvpSource.MAZMO.value),
                    else_=table.c.source,
                ),
            },
        )
        self._session.exec(stmt)  # type: ignore[arg-type]
        self._session.flush()

        return self._count_rsvps() - count_before

    def _update_cancelled_rsvps(self, guest_id_map: dict[MazmoUserId, uuid.UUID]) -> None:
        """
        Flip `cancelled_rsvp` for RSVPs whose status changed FOR THIS MEETUP.
        - RSVPs whose guest is not in guest_id_map.values() (i.e. not in
          the latest Mazmo fetch) are marked as cancelled.
        Only writes rows where the status actually changed. Flushes without
        committing: _sync_rsvps owns the transaction.

        Only MAZMO RSVPs are checked. WALKIN (added by staff at the door)
        and WEB (approved from the website) RSVPs do not come from Mazmo, so
        their absence from Mazmo's list says nothing about whether they
        cancelled. add-walkin refuses to create a walk-in over an existing
        RSVP row, so a walk-in row never started out as a Mazmo RSVP.
        """
        current_guest_ids = set(guest_id_map.values())
        all_rsvps = self._session.exec(
            select(MeetupRsvp)
            .where(MeetupRsvp.meetup_id == self._meetup.id)
            .where(MeetupRsvp.source == RsvpSource.MAZMO.value)
        ).all()
        changed = 0
        for rsvp in all_rsvps:
            should_be_cancelled = rsvp.guest_id not in current_guest_ids
            if rsvp.cancelled_rsvp != should_be_cancelled:
                rsvp.cancelled_rsvp = should_be_cancelled
                self._session.add(rsvp)
                changed += 1

        if changed:
            self._session.flush()
            log.info(
                "Updated cancelled_rsvp status for %d RSVP(s) in meetup %s",
                changed,
                self._meetup.id,
            )

    def _count_rsvps(self) -> int:
        """Returns the current total number of RSVPs for this meetup."""
        return self._session.exec(
            select(func.count()).select_from(MeetupRsvp).where(MeetupRsvp.meetup_id == self._meetup.id)
        ).one()


# ── Shared upserts (used by the meetup sync and the all-guests refresh) ───────


def upsert_guest_displaynames(
    session: Session,
    org_id: uuid.UUID,
    guests: list[Guest],
    anonymized_ids: AbstractSet[MazmoUserId] = frozenset(),
) -> None:
    """
    Upsert the guests of org_id via Postgres ON CONFLICT
    (org_id, mazmo_user_id) DO UPDATE, atomic against concurrent syncs of
    different meetups of the org sharing the same guest. Every row is
    written with org_id, whatever the Guest instances carry, so a guest
    of another org with the same Mazmo account is never touched.

    Only displayname is ever updated on conflict - mazmo_handle and
    other identity fields are immutable via sync. Guests whose
    displayname is unchanged are excluded by the WHERE clause and
    never appear in RETURNING, so they get no history/event row.

    Every row that DOES appear in RETURNING gets a
    GuestDisplaynameHistory row with source=SYNC. Only rows where
    was_insert is False (the guest already existed) additionally
    get an EventLog(GUEST_DISPLAYNAME_CHANGED) with org_id - a brand
    new guest's first displayname is not a "change".

    Guests in anonymized_ids (accounts Mazmo anonymized) are only
    inserted, never updated: Mazmo replaces their displayname with a
    hash, which must not overwrite the real name. Guests that already
    got that hash stored get their last real name back - see
    _restore_names_hidden_by_hash.

    Flushes without committing: the caller owns the transaction.
    """
    if not guests:
        return

    # Ordered by mazmo_user_id so concurrent upserts lock shared rows in
    # the same order.
    ordered = sorted(guests, key=lambda g: g.mazmo_user_id or 0)
    live = [g for g in ordered if g.mazmo_user_id not in anonymized_ids]
    anonymized = [g for g in ordered if g.mazmo_user_id in anonymized_ids]

    # Referencing the underlying sa.Table (Guest.__table__) instead of
    # Guest.displayname/Guest.id directly: SQLModel's class-level field
    # annotations describe the Pydantic instance type (str, uuid.UUID)
    # for basedpyright's benefit, not the SQLAlchemy Column - using them
    # directly in a Core where=/returning() clause type-checks as "str
    # has no attribute is_distinct_from". Guest.__table__ itself has no
    # static stub either, hence the one type: ignore below.
    table = Guest.__table__  # type: ignore[attr-defined]

    if live:
        stmt = pg_insert(Guest).values(_guest_rows(org_id, live))
        stmt = stmt.on_conflict_do_update(
            index_elements=["org_id", "mazmo_user_id"],
            set_={"displayname": stmt.excluded.displayname},
            where=table.c.displayname.is_distinct_from(stmt.excluded.displayname),
        ).returning(
            table.c.id,
            table.c.displayname,
            literal_column("(xmax = 0)").label("was_insert"),
        )
        for guest_id, displayname, was_insert in session.exec(stmt).all():  # type: ignore[arg-type]
            _record_displayname(
                session,
                org_id,
                guest_id,
                displayname,
                event_reason=None if was_insert else f"Displayname changed to '{displayname[:400]}' via Mazmo sync",
            )

    if anonymized:
        stmt = (
            pg_insert(Guest)
            .values(_guest_rows(org_id, anonymized))
            .on_conflict_do_nothing(index_elements=["org_id", "mazmo_user_id"])
            .returning(table.c.id, table.c.displayname)
        )
        for guest_id, displayname in session.exec(stmt).all():  # type: ignore[arg-type]
            _record_displayname(session, org_id, guest_id, displayname, event_reason=None)
        _restore_names_hidden_by_hash(
            session,
            org_id,
            {g.mazmo_user_id: g.displayname for g in anonymized if g.mazmo_user_id is not None},
        )

    session.flush()


def _guest_rows(org_id: uuid.UUID, guests: list[Guest]) -> list[dict[str, object]]:
    """Insert values of guests, all written into org_id whatever org_id the instances carry."""
    return [{**g.model_dump(exclude={"rsvps"}), "org_id": org_id} for g in guests]


def _record_displayname(
    session: Session, org_id: uuid.UUID, guest_id: uuid.UUID, displayname: str, event_reason: str | None
) -> None:
    """
    Add a SYNC history row, plus a GUEST_DISPLAYNAME_CHANGED event of
    org_id (the guest's org) when event_reason is given.
    """
    now = datetime.now(UTC)
    session.add(
        GuestDisplaynameHistory(
            guest_id=guest_id,
            displayname=displayname,
            source=GuestDisplaynameSource.SYNC,
            actor_id=None,
            recorded_at=now,
        )
    )
    if event_reason is not None:
        session.add(
            EventLog(
                event_type=EventType.GUEST_DISPLAYNAME_CHANGED,
                org_id=org_id,
                actor_id=None,
                guest_id=guest_id,
                timestamp=now,
                reason=event_reason,
            )
        )


def _restore_names_hidden_by_hash(
    session: Session, org_id: uuid.UUID, hash_by_mazmo_id: dict[MazmoUserId, str]
) -> None:
    """
    Give back the last real displayname to the anonymized-account guests
    of org_id whose stored displayname is still Mazmo's hash.

    hash_by_mazmo_id maps each anonymized account to the hashed
    displayname Mazmo now returns for it.

    Syncs that ran before anonymized accounts were detected stored that hash like
    any rename. The guest's history still has the name it replaced, so the
    newest history value that differs from the hash is restored, recorded
    as a regular SYNC history row and audit event. Guests with no other
    value in their history are left as they are.
    """
    stored = session.exec(
        select(Guest).where(Guest.org_id == org_id).where(Guest.mazmo_user_id.in_(list(hash_by_mazmo_id)))  # type: ignore[union-attr]
    ).all()
    for guest in stored:
        if guest.mazmo_user_id is None or guest.displayname != hash_by_mazmo_id[guest.mazmo_user_id]:
            continue
        previous = session.exec(
            select(GuestDisplaynameHistory.displayname)
            .where(GuestDisplaynameHistory.guest_id == guest.id)
            .where(GuestDisplaynameHistory.displayname != guest.displayname)
            .order_by(col(GuestDisplaynameHistory.recorded_at).desc(), col(GuestDisplaynameHistory.id).desc())
            .limit(1)
        ).first()
        if previous is None:
            continue
        guest.displayname = previous
        session.add(guest)
        _record_displayname(
            session,
            org_id,
            guest.id,
            previous,
            event_reason=f"Displayname restored to '{previous[:400]}': Mazmo anonymized the account",
        )
        log.info("Restored displayname of anonymized Mazmo account", guest_id=str(guest.id))


def write_mazmo_profiles(
    session: Session, user_details: dict[MazmoUserId, MazmoUserEntry], synced_at: datetime
) -> None:
    """
    Unconditionally upsert the MazmoProfile of every account in
    user_details, keyed by mazmo_user_id, without committing: the caller
    owns the transaction. Unlike upsert_guest_displaynames, there is no
    "only if changed" gate: mazmo_suspended/age/gender/pronoun/avatar_url
    can all change independently of displayname. The profile is per
    account, not per org: every org's guest with that account reads the
    same row. The single-guest routes (create by Mazmo, link) call this
    with one entry, so there is one mapping from Mazmo data to profile.

    Rows are inserted ordered by mazmo_user_id, so syncs of different
    orgs sharing accounts lock those rows in the same order.

    For an account Mazmo anonymized (deleted, or banned with a hashed
    name) only the account flags and synced_at are updated: Mazmo clears
    avatar/age/gender/pronoun, and the last known values are more useful
    at the door than blanks. A first insert still stores what Mazmo sent.
    """
    live: list[MazmoProfile] = []
    anonymized: list[MazmoProfile] = []
    for mazmo_user_id, user in sorted(user_details.items()):
        profile = MazmoProfile(
            mazmo_user_id=mazmo_user_id,
            avatar_url=user.avatar.default if user.avatar else None,
            age=user.age,
            gender=user.gender[:32] if user.gender else None,
            pronoun=user.pronoun[:32] if user.pronoun else None,
            mazmo_suspended=user.suspended,
            mazmo_banned=user.banned,
            mazmo_deleted=user.deleted,
            synced_at=synced_at,
        )
        (anonymized if is_anonymized(user) else live).append(profile)

    for profiles, updated_columns in (
        (
            live,
            (
                "avatar_url",
                "age",
                "gender",
                "pronoun",
                "mazmo_suspended",
                "mazmo_banned",
                "mazmo_deleted",
                "synced_at",
            ),
        ),
        (anonymized, ("mazmo_suspended", "mazmo_banned", "mazmo_deleted", "synced_at")),
    ):
        if not profiles:
            continue
        stmt = pg_insert(MazmoProfile).values([p.model_dump() for p in profiles])
        stmt = stmt.on_conflict_do_update(
            index_elements=["mazmo_user_id"],
            set_={column: stmt.excluded[column] for column in updated_columns},
        )
        session.exec(stmt)  # type: ignore[arg-type]


def _anonymized_ids(user_details: dict[MazmoUserId, MazmoUserEntry]) -> set[MazmoUserId]:
    return {mazmo_user_id for mazmo_user_id, user in user_details.items() if is_anonymized(user)}


# ── Module-level convenience functions ────────────────────────────────────────


async def sync_guests(session: Session, settings: Settings, meetup: Meetup) -> SyncResponse:
    """Convenience wrapper used by the router."""
    return await GuestSyncer(session, settings, meetup).sync()


async def refresh_mazmo_guests(session: Session, settings: Settings, org_id: uuid.UUID) -> GuestMazmoRefreshResponse:
    """
    Refresh displayname and MazmoProfile for every Mazmo-linked guest of
    org_id. Guests of other orgs with the same accounts are not touched,
    and the counts cover only this org's guests.

    Covers guests synced before their MazmoProfile existed and guests who
    haven't RSVPed to a recently synced meetup. Never touches RSVPs.
    Guests that Mazmo's /users endpoint leaves out of its response are
    counted as not_found and left as they are.

    Guests and profiles are written in one commit. No org lock: the upsert
    is keyed by (org_id, mazmo_user_id) and never touches RSVPs.
    """
    rows = session.exec(
        select(Guest.mazmo_user_id, Guest.mazmo_handle)
        .where(Guest.org_id == org_id)
        .where(Guest.mazmo_user_id.is_not(None))  # type: ignore[union-attr]
    ).all()
    # One guest per account within an org (uq_guests_org_mazmo_user_id).
    handles = {MazmoUserId(mazmo_user_id): handle for mazmo_user_id, handle in rows if mazmo_user_id is not None}

    async with MazmoClient(settings) as client:
        user_details = await client.fetch_users(list(handles))
    # Only accounts we asked for: an unexpected extra entry must not
    # create a guest or a profile.
    user_details = {mazmo_user_id: user for mazmo_user_id, user in user_details.items() if mazmo_user_id in handles}

    # mazmo_handle comes from our own row, not Mazmo's response: the
    # upsert never updates it on conflict, and every guest here exists.
    upsert_guest_displaynames(
        session,
        org_id,
        [
            Guest(
                org_id=org_id,
                mazmo_user_id=mazmo_user_id,
                mazmo_handle=handles[mazmo_user_id],
                displayname=user.displayname,
            )
            for mazmo_user_id, user in user_details.items()
        ],
        _anonymized_ids(user_details),
    )
    write_mazmo_profiles(session, user_details, datetime.now(UTC))
    session.commit()

    return GuestMazmoRefreshResponse(
        total=len(handles),
        refreshed=len(user_details),
        not_found=len(handles) - len(user_details),
    )
