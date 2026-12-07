"""Launch the scheduled paper open and allow one broker-confirmed late-sale recovery."""
import argparse
from datetime import datetime, timedelta, timezone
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


def open_cycle(data):
    return read(data / "portfolio_cycles.json").get("phases", {}).get("open", {})


def timed_out_sale(journal, cycle, day):
    """Identify the final submission of this exact failed open, including a partial fill."""
    if (cycle.get("status") != "FAILED" or not cycle.get("completed_at")
            or cycle.get("error_type") not in {None, "ExecutionFailure"}):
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
    latest = [r for r in orders if datetime.fromisoformat(r["submitted_at"]) == last]
    if len(latest) != 1 or not latest[0].get("timed_out"):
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


def outcome(path, receipt, status, code, **details):
    atomic_json(path, {**receipt, **details, "status": status})
    return status, code


def start_open(data, receipt, now, final_check, deadline, clock, execute):
    started = now.astimezone(timezone.utc).replace(microsecond=0)
    attempt = {"initial_started_at": started.isoformat()}
    atomic_json(receipt, attempt)
    code = execute()
    attempt.update(initial_exit_code=code, initial_finished_at=iso_now())
    if code == 0:
        return outcome(receipt, attempt, "SCHEDULED_OPEN", 0)
    failed = open_cycle(data)
    sale = timed_out_sale(read(data / "order_journal.json"), failed, now.date())
    if (sale and failed.get("error_type") == "ExecutionFailure"
            and datetime.fromisoformat(failed["started_at"]) >= started and clock() < final_check):
        # The child remains FAILED in the cycle history. The scheduled recovery owns the next step.
        return outcome(receipt, attempt, "AWAITING_SALE_RECOVERY", 0, failed_open=failed["started_at"],
                       symbol=sale["symbol"], review_by=deadline.isoformat())
    return outcome(receipt, attempt, "OPEN_FAILED", code)


def recover_open(data, receipt, prior, cycle, now, final_check, deadline, clock, broker_factory, execute):
    if prior.get("recovery_started_at"):
        if prior.get("exit_code") is None and now >= final_check:
            # Owning the scheduler lock proves the previous supervisor exited. Never submit again.
            completed = (cycle.get("status") == "COMPLETED" and
                         datetime.fromisoformat(cycle["started_at"]) >= datetime.fromisoformat(prior["recovery_started_at"]))
            status, code = ("RECOVERY_COMPLETED", 0) if completed else ("RECOVERY_UNCONFIRMED", 1)
            return outcome(receipt, prior, status, code, exit_code=code, checked_at=iso_now())
        return "NO_RECOVERY_DUE", 0
    if cycle.get("status") == "COMPLETED":
        return "NO_RECOVERY_DUE", 0
    sale = timed_out_sale(read(data / "order_journal.json"), cycle, now.date())
    if not sale:
        if prior.get("status") == "AWAITING_SALE_RECOVERY" and now >= final_check:
            return outcome(receipt, prior, "RECOVERY_UNCONFIRMED", 1, checked_at=iso_now())
        return ("NO_TIMED_OUT_SALE" if cycle.get("status") == "FAILED" else "NO_RECOVERY_DUE"), 0
    settled = now < deadline and sale_is_settled(broker_factory(), sale)
    checked = clock().astimezone(ET)
    if now >= deadline or checked >= deadline:
        return outcome(receipt, prior, "RECOVERY_WINDOW_EXPIRED", 1, checked_at=iso_now())
    if not settled:
        if checked >= final_check:
            return outcome(receipt, prior, "RECOVERY_UNRESOLVED", 1, checked_at=iso_now())
        return "SALE_NOT_SETTLED", 0
    # Claim durably before the normal guarded entry point rereads holdings and sizes orders.
    prior.update(status="RECOVERY_RUNNING", recovery_started_at=checked.astimezone(timezone.utc).isoformat(timespec="seconds"),
                 failed_open=cycle["started_at"], symbol=sale["symbol"],
                 review_by=(checked + timedelta(minutes=5)).isoformat())
    atomic_json(receipt, prior)
    code = execute()
    status = "RECOVERY_COMPLETED" if code == 0 else "RECOVERY_FAILED"
    return outcome(receipt, prior, status, code, finished_at=iso_now(), exit_code=code)


def supervise(*, recover, data=DATA, clock=now_et, broker_factory=AlpacaBroker, execute=run_open):
    with execution_lock(data / "opening_supervisor.lock"):
        now = clock().astimezone(ET)
        day = now.date()
        bounds = session_bounds(day)
        if not bounds:
            return "MARKET_CLOSED", 0
        opening = bounds[0]
        first_check = opening + timedelta(minutes=10)
        final_check = opening + timedelta(minutes=15)
        deadline = opening + timedelta(minutes=17)
        if ((recover and now < first_check) or
                (not recover and not opening + timedelta(minutes=5) <= now < first_check)):
            return "OUTSIDE_WINDOW", 0
        cycle = open_cycle(data)
        today = bool(cycle.get("started_at") and datetime.fromisoformat(cycle["started_at"]).astimezone(ET).date() == day)
        receipt = data / "opening_supervision" / f"{day}.json"
        prior = read(receipt)
        if not recover:
            if today or prior.get("initial_started_at"):
                return "ALREADY_STARTED", 0
            return start_open(data, receipt, now, final_check, deadline, clock, execute)
        if not today and not prior:
            return ("OUTSIDE_WINDOW" if now >= deadline else "NO_RECOVERY_DUE"), 0
        return recover_open(data, receipt, prior, cycle if today else {}, now, final_check, deadline,
                            clock, broker_factory, execute)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--recover", action="store_true")
    try:
        status, code = supervise(recover=parser.parse_args().recover)
    except ExecutionBusy:
        status, code = "SUPERVISOR_ALREADY_RUNNING", 0
    messages = {
        "AWAITING_SALE_RECOVERY": "The sale timed out. Scheduled checks will confirm the fill before the rebalance continues.",
        "OPEN_FAILED": "The opening rebalance failed outside the late-sale recovery path.",
        "RECOVERY_UNRESOLVED": "The final check could not confirm a fully filled sale and an empty open-order list. The rebalance is incomplete.",
        "RECOVERY_WINDOW_EXPIRED": "The recovery window closed before the rebalance could resume.",
        "RECOVERY_UNCONFIRMED": "The final check could not verify completion of the opening rebalance.",
        "RECOVERY_FAILED": "The broker confirmed the sale, but the follow-on rebalance failed.",
    }
    print(status, messages.get(status, ""))
    raise SystemExit(code)
