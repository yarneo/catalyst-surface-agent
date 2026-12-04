"""Verify captured production cycles offline. Never connects to a broker."""
from pathlib import Path
import hashlib
import json
from datetime import datetime
from trading_bot.broker.replay import verify_recorded_cycle
from trading_bot.broker.comparison import compare_cycle
from trading_bot.broker.evidence import engine_fingerprint
from trading_bot.runtime_state import DATA, atomic_json
from trading_bot.sessions import ET, iso_now


READERS = ("src/trading_bot/broker/replay.py", "src/trading_bot/broker/comparison.py")


def compatible_capture_engines(root, releases, current):
    """The v1 capture digest includes two offline readers. Rebuild that legacy
    digest with the recorded readers and *all current execution code*. A change
    to any decision source therefore prevents an old capture from qualifying.
    Every match still has to pass both replays using the current simulator.
    """
    paths = [root / "scripts/run_portfolio.py"]
    paths += [p for p in (root / "src/trading_bot").rglob("*.py") if
              p.parent.name in {"broker", "live", "risk", "strategies", "learning", "data", "signals"}
              or p.name in {"allocations.py", "cycle.py", "config.py", "ownership.py", "marketdata.py",
                            "sessions.py", "portfolio_policy.py", "market_tape.py"}]
    digests = {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
               for p in sorted(set(paths))}
    def digest(readers):
        return hashlib.sha256("".join(path + readers.get(path, value)
                                     for path, value in digests.items()).encode()).hexdigest()

    trusted = {current}
    if digest({}) != current:
        return trusted  # A future fingerprint format must supply its own migration.
    for manifest in releases.glob("*/manifest.json"):
        files = json.loads(manifest.read_text())["files"]
        if all(path in files for path in READERS):
            trusted.add(digest({path: files[path] for path in READERS}))
    return trusted


def verify_all(data=DATA):
    data=Path(data)
    root=Path(__file__).resolve().parents[1]
    engine=engine_fingerprint(root)
    compatible = compatible_capture_engines(root, data/"releases", engine)
    verifier_hash=hashlib.sha256("".join(sorted(compatible)).encode() + b"".join(p.read_bytes() for p in (
        Path(__file__),root/"src/trading_bot/broker/replay.py",root/"src/trading_bot/broker/comparison.py",
        root/"src/trading_bot/broker/evidence.py",root/"src/trading_bot/archive_frames.py"))).hexdigest()
    results=[]
    for folder in sorted((data/"production_cycles").glob("*")):
        if not folder.is_dir():continue
        capture_hash=hashlib.sha256(b"".join((folder/name).read_bytes() if (folder/name).exists() else b"MISSING"
            for name in ("metadata.json","broker.jsonl","signals.json","integrity.json"))).hexdigest()
        output=data/"research/verified_replays"/(folder.name+"-"+engine[:12]+"-"+verifier_hash[:12]+".json")
        result=json.loads(output.read_text()) if output.exists() else {}
        if result.get("capture_hash")!=capture_hash:
            stage = "recorded_decisions"
            try:
                result=verify_recorded_cycle(folder, compatible_engines=compatible)
                stage = "independent_simulator"
                result["simulator_comparison"]=compare_cycle(folder,exact=result)
            except Exception as exc:
                result={"status":"INCOMPLETE_CAPTURE" if not (folder/"integrity.json").exists() else "FAILED",
                        "cycle":folder.name,"stage":stage,"error_type":type(exc).__name__,"error":str(exc)[:240]}
                try:
                    capture = json.loads((folder/"metadata.json").read_text())
                    result["session"] = str(datetime.fromisoformat(capture["at"]).astimezone(ET).date())
                except (OSError, KeyError, TypeError, ValueError):
                    pass
            result["capture_hash"]=capture_hash
            result["verifier_hash"]=verifier_hash
            if result["status"]!="INCOMPLETE_CAPTURE":atomic_json(output,result)
        results.append(result)
    matching=[r for r in results if r.get("status")=="MATCHED" and r.get("engine_hash") in compatible]
    sessions=sorted({r["session"] for r in matching})
    orders=sum(r.get("order_requests_verified",0) for r in matching)
    failures=[r for r in results if r.get("status") in {"FAILED","MISMATCH"}
              and r.get("engine_hash",engine) in compatible]
    comparisons=[r["simulator_comparison"] for r in matching if "simulator_comparison" in r]
    compared=sorted({r["session"] for r in comparisons if r.get("passed")})
    comparison_failures=[r for r in comparisons if not r.get("passed") and r["status"]!="AWAITING_COMPLETE_CAPTURE"]
    compared_orders=sum(r.get("orders",0) for r in comparisons if r.get("passed"))
    legacy=[r for r in results if r.get("status")=="LEGACY_INPUT_PRECISION"]
    diagnostics=[r["simulator_comparison"] for r in results if r.get("simulator_comparison",{}).get("diagnostic_match")]
    out={"at":iso_now(),"status":"MISMATCH" if failures else "VERIFIED" if len(sessions)>=5 and orders else "COLLECTING" if sessions else "LEGACY_INPUT_PRECISION" if legacy else "COLLECTING" if results else "AWAITING_CAPTURE",
         "engine_hash":engine,"matching_sessions":sessions,"required_sessions":5,
         "verified_order_requests":orders,"mismatches":len(failures),"cycles":results,
         "observed_sessions":sorted({r["session"] for r in results if r.get("session") and r["status"]!="MARKET_CLOSED"}),
         "closed_market_dates":sorted({r["session"] for r in results if r["status"]=="MARKET_CLOSED"}),
         "legacy_precision_sessions":sorted({r["session"] for r in legacy}),
         "diagnostic_matching_sessions":sorted({r["session"] for r in results if r.get("diagnostic_requests_match")}),
         "failed_execution_sessions":sorted({r["session"] for r in results if r.get("captured_execution_status")=="FAILED"}),
         "network_access":False,"order_authority":False,
         "simulator_comparison":{"status":"MISMATCH" if comparison_failures else "VERIFIED" if len(compared)>=5 and compared_orders else "COLLECTING" if comparisons else "AWAITING_QUALIFYING_CAPTURE" if results else "AWAITING_CAPTURE",
             "matching_sessions":compared,"required_sessions":5,"verified_order_requests":compared_orders,
             "diagnostic_matching_sessions":sorted({r["session"] for r in diagnostics}),
             "failures":comparison_failures,"engineering_ready":True},
         "scope":"Exact production requests plus independent cash/holdings/cost-basis and risk-state comparison. Five successful opens including an order are required; historical proxies cannot qualify."}
    atomic_json(data/"research/production_verification.json",out)
    return out


if __name__=="__main__":
    report=verify_all()
    print(json.dumps({k:report[k] for k in ("status","matching_sessions","verified_order_requests","mismatches")}))
