import json
from decimal import Decimal

import pytest

# Files that should look exactly like a successful reply from the feed.
VALID_REPLIES = [
    "usd_rates",
    "usd_rates_changed",
    "jpy_rates",
    "weekend_request",
    "no_rates",
]


@pytest.mark.parametrize("name", VALID_REPLIES)
def test_made_up_reply_has_the_feed_shape(frankfurter_response, name):
    rows = json.loads(frankfurter_response(name), parse_float=Decimal)

    assert isinstance(rows, list)
    for row in rows:
        assert set(row) == {"date", "base", "quote", "rate"}
        assert row["quote"] == "ETB"
        assert isinstance(row["rate"], Decimal)


def test_rates_keep_every_digit_when_read_as_decimals(frankfurter_response):
    rows = json.loads(frankfurter_response("jpy_rates"), parse_float=Decimal)

    assert rows[1]["rate"] == Decimal("0.95125")


def test_changed_reply_differs_only_in_one_rate(frankfurter_response):
    original = json.loads(frankfurter_response("usd_rates"), parse_float=Decimal)
    changed = json.loads(frankfurter_response("usd_rates_changed"), parse_float=Decimal)

    differences = [
        (old, new) for old, new in zip(original, changed, strict=True) if old != new
    ]

    assert len(differences) == 1
    old, new = differences[0]
    assert old["date"] == new["date"]
    assert old["rate"] != new["rate"]
