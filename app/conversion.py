"""Convert an amount with a saved rate. Pure calculations: no HTTP, no database.

A rate says how much Birr one unit of the foreign currency is worth, so:
    foreign to ETB: amount × rate
    ETB to foreign: amount ÷ rate
"""

from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Literal

MAX_AMOUNT = Decimal("1000000000")

Direction = Literal["to_etb", "from_etb"]


class InvalidAmount(ValueError):
    """The amount cannot be converted. The message never includes the amount."""


def check_amount(amount: Decimal, from_minor_units: int) -> None:
    """Refuse amounts that are not positive, too large or too precise."""
    if not amount.is_finite():
        raise InvalidAmount("Must be a number")
    if amount <= 0:
        raise InvalidAmount("Must be greater than 0")
    if amount > MAX_AMOUNT:
        raise InvalidAmount("Must be at most 1000000000")
    # The exponent counts decimal places: Decimal("1.25") is 125 × 10^-2.
    decimal_places = max(0, -amount.as_tuple().exponent)
    if decimal_places > from_minor_units:
        raise InvalidAmount(
            f"Must have at most {from_minor_units} decimal places for this currency"
        )


def convert(
    amount: Decimal, rate: Decimal, direction: Direction, to_minor_units: int
) -> Decimal:
    """Convert, then round the final result once, half up.

    Nothing before the final step is rounded, so no error builds up.
    """
    if rate <= 0:
        raise ValueError("A rate must be greater than 0")
    # Python's default is 28 significant digits, but the largest amount times
    # the largest rate has 30. Use more, so the multiplication is always exact
    # and only the final step rounds.
    with localcontext() as context:
        context.prec = 50
        exact = amount * rate if direction == "to_etb" else amount / rate
        # Decimal("0.01") for 2 minor units, Decimal("1") for 0.
        step = Decimal(1).scaleb(-to_minor_units)
        return exact.quantize(step, rounding=ROUND_HALF_UP)
