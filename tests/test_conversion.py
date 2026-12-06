from decimal import Decimal

import pytest

from app.conversion import InvalidAmount, check_amount, convert

D = Decimal


# Calculation, in both directions


def test_foreign_to_etb_multiplies():
    assert convert(D("100.00"), D("160.000000"), "to_etb", 2) == D("16000.00")


def test_etb_to_foreign_divides():
    assert convert(D("16000.00"), D("160.000000"), "from_etb", 2) == D("100.00")


def test_uses_every_digit_of_the_rate():
    # 100 × 161.4631 = 16146.31 exactly. A rate cut to 161.46 would give 16146.00.
    assert convert(D("100.00"), D("161.463100"), "to_etb", 2) == D("16146.31")


# Rounding


def test_rounds_half_up():
    # 1 × 0.125 = 0.125, exactly halfway. Half up gives 0.13.
    # Python's default, half even ("banker's rounding"), would give 0.12.
    assert convert(D("1.00"), D("0.125000"), "to_etb", 2) == D("0.13")


def test_rounds_just_below_half_down():
    assert convert(D("1.00"), D("0.124999"), "to_etb", 2) == D("0.12")


@pytest.mark.parametrize(
    ("to_minor_units", "expected"),
    [
        (0, D("977")),  # Like JPY. 1000 ÷ 1.023456 = 977.08...
        (2, D("977.08")),
        (3, D("977.082")),  # Like KWD.
    ],
)
def test_uses_the_target_currencys_decimal_places(to_minor_units, expected):
    result = convert(D("1000.00"), D("1.023456"), "from_etb", to_minor_units)

    assert result == expected
    assert -result.as_tuple().exponent == to_minor_units  # "977", not "977.00".


# Very small and very large amounts


def test_a_very_small_amount_can_round_to_zero():
    # 1 santim ÷ 161.4631 = 0.0000619... USD, which is 0.00 to the cent.
    assert convert(D("0.01"), D("161.463100"), "from_etb", 2) == D("0.00")


def test_the_smallest_amount_that_rounds_to_one_cent():
    # 0.005 USD rounds up to 0.01, and 0.80 ETB ÷ 161.4631 ≈ 0.004955 does not.
    assert convert(D("0.81"), D("161.463100"), "from_etb", 2) == D("0.01")
    assert convert(D("0.80"), D("161.463100"), "from_etb", 2) == D("0.00")


def test_the_largest_amount_and_rate_stay_exact():
    # The largest amount times the largest rate NUMERIC(18, 6) can hold.
    # Exactly: 10^21 - 10^10 - 1000 + 0.00000001, which rounds to the cent below.
    result = convert(D("999999999.99"), D("999999999999.999999"), "to_etb", 2)
    assert result == D("999999999989999999000.00")


def test_refuses_a_rate_of_zero():
    with pytest.raises(ValueError):
        convert(D("1.00"), D("0"), "from_etb", 2)


# Checking the amount


@pytest.mark.parametrize(
    ("amount", "minor_units"),
    [
        (D("0.01"), 2),
        (D("1000000000"), 2),  # The largest allowed.
        (D("1000000000.00"), 2),
        (D("5"), 2),  # Fewer decimal places is fine.
        (D("1E+2"), 0),  # 100, written another way.
        (D("1.234"), 3),  # Like KWD.
    ],
)
def test_accepts_valid_amounts(amount, minor_units):
    check_amount(amount, minor_units)


@pytest.mark.parametrize(
    ("amount", "minor_units"),
    [
        (D("0"), 2),
        (D("-1.00"), 2),
        (D("1000000000.01"), 2),
        (D("1.001"), 2),  # USD has cents, not tenths of a cent.
        (D("1.5"), 0),  # JPY has no decimal places.
        (D("100.0"), 0),  # Even a zero after the point is one too many.
        (D("NaN"), 2),
        (D("Infinity"), 2),
    ],
)
def test_refuses_invalid_amounts(amount, minor_units):
    with pytest.raises(InvalidAmount):
        check_amount(amount, minor_units)
