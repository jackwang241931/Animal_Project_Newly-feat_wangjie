"""Consistent statistics and bounded plotting projections, shared by all three pages."""
from collections import defaultdict
from contextlib import closing
from datetime import datetime
import json
from math import ceil
from statistics import mean, median, stdev


def night(t, config):
    h = datetime.fromtimestamp(t).hour
    return h >= config.night_hour or h < config.day_hour


def view_payload(
    result,
    kind,
    channels,
    start,
    end,
    table,
    page=0,
    cancel=lambda: False,
    include_spill=False,
    projection=None,
    summary_channels=None,
    chart_channels=None,
    dashboard_channels=None,
):
    rows, more = result.page(table, kind, channels, start, end, page)
    if projection is not None:
        selected_channels = list(channels)
        selected = set(selected_channels)
        return {
            **projection,
            "rows": rows,
            "more": more,
            "table": table,
            "page": page,
            "selected_channels": selected_channels,
            "selected_statistics": [
                item for item in projection.get("statistics", [])
                if item["ch"] in selected
            ],
        }
    statistics, series = [], {}
    with closing(result.connect()) as db:
        saved = db.execute(
            "SELECT value FROM metadata WHERE key='source_summary'"
        ).fetchone()
    source_summary = json.loads(saved[0]) if saved else {}
    summary_fields = {
        "weight": ("体重", "w0", "覆盖", "延迟", "次数", "净体重", "通道状态备注"),
        "food": ("进食", "饮食", "食物", "通道状态备注"),
        "water": ("饮水", "通道状态备注"),
    }[kind]
    selected_channels = set(channels)
    chart_channels = set(chart_channels or channels)
    summary_channels = tuple(summary_channels or channels)
    for ch in summary_channels:
        if cancel():
            raise InterruptedError()
        weights = (
            result.select("weights", kind, [ch], start, end)
            if kind == "weight"
            else []
        )
        events = (
            result.select("events", kind, [ch], start, end) if kind != "weight" else []
        )
        valid_w = [
            r for r in weights if r["status"] == "有效" and r["weight"] is not None
        ]
        valid_e = [
            r
            for r in events
            if (
                r["status"] == "有效"
                or include_spill
                and any(flag in r["status"] for flag in ("洒料", "洒水"))
            )
            and r["amount"] is not None
        ]
        with closing(result.connect()) as db:
            # Aggregate dense raw samples in SQLite, never send a million rows to Qt.
            raw = (
                [
                    tuple(r)
                    for r in db.execute(
                        "SELECT AVG(t),AVG(raw),AVG(w0),AVG(net) FROM samples WHERE ch=? AND kind='weight' "
                        "AND t>=? AND t<? AND raw IS NOT NULL GROUP BY CAST(t/? AS INT) ORDER BY AVG(t)",
                        (ch, start, end, max(30, ceil((end - start) / 5000))),
                    )
                ]
                if kind == "weight" and ch in chart_channels
                else []
            )
            observed = db.execute(
                "SELECT 1 FROM samples WHERE ch=? AND kind=? AND t>=? AND t<? AND status='有效' LIMIT 1",
                (ch, kind, start, end),
            ).fetchone() is not None
            legacy = (
                [
                    tuple(r)
                    for r in db.execute(
                        "SELECT t,legacy_body FROM packets WHERE ch=? AND t>=? AND t<? AND legacy_body>0 ORDER BY t",
                        (ch, start, end),
                    )
                ]
                if kind == "weight" and ch in chart_channels
                else []
            )
            # Coverage is an estimate from available neighbouring observations,
            # not first/last event span or a fictional count of filled-in samples.
            coverage = db.execute(
                "SELECT COALESCE(SUM(CASE WHEN gap>0 AND gap<=? THEN gap ELSE 0 END),0) FROM "
                "(SELECT t-LAG(t) OVER(ORDER BY t) gap FROM samples WHERE ch=? AND kind=? AND status='有效' AND t>=? AND t<?)",
                (result.config.gap_seconds, ch, kind, start, end),
            ).fetchone()[0]
        amounts = [r["amount"] for r in valid_e]
        hourly = defaultdict(float)
        for r in valid_e:
            dt = datetime.fromtimestamp(r["t1"]).replace(
                minute=0, second=0, microsecond=0
            )
            hourly[dt.timestamp()] += r["amount"]
        day = sum(r["amount"] for r in valid_e if not night(r["t1"], result.config))
        dark = sum(r["amount"] for r in valid_e if night(r["t1"], result.config))
        values = [r["weight"] for r in valid_w]
        baselines = [r["w0"] for r in valid_w if r["w0"] is not None]
        delays = [r["delay"] for r in valid_w if r["delay"] is not None]
        durations = [r["duration"] for r in valid_e if r["duration"] is not None]
        total = sum(amounts)
        record_count = len(valid_w) if kind == "weight" else len(valid_e)
        statistics.append(
            {
                "ch": ch,
                "count": record_count,
                "total": total if observed or valid_e else None,
                "mean": mean(values) if values else None,
                "sd": stdev(values) if len(values) > 1 else None,
                "median": median(values) if values else None,
                "baseline_mean": mean(baselines) if baselines else None,
                "median_delay": median(delays) if delays else None,
                "last": valid_w[-1]["weight"] if valid_w else None,
                "day": day if observed or valid_e else None,
                "night": dark if observed or valid_e else None,
                "duration": sum(durations),
                "single": mean(amounts) if amounts else None,
                "frequency": record_count / (coverage / 3600)
                if coverage and kind != "weight"
                else None,
                "coverage": coverage / 3600 if observed else None,
                "review": sum(
                    r["status"] != "有效"
                    for r in (weights if kind == "weight" else events)
                ),
                "status": "有数据"
                if record_count
                else "暂无有效体重"
                if kind == "weight" and raw
                else "无该类原始数据"
                if not observed
                else "暂无有效事件",
                "source_summary": {
                    key: value
                    for key, value in source_summary.get(str(ch), {}).items()
                    if any(word in str(key) for word in summary_fields)
                    and key != "通道"
                },
            }
        )
        trend = defaultdict(list)
        for r in valid_w:
            trend[int(r["t"] // 3600) * 3600].append(r["weight"])
        if ch in chart_channels:
            series[ch] = {
                "events": valid_e,
                "weights": weights,
                "raw": raw,
                "legacy": legacy,
                "hourly": sorted(hourly.items()),
                "trend": [(t, median(v)) for t, v in sorted(trend.items())],
            }
    payload = {
        "rows": rows,
        "more": more,
        "statistics": statistics,
        "selected_statistics": [
            item for item in statistics if item["ch"] in selected_channels
        ],
        "selected_channels": list(channels),
        "series": series,
        "kind": kind,
        "result_id": id(result),
        "source": result.source,
        "start": start,
        "end": end,
        "table": table,
        "page": page,
        "mode": result.mode,
        "config": result.config,
        "include_spill": include_spill,
    }
    if dashboard_channels:
        payload["dashboard"] = dashboard_payload(
            result, kind, dashboard_channels, start, end, cancel, include_spill
        )
    else:
        payload["dashboard"] = {}
    return payload


def dashboard_payload(result, kind, channels, start, end, cancel=lambda: False, include_spill=False):
    """Bounded time series for one analysis domain across the ready channels."""
    bucket = max(30, ceil((end - start) / 5000))
    channels = tuple(channels)
    if not channels:
        return {}
    marks = ",".join("?" for _ in channels)
    output = {ch: {"events": [], "weights": [], "legacy": []} for ch in channels}
    with closing(result.connect()) as db:
        if cancel():
            raise InterruptedError()
        if kind in {"food", "water"}:
            status_clause = (
                "(status='有效' OR status LIKE '%洒料%' OR status LIKE '%洒水%')"
                if include_spill
                else "status='有效'"
            )
            rows = db.execute(
                "SELECT ch,MAX(t2),SUM(amount) FROM events "
                f"WHERE ch IN ({marks}) AND kind=? "
                f"AND t1>=? AND t2<? AND amount IS NOT NULL AND {status_clause} "
                "GROUP BY ch,CAST(t2/? AS INT) ORDER BY ch,MAX(t2)",
                (*channels, kind, start, end, bucket),
            )
            for ch, timestamp, amount in rows:
                output[ch]["events"].append((float(timestamp), float(amount)))
        elif kind == "weight":
            rows = db.execute(
                f"SELECT ch,AVG(t),AVG(weight),COUNT(*) FROM weights WHERE ch IN ({marks}) "
                "AND t>=? AND t<? AND status='有效' AND weight IS NOT NULL "
                "GROUP BY ch,CAST(t/? AS INT) ORDER BY ch,AVG(t)",
                (*channels, start, end, bucket),
            )
            for ch, timestamp, weight, _count in rows:
                output[ch]["weights"].append((float(timestamp), float(weight)))
            if cancel():
                raise InterruptedError()
            rows = db.execute(
                f"SELECT ch,AVG(t),AVG(legacy_body) FROM packets WHERE ch IN ({marks}) "
                "AND t>=? AND t<? AND legacy_body>0 "
                "GROUP BY ch,CAST(t/? AS INT) ORDER BY ch,AVG(t)",
                (*channels, start, end, bucket),
            )
            for ch, timestamp, weight in rows:
                output[ch]["legacy"].append((float(timestamp), float(weight)))
    return output
