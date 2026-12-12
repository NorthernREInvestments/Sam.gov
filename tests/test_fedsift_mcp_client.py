"""FedSift MCP client — enable gate + mocked tools/call."""

from __future__ import annotations

from m3.research.fedsift_client import (
    call_tool,
    discover_federal_matches,
    fedsift_enabled,
    normalize_fedsift_notice,
)


def test_write_tools_blocked(monkeypatch, tmp_path):
    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("FEDSIFT_ENABLED", "true")
    monkeypatch.setenv("FEDSIFT_API_TOKEN", "tok")
    try:
        from m3.config import get_settings

        get_settings.cache_clear()
    except Exception:
        pass
    assert fedsift_enabled() is True
    blocked = call_tool("propose_change", {"id": "x"})
    assert blocked["ok"] is False
    assert "forbidden" in blocked["error"]
    assess = call_tool("run_compliance", {})
    assert assess["ok"] is False
    assert "forbidden" in assess["error"]


def test_discover_uses_search_tool(monkeypatch, tmp_path):
    monkeypatch.setenv("M3_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("FEDSIFT_ENABLED", "true")
    monkeypatch.setenv("FEDSIFT_API_TOKEN", "tok")
    try:
        from m3.config import get_settings

        get_settings.cache_clear()
    except Exception:
        pass

    def _fake_call(name, arguments=None):
        assert name == "search_opportunities"
        return {
            "ok": True,
            "result": {
                "items": [
                    {
                        "noticeId": "abc",
                        "solicitationNumber": "SPE4AK27Q0001",
                        "title": "Parts Kit",
                        "agency": "DLA",
                    }
                ]
            },
            "store": str(tmp_path / "x.json"),
        }

    monkeypatch.setattr("m3.research.fedsift_client.call_tool", _fake_call)
    out = discover_federal_matches(query="parts", limit=5, allow_network=True)
    assert out["ok"] is True
    assert out["count"] == 1
    assert out["items"][0]["source_key"] == "fedsift"
    assert out["items"][0]["solicitation_number"] == "SPE4AK27Q0001"


def test_normalize_still_offline():
    n = normalize_fedsift_notice({"noticeId": "1", "solicitationNumber": "X", "title": "T"})
    assert n["external_key"] == "fedsift:1"
