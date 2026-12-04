"""After close, measure which rejected live quotes historical consolidated data can explain."""
from bisect import bisect_left
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
import json

import pandas as pd
import requests

from trading_bot.data.quotes import credentials
from trading_bot.market_tape import fingerprint, instant, market_tape, quote_problem
from trading_bot.runtime_state import DATA, atomic_json
from trading_bot.sessions import iso_now, last_completed_session

METHOD = "historical-sip-asof-v1"


def historical_quotes(symbol, start, end):
    keys = credentials()
    params = {"feed": "sip", "start": start.isoformat(), "end": end.isoformat(),
              "limit": 10000, "sort": "asc"}
    headers = {"APCA-API-KEY-ID": keys["ALPACA_API_KEY"], "APCA-API-SECRET-KEY": keys["ALPACA_SECRET_KEY"]}
    tokens = set()
    with requests.Session() as http:
        while True:
            res = http.get(f"https://data.alpaca.markets/v2/stocks/{symbol}/quotes",
                           headers=headers, params=params, timeout=(3, 20))
            res.raise_for_status()
            body = res.json()
            yield from body["quotes"] or []
            token = body.get("next_page_token")
            if not token:
                return
            if token in tokens:
                raise ValueError("historical quote pagination stalled")
            tokens.add(token)
            params["page_token"] = token


def compare_gaps(tape, symbols, fetch=historical_quotes):
    gaps = defaultdict(list)
    for row in tape:
        for symbol in symbols:
            if quote_problem(row["quotes"].get(symbol), at=row["at"]):
                gaps[symbol].append(row["at"])
    counts = {}
    for symbol, observations in gaps.items():
        times = sorted(observations, key=lambda stamp: pd.Timestamp(stamp).value)
        start = instant(times[0]) - timedelta(seconds=120)
        end = instant(times[-1])
        # The endpoint paginates in ascending time. Keep just the latest quote
        # available at each original observation, including nanosecond precision.
        stamps = [pd.Timestamp(t).value for t in times]
        latest = [None] * len(times)
        last = None
        index = 0
        for q in fetch(symbol, start, end):
            stamp = pd.Timestamp(q["t"]).value
            if last is not None and stamp < last:
                raise ValueError("historical quotes out of order")
            last = stamp
            index = bisect_left(stamps, stamp, lo=index)
            if index < len(times):
                latest[index] = {"at": q["t"], "bid": q["bp"], "ask": q["ap"]}
        usable = 0
        quote = None
        for at, update in zip(times, latest):
            if update is not None:
                quote = update
            usable += quote_problem(quote, at=at) is None
        counts[symbol] = {"rejected_live": len(times), "usable_historical": usable}
    return counts


def run(session=None, *, data=DATA, now=None, fetch=historical_quotes):
    now = now or datetime.now(timezone.utc)
    session = session or last_completed_session(now).isoformat()
    date.fromisoformat(session)
    research = data / "research"
    plans = list((research/"cohorts").glob("*/decisions/" + session + ".json"))
    if not plans:
        return {"status": "NO_SEALED_PLAN", "session": session}
    if len(plans) != 1:
        raise ValueError("ambiguous research plan for session")
    plan = json.loads(plans[0].read_text())
    if (plan["session"] != session or
        plan["plan_hash"] != fingerprint({k:v for k,v in plan.items() if k != "plan_hash"})):
        raise ValueError("altered research plan")
    if now < instant(plan["market_close"]) + timedelta(minutes=16):
        raise ValueError("historical SIP audit requires a completed, delayed session")
    tape = market_tape(plans[0].parents[1], plan)
    if not tape:
        return {"status": "NO_LIVE_OBSERVATIONS", "session": session}
    tape_hash = fingerprint([r["sha256"] for r in tape])
    path = research / "quote_audits" / (session + ".json")
    old = json.loads(path.read_text()) if path.exists() else {}
    if (old.get("method"), old.get("tape_hash")) == (METHOD, tape_hash):
        report = old
    else:
        counts = compare_gaps(tape, plan["symbols"], fetch)
        report = {"status": "MEASURED", "method": METHOD, "session": session, "checked_at": iso_now(),
                  "plan_hash": plan["plan_hash"], "tape_hash": tape_hash, "sampled_minutes": len(tape),
                  "by_symbol": counts, "rejected_live": sum(c["rejected_live"] for c in counts.values()),
                  "usable_historical": sum(c["usable_historical"] for c in counts.values()),
                  "forward_credit": False, "order_authority": False}
        atomic_json(path, report)
    latest = research / "quote_audit_latest.json"
    if not latest.exists() or json.loads(latest.read_text())["session"] <= session:
        atomic_json(latest, report)
    return report


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--session")
    report = run(parser.parse_args().session)
    print(json.dumps({k: report[k] for k in ("status", "session", "rejected_live", "usable_historical") if k in report}))
