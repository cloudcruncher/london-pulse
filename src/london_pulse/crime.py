"""Street-level crime for Greater London from data.police.uk, aggregated to a ~500 m grid.

Only counts per grid cell and category are published (never individual crimes). Writes site/api/v1/crime.json.
Run monthly: python -m london_pulse.crime
"""

import gzip
import json
import math
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

import duckdb

from .http import get_json

API = "https://data.police.uk/api"
CELL = 0.005  # output grid (degrees, ~550 m x 350 m)
QUERY_CELL = (
    0.01  # request area; split in four if the API says there are too many results
)
MONTHS = 3
MAX_FAILED_SHARE = (
    0.005  # fail the run if more than this share of queried cells could not be fetched
)


def month_list(last: str, n: int) -> list[str]:
    y, m = int(last[:4]), int(last[5:7])
    out = []
    for _ in range(n):
        out.append(f"{y:04d}-{m:02d}")
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return out[::-1]  # oldest first


def check_failures(
    failed: int, queried: int, tolerance: float = MAX_FAILED_SHARE
) -> None:
    """Refuse to publish when too many cells are missing: an undercount would read as a safe area."""
    if queried and failed / queried > tolerance:
        raise SystemExit(
            f"{failed} of {queried} crime cells failed ({failed / queried:.2%} > {tolerance:.1%}); refusing to publish."
        )


def fetch_cell(
    lat0: float, lon0: float, size: float, month: str, depth: int = 0
) -> tuple[list[tuple[int, int, str, float, float]], float]:
    """Crimes in one request area, and how much of it failed (in whole query-cell units: a leaf sub-cell at depth d counts 1/4**d)."""
    lat1, lon1 = lat0 + size, lon0 + size
    poly = f"{lat0:.5f},{lon0:.5f}:{lat0:.5f},{lon1:.5f}:{lat1:.5f},{lon1:.5f}:{lat1:.5f},{lon0:.5f}"
    try:
        crimes = get_json(f"{API}/crimes-street/all-crime?poly={poly}&date={month}")
    except Exception:  # noqa: BLE001 - 503 (>10k results) or 400: split, otherwise give up on this cell
        if depth >= 2:
            return [], 1 / 4**depth
        h = size / 2
        parts = [
            fetch_cell(lat0 + dy, lon0 + dx, h, month, depth + 1)
            for dy in (0, h)
            for dx in (0, h)
        ]
        return [r for rows, _ in parts for r in rows], sum(f for _, f in parts)
    out = []
    for c in crimes:
        loc = c.get("location") or {}
        try:
            lon, lat = float(loc["longitude"]), float(loc["latitude"])
            out.append(
                (
                    math.floor(lon / CELL),
                    math.floor(lat / CELL),
                    c["category"],
                    lon,
                    lat,
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
    return out, 0


CACHE_VERSION = 1  # bump if fetch_cell's row format or semantics change


def _cache_path(cache_dir: Path, month: str) -> Path:
    return cache_dir / f"{month}.json.gz"


def load_month_cache(cache_dir: Path, month: str) -> dict[tuple[int, int], list]:
    """Cached rows per query cell for one month ({} if absent, unreadable or from another grid)."""
    try:
        with gzip.open(_cache_path(cache_dir, month), "rt") as f:
            d = json.load(f)
        if (
            d["version"] != CACHE_VERSION
            or d["cell"] != CELL
            or d["query_cell"] != QUERY_CELL
        ):
            return {}
        return {
            tuple(int(v) for v in k.split(",")): [tuple(r) for r in rows]
            for k, rows in d["cells"].items()
        }
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def save_month_cache(
    cache_dir: Path, month: str, done: dict[tuple[int, int], list]
) -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    tmp = _cache_path(cache_dir, month).with_suffix(".tmp")
    with gzip.open(tmp, "wt") as f:
        json.dump(
            {
                "version": CACHE_VERSION,
                "cell": CELL,
                "query_cell": QUERY_CELL,
                "month": month,
                "cells": {f"{x},{y}": rows for (x, y), rows in sorted(done.items())},
            },
            f,
            separators=(",", ":"),
        )
    tmp.replace(_cache_path(cache_dir, month))


def month_results(
    cells: list[tuple[int, int]], month: str, cache_dir: Path
) -> list[tuple[list, float]]:
    """Per-cell (rows, failed) for one month, fetching only cells missing from the on-disk cache.

    Published months are effectively immutable, so a month whose failures are within tolerance is
    cached (successful cells only, so a failed cell is retried next run) and never refetched.
    """
    cached = load_month_cache(cache_dir, month)
    todo = [c for c in cells if c not in cached]
    print(f"{month}: {len(cells) - len(todo)} cells cached, {len(todo)} to fetch")
    fetched: dict[tuple[int, int], tuple[list, float]] = {}
    if todo:
        with ThreadPoolExecutor(max_workers=6) as ex:
            for c, res in zip(
                todo,
                ex.map(
                    lambda c: fetch_cell(
                        c[1] * QUERY_CELL, c[0] * QUERY_CELL, QUERY_CELL, month
                    ),
                    todo,
                ),
            ):
                fetched[c] = res
    results = [(cached[c], 0.0) if c in cached else fetched[c] for c in cells]
    if todo:
        failed = sum(f for _, f in fetched.values())
        try:
            check_failures(failed, len(cells))
        except SystemExit:
            print(f"{month}: over failure tolerance; not cached")
        else:
            done = {
                c: [list(r) for r in rows] for c, (rows, f) in fetched.items() if f == 0
            }
            save_month_cache(
                cache_dir,
                month,
                {**{c: cached[c] for c in cells if c in cached}, **done},
            )
    return results


def build(fsa_parquet: Path, api_dir: Path, months: int = MONTHS) -> None:
    last = get_json(f"{API}/crime-last-updated")["date"][:7]
    ms = month_list(last, months)
    bbox = duckdb.sql(
        f"SELECT min(lon), max(lon), min(lat), max(lat) FROM '{fsa_parquet}' WHERE lon IS NOT NULL AND lat IS NOT NULL AND lat BETWEEN 51.2 AND 51.8 AND lon BETWEEN -0.6 AND 0.4"
    ).fetchone()
    occupied = {
        (math.floor(lon / QUERY_CELL), math.floor(lat / QUERY_CELL))
        for lon, lat in duckdb.sql(
            f"SELECT lon, lat FROM '{fsa_parquet}' WHERE lat BETWEEN 51.2 AND 51.8 AND lon BETWEEN -0.6 AND 0.4"
        ).fetchall()
    }
    cells = sorted(
        {
            (x + dx, y + dy)
            for x, y in occupied
            for dx in (-1, 0, 1)
            for dy in (-1, 0, 1)
        }
    )
    print(f"months {ms}; {len(cells)} query cells in {bbox}")
    counts: dict[tuple, dict] = {}
    cats: list[str] = []
    failed = queried = 0
    points: list[
        tuple[float, float, str]
    ] = []  # kept in work/ for neighbourhoods.py, never published
    cache_dir = fsa_parquet.parent / "crime"
    for old in cache_dir.glob("*.json.gz") if cache_dir.is_dir() else []:
        if old.name.removesuffix(".json.gz") not in ms:
            old.unlink()  # keep the cache to months still in the window
    for mi, month in enumerate(ms):
        results = month_results(cells, month, cache_dir)
        total = 0
        queried += len(cells)
        failed += sum(f for _, f in results)
        for rows, _ in results:
            for ix, iy, cat, lon, lat in rows:
                points.append((lon, lat, cat))
                if cat not in cats:
                    cats.append(cat)
                rec = counts.setdefault((ix, iy), {"m": [0] * len(ms), "c": {}})
                rec["m"][mi] += 1
                if mi == len(ms) - 1:
                    rec["c"][cat] = rec["c"].get(cat, 0) + 1
                total += 1
        print(f"{month}: {total} crimes")
    print(f"failed cells: {failed} of {queried}")
    check_failures(failed, queried)
    cats.sort()
    rows = [
        [ix, iy, [rec["c"].get(c, 0) for c in cats], *rec["m"][:-1]]
        for (ix, iy), rec in sorted(counts.items())
    ]
    (api_dir / "crime.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "as_of": ms[-1],
                "generated": date.today().isoformat(),
                "months": ms,
                "cell": CELL,
                "queried_cells": queried,
                "failed_cells": round(failed, 2),
                "categories": cats,
                "cells": rows,
                "source": "data.police.uk street-level crime",
                "licence": "Open Government Licence v3.0",
                "method": "Crimes with a recorded location counted per ~550 x 350 m grid cell; cells with no crimes are omitted. failed_cells counts query areas the API could not return after two splits.",
            },
            separators=(",", ":"),
        )
    )
    print(f"{len(rows)} grid cells written")
    con = duckdb.connect()
    con.execute("CREATE TABLE p (lon DOUBLE, lat DOUBLE, cat VARCHAR)")
    con.executemany("INSERT INTO p VALUES (?, ?, ?)", points)
    con.execute(
        f"COPY p TO '{fsa_parquet.parent / 'crime_points.parquet'}' (FORMAT parquet)"
    )
    (fsa_parquet.parent / "crime_months.json").write_text(json.dumps(ms))


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[2]
    build(root / "work" / "latest.parquet", root / "site" / "api" / "v1")
