from decimal import Decimal

import pytest

from app.conversion import InvalidAmount, check_amount, convert
from app.errors import ApiError
from app.rates import _foreign_currency_and_direction

D = Decimal

# Every rate in this file is made up. 123.4567 is not a real NBE rate.


# Calculation, in both directions


def test_foreign_to_etb_multiplies():
    assert convert(D("100.00"), D("160.000000"), "to_etb", 2) == D("16000.00")


def test_etb_to_foreign_divides():
    assert convert(D("16000.00"), D("160.000000"), "from_etb", 2) == D("100.00")


def test_uses_every_digit_of_the_rate():
    # 100 × 123.4567 = 12345.67 exactly. A rate cut to 123.45 would give 12345.00.
    assert convert(D("100.00"), D("123.456700"), "to_etb", 2) == D("12345.67")


# Rounding


def test_rounds_half_up():
    # 1 × 0.125 = 0.125, exactly halfway. Half up gives 0.13.
    # Python's default, half even ("banker's rounding"), would give 0.12.
    assert convert(D("1.00"), D("0.125000"), "to_etb", 2) == D("0.13")


def test_rounds_half_up_from_etb_too():
    # 1 ÷ 8 = 0.125 exactly, so ETB to foreign also rounds the half up.
    assert convert(D("1.00"), D("8.000000"), "from_etb", 2) == D("0.13")


def test_rounds_half_up_to_a_whole_unit():
    # 2.5 ÷ 5 = 0.5 exactly. With 0 decimal places, like JPY, that becomes 1.
    assert convert(D("2.50"), D("5.000000"), "from_etb", 0) == D("1")


def test_converting_there_and_back_returns_the_amount_when_exact():
    # 100 × 123.4567 = 12345.67, and 12345.67 ÷ 123.4567 = 100 exactly.
    there = convert(D("100.00"), D("123.456700"), "to_etb", 2)
    assert convert(there, D("123.456700"), "from_etb", 2) == D("100.00")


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
    # 1 santim ÷ 123.4567 = 0.0000810... USD, which is 0.00 to the cent.
    assert convert(D("0.01"), D("123.456700"), "from_etb", 2) == D("0.00")


def test_the_smallest_amount_that_rounds_to_one_cent():
    # 0.005 USD rounds up to 0.01, and 0.61 ETB ÷ 123.4567 ≈ 0.004941 does not.
    assert convert(D("0.62"), D("123.456700"), "from_etb", 2) == D("0.01")
    assert convert(D("0.61"), D("123.456700"), "from_etb", 2) == D("0.00")


def test_the_largest_amount_and_rate_stay_exact():
    # The largest amount times the largest rate NUMERIC(18, 6) can hold.
    # Exactly: 10^21 - 10^10 - 1000 + 0.00000001, which rounds to the cent below.
    result = convert(D("999999999.99"), D("999999999999.999999"), "to_etb", 2)
    assert result == D("999999999989999999000.00")


@pytest.mark.parametrize("rate", [D("0"), D("-123.456700")])
def test_refuses_a_rate_that_is_not_positive(rate):
    with pytest.raises(ValueError):
        convert(D("1.00"), rate, "from_etb", 2)


def test_refuses_floats():
    # Money is never a float: 0.1 as a float is 0.1000000000000000055...
    with pytest.raises(TypeError):
        convert(0.1, D("123.456700"), "to_etb", 2)
    with pytest.raises(TypeError):
        convert(D("1.00"), 123.4567, "to_etb", 2)


# Which pairs can be converted


@pytest.mark.parametrize(
    ("from_", "to", "expected"),
    [
        ("USD", "ETB", ("USD", "to_etb")),
        ("ETB", "USD", ("USD", "from_etb")),
        ("JPY", "ETB", ("JPY", "to_etb")),
    ],
)
def test_finds_the_foreign_currency_and_direction(from_, to, expected):
    assert _foreign_currency_and_direction(from_, to) == expected


@pytest.mark.parametrize(("from_", "to"), [("ETB", "ETB"), ("USD", "EUR")])
def test_one_side_must_be_etb_and_the_other_foreign(from_, to):
    with pytest.raises(ApiError) as error:
        _foreign_currency_and_direction(from_, to)

    assert error.value.status_code == 422
    assert error.value.details["fields"][0]["field"] == "query.to"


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
