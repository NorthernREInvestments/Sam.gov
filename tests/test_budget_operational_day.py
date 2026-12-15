"""Denver operational spend day + standing preferred auth."""

from datetime import date
from zoneinfo import ZoneInfo

from m3.research.budget import (
    ABSOLUTE_DAILY_USD,
    ABSOLUTE_MONTHLY_USD,
    PREFERRED_DAILY_USD,
    PRIORITY_RESERVE_USD,
    operational_spend_date,
    preferred_daily_allocation,
    absolute_daily_ceiling,
    absolute_monthly_ceiling,
)


def test_ceilings_match_owner_intent():
    assert PREFERRED_DAILY_USD == __import__("decimal").Decimal("1.50")
    assert PRIORITY_RESERVE_USD == __import__("decimal").Decimal("0.50")
    assert ABSOLUTE_DAILY_USD == __import__("decimal").Decimal("2.00")
    assert ABSOLUTE_MONTHLY_USD == __import__("decimal").Decimal("60.00")
    assert float(preferred_daily_allocation()) <= float(absolute_daily_ceiling())
    assert float(absolute_monthly_ceiling()) == 60.0


def test_operational_spend_date_is_denver():
    denver = date.today()  # may match
    op = operational_spend_date()
    expected = __import__("datetime").datetime.now(ZoneInfo("America/Denver")).date()
    assert op == expected
    # Sanity: function returns a date instance
    assert isinstance(op, date)
    assert denver  # silence unused if same
