import pytest

from london_pulse.crime import check_failures


def test_no_failures_passes():
    check_failures(0, 1000)


def test_at_tolerance_passes_and_above_fails():
    check_failures(5, 1000)                      # exactly 0.5%
    with pytest.raises(SystemExit):
        check_failures(6, 1000)


def test_empty_query_does_not_divide_by_zero():
    check_failures(0, 0)


def test_failed_leaf_is_weighted_in_query_cell_units(monkeypatch):
    from london_pulse import crime

    def boom(*a, **k):
        raise RuntimeError("503")

    monkeypatch.setattr(crime, "get_json", boom)
    rows, failed = crime.fetch_cell(51.5, -0.1, 0.04, "2026-08")
    assert rows == [] and failed == pytest.approx(1.0)   # 16 leaves x 1/16 = the one query cell


def _fake_fetch(calls, bad_months=()):
    def fetch(lat0, lon0, size, month, depth=0):
        calls.append((lat0, lon0, month))
        if month in bad_months:
            return [], 1.0
        lon, lat = lon0 + size / 2, lat0 + size / 2
        return [(int(lon // 0.005), int(lat // 0.005), "burglary", lon, lat)], 0

    return fetch


def test_cached_months_not_refetched_and_output_identical(monkeypatch, tmp_path):
    from london_pulse import crime

    cells = [(0, 0), (1, 0), (0, 1)]
    calls = []
    monkeypatch.setattr(crime, "fetch_cell", _fake_fetch(calls))
    first = crime.month_results(cells, "2026-09", tmp_path)
    assert len(calls) == 3
    second = crime.month_results(cells, "2026-09", tmp_path)
    assert len(calls) == 3  # nothing refetched
    assert second == first
    # a new cell fetches only itself
    crime.month_results(cells + [(5, 5)], "2026-09", tmp_path)
    assert len(calls) == 4


def test_failed_cells_are_not_cached(monkeypatch, tmp_path):
    from london_pulse import crime

    monkeypatch.setattr(crime, "fetch_cell", _fake_fetch([], bad_months=("2026-08",)))
    crime.month_results([(0, 0), (1, 0)], "2026-08", tmp_path)
    assert crime.load_month_cache(tmp_path, "2026-08") == {}


def test_grid_change_invalidates_cache(monkeypatch, tmp_path):
    from london_pulse import crime

    calls = []
    monkeypatch.setattr(crime, "fetch_cell", _fake_fetch(calls))
    crime.month_results([(0, 0)], "2026-09", tmp_path)
    monkeypatch.setattr(crime, "CELL", 0.01)
    crime.month_results([(0, 0)], "2026-09", tmp_path)
    assert len(calls) == 2
