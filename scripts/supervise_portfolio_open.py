"""Launch the scheduled paper open and allow one broker-confirmed late-sale recovery."""
import argparse
from datetime import datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys

from trading_bot.broker.alpaca_client import AlpacaBroker
from trading_bot.broker.orders import status_of
from trading_bot.runtime_state import DATA, ExecutionBusy, atomic_json, execution_lock
from trading_bot.sessions import ET, iso_now, now_et, session_bounds


def read(path):
    return json.loads(path.read_text()) if path.exists() else {}


def timed_out_sale(journal, cycle, day):
    """Identify the final submission of this exact failed open, including a partial fill."""
    if cycle.get("status") != "FAILED" or not cycle.get("completed_at"):
        return None
    start = datetime.fromisoformat(cycle["started_at"])
    finish = datetime.fromisoformat(cycle["completed_at"])
    if start.astimezone(ET).date() != day:
        return None
    orders = [r for r in journal.get("orders", {}).values()
              if r.get("cycle_id") == f"{day}:open" and r.get("submitted_at")
              and start <= datetime.fromisoformat(r["submitted_at"]) <= finish]
    if not orders:
        return None
    last = max(datetime.fromisoformat(r["submitted_at"]) for r in orders)
    latest = [r for r in orders if datetime.fromisoformat(r["submitted_at"]) == last and r.get("timed_out")]
    if len(latest) != 1:
        return None
    sale = latest[0]
    if sale.get("side") == "sell" and sale.get("order_id") and sale.get("client_order_id"):
        return sale
    return None


def sale_is_settled(broker, sale):
    order = broker._client.get_order_by_client_id(sale["client_order_id"])
    side = getattr(order.side, "value", order.side)
    return (str(order.id) == sale["order_id"] and order.client_order_id == sale["client_order_id"]
            and order.symbol == sale["symbol"] and side == "sell" and status_of(order) == "filled"
            and Decimal(str(order.filled_qty)) == Decimal(sale["requested_qty"]) > 0
            and not broker.open_orders() and broker.get_clock().is_open)


def run_open():
    runner = Path(__file__).with_name("run_portfolio.py")
    return subprocess.run([sys.executable, str(runner), "--phase", "open", "--live"], check=False).returncode


def supervise(*, recover, data=DATA, clock=now_et, broker_factory=AlpacaBroker, execute=run_open):
    with execution_lock(data / "opening_supervisor.lock"):
        now = clock().astimezone(ET)
        day = now.date()
        bounds = session_bounds(day)
        if not bounds:
            return "MARKET_CLOSED", 0
        since_open = now - bounds[0]
        earliest, latest = (10, 17) if recover else (5, 10)
        if not timedelta(minutes=earliest) <= since_open < timedelta(minutes=latest):
            return "OUTSIDE_WINDOW", 0
        cycle = read(data / "portfolio_cycles.json").get("phases", {}).get("open", {})
        today = bool(cycle.get("started_at") and datetime.fromisoformat(cycle["started_at"]).astimezone(ET).date() == day)
        receipt = data / "opening_supervision" / f"{day}.json"
        prior = read(receipt)
        if not recover:
            if today or prior.get("initial_started_at"):
                return "ALREADY_STARTED", 0
            atomic_json(receipt, {"initial_started_at": iso_now()})
            return "SCHEDULED_OPEN", execute()
        if prior.get("recovery_started_at") or not today or cycle.get("status") != "FAILED":
            return "NO_RECOVERY_DUE", 0
        sale = timed_out_sale(read(data / "order_journal.json"), cycle, day)
        if not sale:
            return "NO_TIMED_OUT_SALE", 0
        if not sale_is_settled(broker_factory(), sale):
            return "SALE_NOT_SETTLED", 0
        # The same scheduler lock covers the first start and both follow-ups.
        # Claim durably before running the ordinary locked, idempotent portfolio entry point.
        if clock().astimezone(ET) >= bounds[0] + timedelta(minutes=latest):
            return "OUTSIDE_WINDOW", 0
        prior.update(recovery_started_at=iso_now(), failed_open=cycle["started_at"], symbol=sale["symbol"])
        atomic_json(receipt, prior)
        code = execute()
        atomic_json(receipt, {**prior, "finished_at": iso_now(), "exit_code": code})
        return "RECOVERY_COMPLETED" if code == 0 else "RECOVERY_FAILED", code


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--recover", action="store_true")
    try:
        status, code = supervise(recover=parser.parse_args().recover)
    except ExecutionBusy:
        status, code = "SUPERVISOR_ALREADY_RUNNING", 0
    print(status)
    raise SystemExit(code)
