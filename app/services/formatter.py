"""Currency formatting utilities."""

import os
from dotenv import load_dotenv

load_dotenv()


def get_locale_country() -> str:
    """Get the configured locale country from environment."""
    return os.getenv("LOCALE_COUNTRY", "en_AU")


def format_currency_amount(
    amount: float | None,
    currency: str = "USD",
    locale_str: str | None = None,
) -> str | None:
    """Format a currency amount without currency symbol.

    Uses locale-aware formatting for decimals and thousands separators.
    Reads LOCALE_COUNTRY from .env if locale_str is not provided.

    Args:
        amount: The monetary amount to format.
        currency: Currency code (used for determining decimal places).
        locale_str: Optional locale override (e.g., "en_AU", "en_US").

    Returns:
        Formatted number string without currency symbol, or None.

    Examples:
        >>> format_currency_amount(626.49, "USD", "en_AU")
        '626.49'
        >>> format_currency_amount(1234567.89, "AUD", "en_AU")
        '1,234,567.89'
    """
    if amount is None:
        return None

    if locale_str is None:
        locale_str = get_locale_country()

    # JPY has no decimal places
    if currency == "JPY":
        decimals = 0
    # KWD, BHD, JOD, KWD, OMR have 3 decimal places
    elif currency in ("KWD", "BHD", "JOD", "OMR", "KWD"):
        decimals = 3
    else:
        decimals = 2

    # Australian and US locales use ',' for thousands and '.' for decimals
    if locale_str in ("en_AU", "en_US", "en_GB"):
        formatted = f"{amount:,.{decimals}f}"
    # European locales use '.' for thousands and ',' for decimals
    elif locale_str in ("de_DE", "fr_FR", "es_ES", "it_IT"):
        formatted = (
            f"{amount:,.{decimals}f}".replace(",", "X")
            .replace(".", ",")
            .replace("X", ".")
        )
    else:
        formatted = f"{amount:,.{decimals}f}"

    return formatted


def strip_currency_from_value(value: str | None) -> str | None:
    """Strip trailing currency code from a formatted value string.

    Removes trailing 3-letter currency codes (e.g., '626.49USD' -> '626.49').

    Args:
        value: Value string that may have a trailing currency code.

    Returns:
        Value string with currency code removed, or None.
    """
    if value is None:
        return None
    import re

    return re.sub(r"[A-Z]{3}$", "", value.strip())
