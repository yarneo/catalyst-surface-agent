import numpy as np
import pandas as pd
from trading_bot.portfolio_research import Experiment, forward_gate, simulate, target_weights
from trading_bot.portfolio_policy import DEFAULT_CONFIG


def test_whole_portfolio_weights_keep_reserves_and_caps():
    w = target_weights(regime_on=True,qqq_vol=.18,verdict="HEALTHY", etf_targets={},spec=Experiment("x"),policy=DEFAULT_CONFIG)
    assert w["QLD"] == .7
    assert w.get("QQQ",0) == 0  # QLD concentration guard
    assert sum(w.values()) <= .980001
    assert w["BIL"] >= .099999


def test_live_health_block_applies_to_all_risk_budget_variants():
    for name in ("production_70","cap_50","cap_60","stress_70","risk_cap_25"):
        w = target_weights(regime_on=True,qqq_vol=.18,verdict="FAST_TRIPPED",etf_targets={},spec=Experiment(name,cap=name),policy=DEFAULT_CONFIG)
        assert w["QLD"] == 0


def test_research_is_causal_and_forward_starts_with_new_capital():
    idx = pd.bdate_range("2025-01-01",periods=230)
    prices = pd.DataFrame({s: np.linspace(100,130,len(idx)) for s in ("QQQ","QLD","DBMF","KMLM","BIL")},index=idx)
    health = pd.Series("HEALTHY",index=idx)
    args=(pd.DataFrame(index=idx),health,Experiment("x"),DEFAULT_CONFIG)
    first=simulate(prices,prices,*args)
    changed=prices.copy()
    changed.iloc[-1]*=.8
    second=simulate(changed,changed,*args)
    assert first[:-1] == second[:-1]
    forward=simulate(prices,prices,*args,start_after=str(idx[-2].date()))
    assert len(forward)==1
    assert forward[0]["equity"] < 100000  # first fill pays cost; no invented earlier profit
    assert forward[0]["cash"] >= 1990


def test_missing_pead_data_cannot_look_like_a_valid_zero_return_strategy():
    assert simulate(None,pd.DataFrame(),None,None,Experiment("pead",pead_weight=.1),DEFAULT_CONFIG) is None


def test_intraday_freeze_cannot_reuse_an_open_that_already_happened():
    from datetime import date
    from scripts.portfolio_lab import freeze_manifest
    manifest = freeze_manifest("example", {}, date(2025,11,10), at="2025-11-11T16:00:00+00:00")
    idx = pd.bdate_range("2025-01-01", "2025-11-12")
    prices = pd.DataFrame({s:np.linspace(100,130,len(idx)) for s in ("QQQ","QLD","DBMF","KMLM","BIL")}, index=idx)
    result = simulate(prices, prices, pd.DataFrame(index=idx), pd.Series("HEALTHY",index=idx),
                      Experiment("x"), DEFAULT_CONFIG, start_after=manifest["start_after"])
    assert [row["date"] for row in result] == ["2025-11-12"]


def test_even_profitable_history_cannot_bypass_parity_gate():
    baseline=[{"date":str(i),"return":0,"cost":0,"turnover":0} for i in range(100)]
    candidate=[{**r,"return":.001} for r in baseline]
    gate=forward_gate(candidate,baseline,parity={"passed":False,"blockers":["missing production replay"]})
    assert not gate["eligible"]
    assert "missing production replay" in gate["reasons"]


def test_production_orchestrator_replay_cannot_access_network_or_private_state():
    from trading_bot.broker.replay import replay_cycle
    from trading_bot.live.executor import ExecutorState
    from dataclasses import asdict
    from trading_bot.portfolio_policy import default_policy
    idx=pd.bdate_range("2025-01-01",periods=260)
    frames={s:pd.DataFrame({"close":np.linspace(100,130,len(idx)),
                           "open":np.linspace(100,130,len(idx)),"volume":100000,
                           "high":np.linspace(101,131,len(idx)),"low":np.linspace(99,129,len(idx))},index=idx)
            for s in ("QQQ","QLD","DBMF","KMLM","BIL")}
    snapshot={"cash":100000,"last_equity":100000,"positions":{},
              "state":asdict(ExecutorState(peak_equity=100000,day_start_equity=100000)),
              "at":(idx[-1]+pd.Timedelta(days=1,hours=15)).isoformat()+"+00:00",
              "signal_session":str(idx[-1].date()),"champions":{},
              "allocations":{"weights":{"regime":.7},"verdicts":{"regime":"HEALTHY"}},
              "policy":default_policy()}
    result=replay_cycle(snapshot,frames,{s:130 for s in frames})
    assert result["network_access"] is False
    assert result["order_authority"] is False
    assert result["cash"] >= 1990
    assert result["positions"]["QLD"]["qty"] > 0
    assert result["orders"]


def test_archived_daily_dates_across_both_dst_transitions():
    from trading_bot.archive_frames import read_frames
    days = ["2025-03-07T00:00:00-05:00", "2025-03-10T00:00:00-04:00",
            "2025-10-31T00:00:00-04:00", "2025-11-03T00:00:00-05:00"]
    def frame(stamps):
        return read_frames({"A": {"index": stamps, "columns": ["close"], "data": [[i] for i in range(len(stamps))]}})["A"]
    assert [t.isoformat() for t in frame(days).index] == days
    assert frame(["2025-11-03T00:00:00+00:00"]).index[0].day == 3
    assert frame(["2025-11-03"]).index.tz is None
    import pytest
    with pytest.raises(ValueError, match="mixed"):
        frame(["2025-11-03", days[0]])


def test_preopen_successor_can_seal_today_but_not_after_open():
    from datetime import date
    from scripts.portfolio_lab import freeze_manifest
    before = freeze_manifest("new", {}, date(2025, 11, 6), at="2025-11-07T14:29:59Z")
    after = freeze_manifest("new", {}, date(2025, 11, 6), at="2025-11-07T14:30:00Z")
    assert before["start_after"] == "2025-11-06" and after["start_after"] == "2025-11-07"


def test_capture_compatibility_includes_every_decision_source(tmp_path):
    from scripts.verify_portfolio_replays import compatible_capture_engines, READERS
    from trading_bot.broker.evidence import engine_fingerprint
    import hashlib, json
    for name in (*READERS, "scripts/run_portfolio.py", "src/trading_bot/live/executor.py"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("original")
    old = engine_fingerprint(tmp_path)
    release = tmp_path/"releases"/"old"
    release.mkdir(parents=True)
    (release/"manifest.json").write_text(json.dumps({"files": {p:hashlib.sha256(b"original").hexdigest() for p in READERS}}))
    (tmp_path/READERS[0]).write_text("new offline reader")
    def compatible():
        return compatible_capture_engines(tmp_path, tmp_path/"releases", engine_fingerprint(tmp_path))
    assert old in compatible()
    (tmp_path/"src/trading_bot/live/executor.py").write_text("changed live trading")
    assert old not in compatible()
