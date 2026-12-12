"""Telegram username normalization (app.services.telegram)."""

import pytest

from app.core.contact import CONTACT_VISIBLE, redact_event_reason
from app.models.models import EventType
from app.services.telegram import InvalidTelegramError, mask_telegram, normalize_telegram, telegram_change_reason


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("juan_perez", "juan_perez"),
        ("@Juan_Perez", "juan_perez"),
        ("  @juanp  ", "juanp"),
        ("t.me/juanp", "juanp"),
        ("https://t.me/JuanP", "juanp"),
        ("HTTP://T.ME/juanp", "juanp"),
        ("https://t.me/@juanp", "juanp"),
        # Telegram's rules do not ask for a leading letter.
        ("1juan", "1juan"),
        ("_juan", "_juan"),
        ("a" * 32, "a" * 32),
    ],
)
def test_normalize_telegram_accepts_common_forms(raw: str, expected: str):
    """WHY: People paste their handle with @, a t.me link or capitals; it must be one stored value."""
    assert normalize_telegram(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "@",
        "juan",
        "a" * 33,
        "juan perez",
        "juan-perez",
        "ju\u00e1n_perez",
        "\u212aaaaa",
        "t.me/",
        "@@juanp",
        "juan.perez",
    ],
)
def test_normalize_telegram_rejects(raw: str):
    """WHY: Telegram allows only a-z, 0-9 and _ with 5 to 32 characters; anything else reaches nobody."""
    with pytest.raises(InvalidTelegramError):
        normalize_telegram(raw)


def test_mask_telegram_keeps_first_and_last_character():
    """WHY: Logs must never carry the full handle."""
    assert mask_telegram("juanperez") == "j*******z"


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        (None, "juanp", "Telegram set to @juanp"),
        ("viejo", "juanp", "Telegram changed from @viejo to @juanp"),
        ("viejo", None, "Telegram cleared (was @viejo)"),
    ],
)
def test_telegram_change_reason_keeps_the_previous_handle(old: str | None, new: str | None, expected: str):
    """WHY: Replacing a handle must leave the old one in the audit log, to undo it by hand."""
    assert telegram_change_reason(old, new) == expected


MERGE_REASON = "Merged guest 'A' (id=1) into this guest. From absorbed: telegram @a_tg. Telegram dropped: @b_tg."


def test_merge_reason_hides_telegram_handles_from_staff():
    """WHY: A merge names the absorbed handle whole; staff must not read it."""
    token = CONTACT_VISIBLE.set(False)
    try:
        assert redact_event_reason(MERGE_REASON, EventType.GUESTS_MERGED) == (
            "Merged guest 'A' (id=1) into this guest. From absorbed: telegram [hidden]. Telegram dropped: [hidden]."
        )
    finally:
        CONTACT_VISIBLE.reset(token)


def test_merge_reason_shows_telegram_handles_to_admins():
    token = CONTACT_VISIBLE.set(True)
    try:
        assert redact_event_reason(MERGE_REASON, EventType.GUESTS_MERGED) == MERGE_REASON
    finally:
        CONTACT_VISIBLE.reset(token)
