import datetime as dt
import json
from zoneinfo import ZoneInfo

from trading_bot.dashboard_overview import automation_snapshot


ET = ZoneInfo("America/New_York")


def test_automation_snapshot_reports_breakers_and_next_cycle(tmp_path):
    state = tmp_path / "state.json"
    state.write_text(json.dumps({
        "session_date": "2026-09-04", "halted_today": False,
        "killed": False, "peak_equity": 100_000,
        "day_start_equity": 99_000,
    }))
    value = automation_snapshot(
        state, now=dt.datetime(2026, 9, 4, 10, 0, tzinfo=ET))
    assert value["status"] == "UNVERIFIED"
    assert value["session_date"] == "2026-09-04"
    assert value["next_cycle"] == {
        "phase": "risk", "at": "2026-09-04T10:01:00-04:00"}


def test_automation_snapshot_rolls_over_weekend(tmp_path):
    value = automation_snapshot(
        tmp_path / "missing.json",
        now=dt.datetime(2026, 9, 4, 17, 0, tzinfo=ET))
    assert value["status"] == "UNKNOWN"
    assert value["next_cycle"] == {
        "phase": "premarket", "at": "2026-09-08T09:00:00-04:00"}


def test_receipted_recovery_has_a_deadline_and_never_hides_protection_failures(tmp_path):
    from trading_bot.runtime_state import atomic_json
    day = "2026-01-06"
    stamp = lambda t: f"{day}T{t}:00-05:00"
    state = tmp_path/"state.json"
    atomic_json(state, {"session_date":day})
    phases = {"premarket":{"last_success_at":stamp("09:01")},
              "open":{"started_at":stamp("09:35"),"status":"FAILED"},
              "risk":{"last_success_at":stamp("09:45"),"status":"COMPLETED"}}
    path = tmp_path/"portfolio_cycles.json"
    atomic_json(path, {"phases":phases})
    receipt = tmp_path/"opening_supervision"/f"{day}.json"
    pending = {"status":"AWAITING_SALE_RECOVERY","symbol":"BIL","failed_open":stamp("09:35"),"review_by":stamp("09:47")}
    atomic_json(receipt, pending)
    def check(t):
        return automation_snapshot(state, now=dt.datetime.fromisoformat(stamp(t)))
    assert check("09:45")["status"] == "RECOVERING_OPEN"
    assert check("09:47")["status"] == "DEGRADED"
    atomic_json(receipt, {**pending, "failed_open":stamp("09:34")})
    assert check("09:45")["status"] == "DEGRADED"
    atomic_json(receipt, pending)
    phases["risk"]["status"] = "FAILED"
    atomic_json(path, {"phases":phases})
    assert check("09:45")["status"] == "DEGRADED"
    phases["risk"]["status"] = "COMPLETED"
    phases["open"] = {"started_at":stamp("09:45"),"status":"RUNNING"}
    atomic_json(path, {"phases":phases})
    atomic_json(receipt, {**pending, "status":"RECOVERY_RUNNING","recovery_started_at":stamp("09:45"),"review_by":stamp("09:50")})
    assert check("09:46")["status"] == "RECOVERING_OPEN"
    assert check("09:50")["status"] == "DEGRADED"
