"""Format a completed lab verdict for cron. A process failure keeps its original alert."""
import json
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

from trading_bot.runtime_state import DATA


def blocked_notice(receipt, report):
    # run() emits this receipt only after the report is on disk. An exception,
    # timeout, or mismatched report must never inherit a previous run's verdict.
    expected = {
        "status": "DATA_BLOCKED",
        "cohort": report["cohort"],
        "candidates": len(report["candidates"]),
        "as_of": report["as_of"],
        "parity_passed": report["parity"]["passed"],
    }
    if receipt != expected or report["status"] != "DATA_BLOCKED":
        return None

    session = report["as_of"]
    lines = [f"🚨 Portfolio lab validation blocked for {session}."]
    market = report.get("market_collection", {})
    coverage = market.get("session_coverage", {})
    same_market = (market.get("cohort") == report["cohort"]
                   and market.get("session") == coverage.get("session") == session)
    if same_market:
        at = datetime.fromisoformat(market["at"])
        if at.tzinfo is None:
            return None
        at = at.astimezone(ZoneInfo("America/New_York"))
        if at.date().isoformat() != session:
            return None
        lines.append(f"Through {at:%H:%M} ET, captured {coverage['collected_minutes']} of "
                     f"{coverage['expected_minutes']} scheduled minute snapshots on {market['feed'].upper()}.")
        gaps = coverage.get("quote_gap_minutes_by_symbol", {})
        if gaps:
            counts = []
            for symbol, minutes in sorted(gaps.items()):
                problems = coverage.get("problems_by_symbol", {}).get(symbol, {})
                labels = ", ".join(reason.removesuffix("_QUOTE").lower() for reason in sorted(problems))
                counts.append(f"{symbol} {minutes}" + (f" ({labels})" if labels else ""))
            lines.append(f"Minutes with rejected quotes by symbol — {', '.join(counts)}.")
            if market.get("feed_access", {}).get("capabilities", {}).get("sip") == "SUBSCRIPTION_REQUIRED":
                lines.append("The account lacks real-time consolidated SIP quotes.")
    else:
        lines.append("A matching quote coverage report is unavailable for this session.")

    forward = report["forward_collection"]
    if forward.get("session") != session:
        lines.append("A matching forward simulation report is unavailable for this session.")
    elif forward["status"] == "DATA_INCOMPLETE":
        lines.append("P&L was saved. Simulations with incomplete data cannot count this session.")
    else:
        lines.append(f"Forward collection reported {forward['status']}. See the private lab report for details.")
    if not expected["parity_passed"]:
        lines.append("Production replay or simulator verification needs attention.")
    return "\n".join(lines)


def main():
    try:
        receipt = json.load(sys.stdin)
        report = json.loads((DATA / "research/portfolio_lab.json").read_text())
        notice = blocked_notice(receipt, report)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return 1
    if notice is None:
        return 1
    print(notice)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
