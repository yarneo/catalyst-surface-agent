import io
import json

import pytest

from scripts import portfolio_lab_alert as alert


@pytest.fixture
def blocked_run():
    session = "2026-01-05"
    receipt = {"as_of": session, "status": "DATA_BLOCKED", "cohort": "example",
               "candidates": 1, "parity_passed": True}
    report = {"as_of": session, "status": "DATA_BLOCKED", "cohort": "example", "candidates": [{}],
              "parity": {"passed": True}, "forward_collection": {"session": session, "status": "DATA_INCOMPLETE"},
              "market_collection": {"session": session, "cohort": "example", "feed": "iex",
                                    "at": "2026-01-05T17:00:03+00:00",
                                    "feed_access": {"capabilities": {"sip": "SUBSCRIPTION_REQUIRED"}},
                                    "session_coverage": {"session": session, "collected_minutes": 146,
                                                         "expected_minutes": 146,
                                                         "quote_gap_minutes_by_symbol": {"TEST": 3},
                                                         "problems_by_symbol": {"TEST": {"WIDE_QUOTE": 3}}}}}
    return receipt, report


def test_notice_uses_only_the_current_jobs_final_receipt(blocked_run, tmp_path, monkeypatch, capsys):
    receipt, report = blocked_run
    monkeypatch.setattr(alert, "DATA", tmp_path)
    folder = tmp_path / "research"
    folder.mkdir()
    (folder / "portfolio_lab.json").write_text(json.dumps(report))
    monkeypatch.setattr(alert.sys, "stdin", io.StringIO(json.dumps(receipt)))
    assert alert.main() == 0
    text = capsys.readouterr().out
    assert all(part in text for part in ("validation blocked", "12:00 ET", "146 of 146", "TEST 3 (wide)", "SIP", "P&L was saved"))
    for final_line in ("RuntimeError: fixture", "", json.dumps({**receipt, "as_of": "2026-01-02"}),
                       json.dumps({**receipt, "cohort": "other"})):
        monkeypatch.setattr(alert.sys, "stdin", io.StringIO(final_line))
        assert alert.main() == 1
        assert capsys.readouterr().out == ""


def test_notice_keeps_missing_observations_and_replay_failures_visible(blocked_run):
    receipt, report = blocked_run
    receipt["parity_passed"] = report["parity"]["passed"] = False
    report["forward_collection"]["status"] = "BLOCKED"
    report["market_collection"]["session_coverage"]["collected_minutes"] = 145
    text = alert.blocked_notice(receipt, report)
    assert all(part in text for part in ("145 of 146", "BLOCKED", "verification needs attention"))
    assert "P&L was saved" not in text


def test_stale_coverage_is_never_described_as_current(blocked_run):
    receipt, report = blocked_run
    report["market_collection"]["session"] = "2026-01-02"
    text = alert.blocked_notice(receipt, report)
    assert "matching quote coverage report is unavailable" in text
    assert "146" not in text and "TEST" not in text
