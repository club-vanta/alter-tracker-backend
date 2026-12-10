"""Phone normalization (app.services.phone)."""

import pytest

from app.services.phone import InvalidPhoneError, mask_phone, normalize_phone


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("011 15 4444-5555", "+5491144445555"),
        ("11 15 4444-5555", "+5491144445555"),
        ("+54 11 4444-5555", "+5491144445555"),
        ("+54 9 11 4444-5555", "+5491144445555"),
        ("+5491 1 4444  5555", "+5491144445555"),
        ("0351 15 444-5555", "+5493514445555"),
        # What the site's Worker sends: the country code glued to the national number (task C3).
        ("+540111544445555", "+5491144445555"),
        ("+34 612 34 56 78", "+34612345678"),
        ("+1 415 555 2671", "+14155552671"),
    ],
)
def test_normalize_phone_accepts_common_forms(raw: str, expected: str):
    """WHY: The same person writes their number many ways; it must match one stored E.164 value."""
    assert normalize_phone(raw) == expected


@pytest.mark.parametrize("raw", ["15 4444-5555", "1234", "abc", "", "0800 333 4444"])
def test_normalize_phone_rejects(raw: str):
    """WHY: A number staff cannot reach on WhatsApp is no use; reject it instead of storing it."""
    with pytest.raises(InvalidPhoneError):
        normalize_phone(raw)


def test_mask_phone_keeps_prefix_and_last_four():
    """WHY: Logs and audit reasons must never carry the full number."""
    assert mask_phone("+5491144445555") == "+549******5555"
