"""
Phone numbers: normalization to E.164 and masking for logs.

Every phone the backend stores goes through normalize_phone, so the same
number written two ways ("011 15 4444-5555", "+54 9 11 4444-5555") is one
value and the per-org UNIQUE on guests.phone catches it.

Argentine numbers are always stored as mobiles (+549...): WhatsApp only
finds the account with the 9, and without it the UNIQUE would let
+5411... and +54911... through as two numbers. A number given without the
9 gets it added, and must then be a valid mobile.
"""

import phonenumbers
from phonenumbers import NumberParseException, PhoneNumberFormat, PhoneNumberType

DEFAULT_REGION = "AR"
ARGENTINA_COUNTRY_CODE = 54


class InvalidPhoneError(ValueError):
    """The text is not a phone number staff can write to."""


def normalize_phone(raw: str) -> str:
    """Return raw as E.164, with Argentine numbers as +549 mobiles, or raise InvalidPhoneError."""
    try:
        number = phonenumbers.parse(raw, DEFAULT_REGION)
    except NumberParseException as exc:
        raise InvalidPhoneError(raw) from exc
    if not phonenumbers.is_valid_number(number):
        raise InvalidPhoneError(raw)

    if number.country_code == ARGENTINA_COUNTRY_CODE and not str(number.national_number).startswith("9"):
        number = phonenumbers.parse(f"+549{number.national_number}")
        if not phonenumbers.is_valid_number(number) or phonenumbers.number_type(number) != PhoneNumberType.MOBILE:
            raise InvalidPhoneError(raw)

    return phonenumbers.format_number(number, PhoneNumberFormat.E164)


def mask_phone(e164: str) -> str:
    """Keep the first 4 and last 4 characters, one * for each one between ("+549******5555")."""
    return e164[:4] + "*" * (len(e164) - 8) + e164[-4:]
