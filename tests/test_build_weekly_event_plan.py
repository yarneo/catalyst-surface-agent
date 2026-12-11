import datetime as dt
import json
import sys
from contextlib import nullcontext

import pytest

import scripts.build_weekly_event_plan as planner
from trading_bot.options.clock import ET
from trading_bot.tournament.event_calendar import CalendarDiscovery
from trading_bot.tournament.audit import AuditLedger
from trading_bot.tournament.weekly import CalendarFact, EventTiming, WeeklyWindow


class _MCP:
    def __init__(self):
        self.news_symbols = []

    def calendar(self, start, end):
        return []

    def news(self, *, symbols, **kwargs):
        self.news_symbols.append(symbols)
        return {"news": [{
            "id": 17,
            "created_at": "2026-09-01T12:00:00-04:00",
            "headline": "AVGO earnings preview",
            "summary": "Analysts discuss the coming quarter.",
            "symbols": ["AVGO"],
            "source": "wire",
        }]}

    def account(self):
        return {"equity": "100000", "account_number": "redacted"}


def test_single_calendar_source_still_triggers_independent_news_research(monkeypatch):
    fact = CalendarFact(
        "AVGO", dt.date(2026, 9, 2), EventTiming.AFTER_CLOSE,
        "nasdaq_calendar", "nasdaq:avgo", "scheduled")
    monkeypatch.setattr(
        planner, "discover_earnings_calendar",
        lambda *args, **kwargs: CalendarDiscovery(
            (fact,), (), (("yahoo", 0), ("nasdaq", 1)),
            ("yahoo returned no candidates",)))
    monkeypatch.setattr(planner, "_committee", lambda *args, **kwargs: ({}, []))

    mcp = _MCP()
    plan = planner.build_plan(
        mcp=mcp,
        featherless_key="test",
        window=WeeklyWindow(
            dt.datetime(2026, 8, 31, 9, 30, tzinfo=ET),
            dt.datetime(2026, 9, 4, 15, 30, tzinfo=ET)),
        observed_at=dt.datetime(2026, 8, 31, 10, tzinfo=ET),
        symbols=("AVGO",),
        historical_events=8,
        minimum_market_cap=2_000_000_000,
    )

    assert mcp.news_symbols == ["AVGO"]
    assert plan["events"][0]["news_fact_count"] == 1
    assert not plan["events"][0]["calendar"]["confirmed"]
    assert plan["calendar"]["provider_fact_counts"] == {
        "yahoo": 0, "nasdaq": 1,
    }


@pytest.mark.parametrize("prior", ["missing", "expired", "wrong_profile", "wrong_account", "tampered"])
def test_premarket_catchup_rebuilds_once_and_reuses_current_seal(prior, tmp_path, monkeypatch):
    now = dt.datetime(2026, 9, 7, 6, 0, tzinfo=ET)
    window = planner.default_window(now)
    current = {"events": [], "order_enabled": False, "calendar": {"source_errors": []},
               "account_sha256": planner._account_hash("fixture"), "deployment_profile": "event_options_shadow",
               "window": {"start": window.start.isoformat(), "deadline": window.deadline.isoformat()}}
    output = tmp_path / "plan.json"
    if prior == "tampered":
        output.write_text(json.dumps({**planner.seal_plan(current), "plan_sha256": "bad"}))
    elif prior != "missing":
        edits = {"expired": {"window": {k: (planner._parse_stamp(v) - dt.timedelta(weeks=1)).isoformat()
                                        for k, v in current["window"].items()}},
                 "wrong_profile": {"deployment_profile": "research"}, "wrong_account": {"account_sha256": "other"}}
        planner.atomic_write_plan(output, {**current, **edits[prior]})
    monkeypatch.setattr(sys, "argv", ["build", "--production-shadow", "--if-needed",
                        "--output", str(output), "--ledger", str(tmp_path / "audit"),
                        "--archive-dir", str(tmp_path / "archive")])
    monkeypatch.setattr(planner, "now_et", lambda: now)
    monkeypatch.setattr(planner, "dotenv_values", lambda path: {
        "ALPACA_API_KEY": "fixture", "ALPACA_SECRET_KEY": "fixture",
        "FEATHERLESS_API_KEY": "fixture", "ALPACA_ACCOUNT_NUMBER": "fixture"})
    monkeypatch.setattr(_MCP, "account", lambda self: {"account_number": "fixture"})
    calls = []
    monkeypatch.setattr(planner, "MCPClient", lambda *a, **kw: calls.append("discovery") or nullcontext(_MCP()))
    monkeypatch.setattr(planner, "build_plan", lambda **kw: current)
    assert planner.main() == 0 and planner.main() == 0
    assert calls == ["discovery"]
    assert planner.read_plan(output) == planner.seal_plan(current)
    assert len(list((tmp_path / "archive").glob("*.json"))) == len(AuditLedger(tmp_path / "audit").read()) == 1
