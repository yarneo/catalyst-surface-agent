from scripts.audit_quote_coverage import compare_gaps


def test_historical_check_uses_last_available_quote_and_preserves_live_tape():
    import copy
    rows = [{"at": f"2026-01-02T15:{minute}:00Z", "quotes": {}} for minute in ("00","01","02","05")]
    original = copy.deepcopy(rows)
    def fetch(*args):
        for ts, ask in [("14:59:59", 100.1), ("15:00:00.000000001", 110), ("15:02:00",100.2)]:
            yield {"t": f"2026-01-02T{ts}Z", "bp":100, "ap":ask}
    result = compare_gaps(rows, ["A"], fetch)
    assert result == {"A": {"rejected_live": 4, "usable_historical": 2}}
    assert rows == original
