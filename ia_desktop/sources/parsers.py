"""CSV/time-series parsers, metric entry factory, error compaction, and parallel FRED batch fetcher."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from ia_desktop.core.config import fred_csv_url
from ia_desktop.net import transport


def compact_errors(errors: list[str], limit: int = 4) -> str:
    """Group duplicate ``series_id: error`` entries so repetitive errors don't flood the UI."""
    groups: dict[str, list[str]] = {}
    for e in errors:
        name, sep, msg = str(e).partition(": ")
        if not sep:
            name, msg = "", str(e)
        groups.setdefault(msg, []).append(name)
    parts: list[str] = []
    for msg, names in groups.items():
        clean_names = [n for n in names if n]
        if len(clean_names) > limit:
            label = f"{', '.join(clean_names[:limit])} 等 {len(clean_names)} 项"
        else:
            label = ", ".join(clean_names)
        parts.append(f"{label}: {msg}" if label else msg)
    return "; ".join(parts)


def parse_fred_csv(csv_text: str, max_points: int = 120) -> list[tuple[str, float]]:
    """Parse two-column ``DATE,VALUE`` FRED CSV rows, dropping missing ``.`` values."""
    out: list[tuple[str, float]] = []
    for line in csv_text.splitlines()[1:]:
        parts = line.strip().split(",")
        if len(parts) >= 2 and parts[1] not in ("", "."):
            try:
                out.append((parts[0].strip(), float(parts[1].strip())))
            except ValueError:
                pass
    return out[-max_points:] if max_points else out


def calc_delta(series: list[tuple[str, float]]) -> tuple[float | None, float | None]:
    """Return ``(latest_value, period_over_period_delta)`` for an ordered series."""
    if not series:
        return None, None
    latest = series[-1][1]
    prev = series[-2][1] if len(series) >= 2 else latest
    return latest, round(latest - prev, 4)


def make_metric_entry(
    mid: str,
    region: str,
    bank: str,
    category: str,
    label: str,
    unit: str,
    pts: list[tuple[str, float]],
) -> dict[str, Any]:
    """Build a normalized desktop metric dictionary from ``(date, value)`` points."""
    val, chg = calc_delta(pts)
    return {
        "id": mid,
        "region": region,
        "bank": bank,
        "category": category,
        "name": label,
        "label": label,
        "unit": unit,
        "value": val,
        "change": chg,
        "date": pts[-1][0],
        "status": "PASS",
        "series": [float(v) for _, v in pts],
        "dates": [str(d) for d, _ in pts],
        "points": [{"date": str(d), "value": float(v)} for d, v in pts],
    }


def fetch_fred_batch(
    series_defs: list[tuple[str, str, str, str, str]],
    region: str,
    bank_name: str,
    timeout: float = 14.0,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Fetch a batch of FRED public CSV series concurrently using the unified network transport."""
    metrics: dict[str, dict[str, Any]] = {}
    errors: list[str] = []

    def _one(defn: tuple[str, str, str, str, str]) -> tuple[str, dict[str, Any] | None, str | None]:
        fred_id, mid, label, cat, unit = defn
        url = fred_csv_url(fred_id, "2021-01-01")
        ok, _, body, _ = transport._http_get_text(url, timeout=timeout)
        if not ok:
            return mid, None, f"{fred_id}: {body}"
        pts = parse_fred_csv(body, max_points=60)
        if not pts:
            return mid, None, f"{fred_id}: empty"
        return mid, make_metric_entry(mid, region, bank_name, cat, label, unit, pts), None

    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = [pool.submit(_one, d) for d in series_defs]
        for f in as_completed(futs):
            mid, item, err = f.result()
            if item is not None:
                metrics[mid] = item
            elif err:
                errors.append(err)
    return metrics, errors
