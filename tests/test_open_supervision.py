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
