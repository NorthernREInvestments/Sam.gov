"""Owner AI command center — offline tool execution (no live OpenAI)."""

from m3.research.command_center_tools import (
    PROHIBITED_COMMAND_CENTER_ACTIONS,
    execute_tool,
    plan_tools_from_message,
    summarize_tool_results,
)


class _FakeQuery:
    def __init__(self, rows):
        self._rows = rows

    def filter(self, *a, **k):
        return self

    def order_by(self, *a, **k):
        return self

    def limit(self, n):
        self._rows = self._rows[:n]
        return self

    def all(self):
        return self._rows

    def one_or_none(self):
        return self._rows[0] if self._rows else None


class _FakeDB:
    def __init__(self, opportunities=None):
        self.opportunities = opportunities or []

    def query(self, model):
        name = getattr(model, "__name__", str(model))
        if name == "Opportunity":
            return _FakeQuery(self.opportunities)
        return _FakeQuery([])


class _Opp:
    def __init__(self):
        import uuid
        from datetime import datetime, timezone

        self.id = uuid.uuid4()
        self.title = "Air Compressor Supply"
        self.display_title = "Air Compressor Supply"
        self.solicitation_number = "SPE8E826Q0371"
        self.buyer_name = "DLA"
        self.status = "saved"
        self.source_key = "sam_gov"
        self.committed_award_value = 400_000
        self.proposed_bid_value = 500_000
        self.readiness_stage = "quote_worthy"
        self.financing_checkpoint_status = "not_evaluated"
        self.financing_lane_id = "initial_trade_finance"
        self.official_url = "https://example.com/opp"
        self.updated_at = datetime.now(timezone.utc)


def test_planner_selects_search_and_profit_tools():
    plans = plan_tools_from_message(
        "Search opportunities for compressor and evaluate profit if bid $500000 and cost $400000"
    )
    names = [p["tool"] for p in plans]
    assert "search_saved_opportunities" in names
    assert "evaluate_profitability" in names


def test_session_criteria_does_not_claim_policy_change():
    db = _FakeDB()
    result = execute_tool(
        db,
        tool_name="set_session_search_criteria",
        arguments={"keywords": "compressor", "min_committed_award": 350000},
        session_criteria={},
    )
    assert result["ok"] is True
    assert result["policy_modified"] is False
    assert result["session_criteria"]["keywords"] == "compressor"


def test_search_opportunities_returns_links():
    opp = _Opp()
    db = _FakeDB([opp])
    result = execute_tool(
        db,
        tool_name="search_saved_opportunities",
        arguments={"query": "compressor"},
    )
    assert result["ok"] is True
    assert result["count"] == 1
    assert result["independent_of_auto_discovery"] is True
    assert "fulfillment" in result["items"][0]["links"]
    assert result["citations"]


def test_profitability_uses_pricing_engine():
    result = execute_tool(
        _FakeDB(),
        tool_name="evaluate_profitability",
        arguments={"proposed_bid_value": 500_000, "product_cost": 400_000, "financing_fees": 5_000},
    )
    assert result["ok"] is True
    assert result["calculation_authority"] == "m3.ops.pricing"
    assert result["economics"]["gross_margin"]["meets_minimum"] is True


def test_prohibited_submit_bid():
    result = execute_tool(_FakeDB(), tool_name="submit_bid", arguments={})
    assert result["ok"] is False
    assert result["error"] == "prohibited_action"
    assert "submit_bid" in PROHIBITED_COMMAND_CENTER_ACTIONS


def test_summary_mentions_no_auto_submit():
    text = summarize_tool_results("find stuff", [{"tool": "search_saved_opportunities", "ok": True, "count": 0}])
    assert "No automated bid submission" in text
