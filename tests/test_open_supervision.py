from datetime import datetime
from types import SimpleNamespace as NS
import json

from scripts.supervise_portfolio_open import supervise
from trading_bot.runtime_state import atomic_json
from trading_bot.sessions import ET


def test_recovery_only_once_after_the_entire_sale_fills(tmp_path):
    failed = {"status": "FAILED", "started_at": "2026-01-06T09:35:00-05:00", "completed_at": "2026-01-06T09:37:10-05:00"}
    sale = {"cycle_id": "2026-01-06:open", "submitted_at": "2026-01-06T09:35:10-05:00",
            "symbol": "ETF", "side": "sell", "client_order_id": "test", "order_id": "123",
            "timed_out": True, "requested_qty": "2"}
    atomic_json(tmp_path/"portfolio_cycles.json", {"phases": {"open": failed}})
    atomic_json(tmp_path/"order_journal.json", {"orders": {"test": sale}})
    now = datetime(2026, 1, 6, 9, 40, tzinfo=ET)
    order = NS(id="123", client_order_id="test", symbol="ETF", side="sell", status="partially_filled", filled_qty="1")
    broker = NS(_client=NS(get_order_by_client_id=lambda _: order), open_orders=lambda: [], get_clock=lambda: NS(is_open=True))
    calls = []
    def check():
        return supervise(recover=True, data=tmp_path, clock=lambda: now, broker_factory=lambda: broker,
                         execute=lambda: calls.append("fresh open") or 0)
    assert check()[0] == "SALE_NOT_SETTLED"
    order.status = "filled"
    assert check()[0] == "SALE_NOT_SETTLED"
    order.filled_qty = "2"
    broker.open_orders = lambda: ["still-open"]
    assert check()[0] == "SALE_NOT_SETTLED"
    broker.open_orders = lambda: []
    assert check() == ("RECOVERY_COMPLETED", 0)
    assert check()[0] == "NO_RECOVERY_DUE" and calls == ["fresh open"]
    assert json.loads((tmp_path/"opening_supervision/2026-01-06.json").read_text())["exit_code"] == 0


def test_supervisor_skips_holidays_and_an_unrelated_failure(tmp_path):
    def never(): raise AssertionError("unexpected broker or execution")
    def check(at, recover):
        return supervise(recover=recover, data=tmp_path, clock=lambda: datetime.fromisoformat(at),
                         broker_factory=never, execute=never)[0]
    assert check("2026-11-26T09:35:00-05:00", False) == "MARKET_CLOSED"
    assert check("2026-11-27T13:01:00-05:00", True) == "OUTSIDE_WINDOW"
    atomic_json(tmp_path/"portfolio_cycles.json", {"phases":{"open":{
        "status":"FAILED","started_at":"2026-11-27T09:35:00-05:00","completed_at":"2026-11-27T09:36:00-05:00"}}})
    assert check("2026-11-27T09:40:00-05:00", True) == "NO_TIMED_OUT_SALE"


def failed_sale(data, day, *, error="ExecutionFailure", side="sell"):
    cycle = {"phase": "open", "status": "FAILED", "started_at": f"{day}T09:35:07-05:00",
             "completed_at": f"{day}T09:37:08-05:00", "error_type": error}
    order = {"cycle_id": f"{day}:open", "submitted_at": f"{day}T09:35:10-05:00", "symbol": "BIL",
             "side": side, "client_order_id": "intent", "order_id": "sale", "timed_out": True,
             "status": "partially_filled", "filled_qty": "1", "requested_qty": "2"}
    atomic_json(data/"portfolio_cycles.json", {"phases": {"open": cycle}})
    atomic_json(data/"order_journal.json", {"orders": {"intent": order}})
    return 1


def test_scheduled_timeout_remains_audited_and_final_unsettled_check_alerts(tmp_path):
    day = "2026-01-06"
    def at(minute):
        return lambda: datetime.fromisoformat(f"{day}T09:{minute}:05-05:00")
    def never(): raise AssertionError("unexpected order")
    broker = NS(_client=NS(get_order_by_client_id=lambda _: NS(
        id="sale", client_order_id="intent", symbol="BIL", side="sell", status="partially_filled", filled_qty="1")))
    def check(minute):
        return supervise(recover=True, data=tmp_path, clock=at(minute), broker_factory=lambda: broker, execute=never)
    assert supervise(recover=False, data=tmp_path, clock=at(35), broker_factory=never,
                     execute=lambda: failed_sale(tmp_path, day)) == ("AWAITING_SALE_RECOVERY", 0)
    receipt = tmp_path/"opening_supervision"/f"{day}.json"
    assert json.loads(receipt.read_text())["initial_exit_code"] == 1
    assert json.loads((tmp_path/"portfolio_cycles.json").read_text())["phases"]["open"]["status"] == "FAILED"
    assert check(40) == ("SALE_NOT_SETTLED", 0)
    assert check(45) == ("RECOVERY_UNRESOLVED", 1)
    assert json.loads(receipt.read_text())["status"] == "RECOVERY_UNRESOLVED"


def test_other_failures_still_alert_immediately(tmp_path):
    now = datetime(2026, 1, 6, 9, 35, tzinfo=ET)
    for name, error, side in [("quote", "ValueError", "sell"), ("buy", "ExecutionFailure", "buy")]:
        data = tmp_path/name
        result = supervise(recover=False, data=data, clock=lambda: now,
                           execute=lambda: failed_sale(data, now.date(), error=error, side=side))
        assert result == ("OPEN_FAILED", 1)
        def never(): raise AssertionError("unrelated failures cannot trigger a retry")
        assert supervise(recover=True, data=data, clock=lambda: now.replace(minute=40),
                         broker_factory=never, execute=never) == ("NO_TIMED_OUT_SALE", 0)


def test_late_check_or_interrupted_retry_cannot_silently_pass(tmp_path):
    day = "2026-01-06"
    failed_sale(tmp_path, day)
    now = datetime(2026, 1, 6, 9, 48, tzinfo=ET)
    def never(): raise AssertionError("unexpected broker or order")
    def check():
        return supervise(recover=True, data=tmp_path, clock=lambda: now, broker_factory=never, execute=never)
    assert check() == ("RECOVERY_WINDOW_EXPIRED", 1)
    receipt = tmp_path/"opening_supervision"/f"{day}.json"
    atomic_json(receipt, {"recovery_started_at": f"{day}T09:40:05-05:00"})
    assert check() == ("RECOVERY_UNCONFIRMED", 1)
    atomic_json(receipt, {"recovery_started_at": f"{day}T09:40:05-05:00"})
    atomic_json(tmp_path/"portfolio_cycles.json", {"phases": {"open": {
        "started_at": f"{day}T09:40:08-05:00", "status": "COMPLETED"}}})
    assert check() == ("RECOVERY_COMPLETED", 0)
