"""Single source of truth for payable VPN plans."""
from decimal import Decimal, InvalidOperation

# Clients only choose a price exposed by the bot; arbitrary URL amounts are rejected.
PLAN_DAYS_BY_AMOUNT: dict[Decimal, int] = {
    Decimal("100.00"): 30,
    Decimal("250.00"): 90,
    Decimal("900.00"): 365,
}
VALID_PLAN_DAYS = frozenset(PLAN_DAYS_BY_AMOUNT.values())


def days_for_payment_amount(amount: object) -> int | None:
    """Return the paid period only for an exact known plan price."""
    try:
        value = Decimal(str(amount))
        cents = value.quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not value.is_finite() or value != cents:
        return None
    return PLAN_DAYS_BY_AMOUNT.get(cents)