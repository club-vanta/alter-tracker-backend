"""Telegram username normalization (app.services.telegram)."""

import pytest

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
    ["", "@", "juan", "a" * 33, "juan perez", "juan-perez", "juán_perez", "t.me/", "@@juanp", "juan.perez"],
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
