"""
Telegram usernames: normalization and masking for logs.

Every handle the backend stores goes through normalize_telegram, so
"@JuanP", "t.me/juanp" and "juanp" are one value. The rules are Telegram's
own (account.checkUsername in core.telegram.org): a-z (case-insensitive),
0-9 and underscores, 5 to 32 characters.

A space inside the text is not removed: it makes the value invalid, since
gluing the words could point to someone else.
"""

import re

_LINK_PREFIX = re.compile(r"^(https?://)?t\.me/", re.IGNORECASE)
_USERNAME = re.compile(r"^[a-z0-9_]{5,32}$")


class InvalidTelegramError(ValueError):
    """The text is not a Telegram username."""


def normalize_telegram(raw: str) -> str:
    """Return raw as a lowercase username without @ or t.me link, or raise InvalidTelegramError."""
    username = _LINK_PREFIX.sub("", raw.strip()).removeprefix("@")
    # Checked before lowercasing: some non-ASCII letters lowercase to ASCII (the Kelvin sign to "k").
    if not username.isascii():
        raise InvalidTelegramError(raw)
    username = username.lower()
    if not _USERNAME.fullmatch(username):
        raise InvalidTelegramError(raw)
    return username


def mask_telegram(username: str) -> str:
    """Keep the first and last characters, one * for each one between ("j*******z")."""
    return username[0] + "*" * (len(username) - 2) + username[-1]


def telegram_change_reason(old: str | None, new: str | None) -> str:
    """GUEST_TELEGRAM_CHANGED reason, with the previous handle so an admin can undo it by hand."""
    if new is None:
        return f"Telegram cleared (was @{old})"
    if old is None:
        return f"Telegram set to @{new}"
    return f"Telegram changed from @{old} to @{new}"
