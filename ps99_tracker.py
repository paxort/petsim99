#!/usr/bin/env python3
"""
PS99 RAP history tracker + demand signals.

Polls Big Games' public API for RAP and exist counts, stores every snapshot in a
local SQLite file, and compares snapshots over time to flag items whose price and
supply are moving.

Usage:
    python ps99_tracker.py snapshot                 # take one snapshot now
    python ps99_tracker.py watch                    # snapshot every 4h, forever
    python ps99_tracker.py report                   # signals over the last 24h
    python ps99_tracker.py report --window 72 --category Pet --top 40
    python ps99_tracker.py history "huge cat"       # RAP/exist history for an item
    python ps99_tracker.py export                   # write docs/data.json for the website

No third-party packages needed. This only reads the public API; it does not touch
the game in any way.
"""

import argparse
import json
import os
import sqlite3
import statistics
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime

BASE_URL = "https://ps99.biggamesapi.io/api"
DB_PATH = "ps99_tracker.db"
DEFAULT_INTERVAL = 4 * 3600  # RAP is cached for ~4h server-side, so polling faster is pointless
MIN_INTERVAL = 600
USER_AGENT = "ps99-rap-tracker/1.0 (personal use)"
SQLITE_MAX_INT = 2**63 - 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS observations (
    snap_id INTEGER NOT NULL REFERENCES snapshots(id),
    key TEXT NOT NULL,
    rap INTEGER,
    exist INTEGER,
    PRIMARY KEY (snap_id, key)
);
CREATE INDEX IF NOT EXISTS idx_obs_key ON observations(key);
"""


# --------------------------------------------------------------------------- API

def fetch(endpoint, retries=3):
    """GET /api/<endpoint> and return the 'data' list."""
    url = f"{BASE_URL}/{endpoint}"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(1, retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                payload = json.load(resp)
            if payload.get("status") != "ok":
                raise RuntimeError(f"API error from {url}: {payload.get('error')}")
            return payload["data"]
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            if attempt == retries:
                raise RuntimeError(f"Failed to fetch {url}: {exc}") from exc
            time.sleep(5 * attempt)


def parse_entries(data):
    """Turn the API list into {item_key: value}.

    Each entry looks like:
      {"category": "Pet", "configData": {"id": "Huge Cat", "pt": 1, "sh": true}, "value": 123}
    """
    out = {}
    for entry in data:
        cfg = entry.get("configData") or {}
        if "id" not in cfg or entry.get("value") is None:
            continue
        key = "|".join([
            str(entry.get("category", "?")),
            str(cfg["id"]),
            str(cfg.get("pt", 0)),
            "1" if cfg.get("sh") else "0",
            str(cfg.get("tn", 0)),
        ])
        try:
            value = int(entry["value"])
        except (TypeError, ValueError, OverflowError):
            continue
        if abs(value) > SQLITE_MAX_INT:
            continue  # absurd value SQLite can't store; not a real price or count
        out[key] = value
    return out


def pretty_name(key):
    category, item_id, pt, shiny, tn = key.split("|")
    parts = []
    if pt == "1":
        parts.append("Golden")
    elif pt == "2":
        parts.append("Rainbow")
    if shiny == "1":
        parts.append("Shiny")
    parts.append(item_id)
    if category != "Pet" and tn not in ("0", "None"):
        parts.append(f"(Tier {tn})")
    return " ".join(parts)


# ----------------------------------------------------------------------- storage

def connect():
    conn = sqlite3.connect(DB_PATH)
    conn.executescript(SCHEMA)
    return conn


def take_snapshot(conn):
    rap = parse_entries(fetch("rap"))
    exists = parse_entries(fetch("exists"))
    if not rap and not exists:
        raise RuntimeError("API returned no usable data; nothing stored.")

    ts = int(time.time())
    with conn:
        snap_id = conn.execute("INSERT INTO snapshots (ts) VALUES (?)", (ts,)).lastrowid
        rows = [(snap_id, k, rap.get(k), exists.get(k)) for k in set(rap) | set(exists)]
        conn.executemany(
            "INSERT INTO observations (snap_id, key, rap, exist) VALUES (?, ?, ?, ?)", rows
        )
    print(f"[{datetime.fromtimestamp(ts):%Y-%m-%d %H:%M}] snapshot #{snap_id}: "
          f"{len(rap)} RAP values, {len(exists)} exist counts, {len(rows)} items")


def load_series(conn, since_ts):
    """Return {key: [(ts, rap, exist), ...]} oldest -> newest."""
    rows = conn.execute(
        """SELECT o.key, s.ts, o.rap, o.exist
           FROM observations o JOIN snapshots s ON s.id = o.snap_id
           WHERE s.ts >= ? ORDER BY s.ts""",
        (since_ts,),
    )
    series = defaultdict(list)
    for key, ts, rap, exist in rows:
        series[key].append((ts, rap, exist))
    return series


# ---------------------------------------------------------------------- signals

def pct_change(new, old):
    if new is None or old is None or old <= 0:
        return None
    return (new - old) / old


def volatility(points):
    """Std dev of snapshot-to-snapshot RAP % changes (None if too little data)."""
    steps = []
    for (_, prev, _), (_, cur, _) in zip(points, points[1:]):
        change = pct_change(cur, prev)
        if change is not None:
            steps.append(change)
    return statistics.stdev(steps) if len(steps) >= 2 else None


def classify(rap_chg, exist_chg, threshold):
    """Plain-English read of how price and supply moved together."""
    if rap_chg is None:
        return "-"
    supply = exist_chg if exist_chg is not None else 0.0
    if rap_chg >= threshold:
        return "SCARCITY" if supply <= 0.01 else "STRONG DEMAND"
    if rap_chg <= -threshold:
        return "OVERSUPPLY" if supply >= threshold else "COOLING"
    return "-"


def fmt_num(n):
    if n is None:
        return "-"
    for limit, suffix in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(n) >= limit:
            return f"{n / limit:.2f}{suffix}"
    return str(int(n))


def fmt_pct(x):
    return "-" if x is None else f"{x * 100:+.1f}%"


# --------------------------------------------------------------------- commands

def cmd_snapshot(args):
    take_snapshot(connect())


def cmd_watch(args):
    interval = max(args.interval, MIN_INTERVAL)
    conn = connect()
    print(f"Watching. Snapshot every {interval / 3600:.1f}h. Ctrl+C to stop.")
    while True:
        try:
            take_snapshot(conn)
        except RuntimeError as exc:
            print(f"  skipped this cycle: {exc}")
        time.sleep(interval)


def cmd_report(args):
    conn = connect()
    latest = conn.execute("SELECT ts FROM snapshots ORDER BY ts DESC LIMIT 1").fetchone()
    if not latest:
        sys.exit("No snapshots yet. Run: python ps99_tracker.py snapshot")
    latest_ts = latest[0]

    window_s = args.window * 3600
    lookback = max(window_s, 7 * 86400)
    series = load_series(conn, latest_ts - lookback)

    snap_count = conn.execute(
        "SELECT COUNT(*) FROM snapshots WHERE ts >= ?", (latest_ts - lookback,)
    ).fetchone()[0]
    if snap_count < 2:
        sys.exit("Need at least 2 snapshots to compare. Run 'snapshot' again later (or use 'watch').")

    threshold = args.threshold / 100
    target = latest_ts - window_s
    results = []

    for key, points in series.items():
        if points[-1][0] != latest_ts:
            continue  # not present in the newest snapshot
        if args.category and key.split("|")[0].lower() != args.category.lower():
            continue
        _, cur_rap, cur_exist = points[-1]
        if cur_rap is None or cur_rap < args.min_rap:
            continue
        if len(points) < 2:
            continue

        base_ts, base_rap, base_exist = min(points[:-1], key=lambda p: abs(p[0] - target))
        rap_chg = pct_change(cur_rap, base_rap)
        exist_chg = pct_change(cur_exist, base_exist)
        vol = volatility(points)
        score = ((rap_chg or 0.0) - 0.5 * (exist_chg or 0.0)) * 100

        results.append({
            "name": pretty_name(key), "rap": cur_rap, "rap_chg": rap_chg,
            "exist": cur_exist, "exist_chg": exist_chg, "vol": vol, "score": score,
            "signal": classify(rap_chg, exist_chg, threshold),
            "span_h": (latest_ts - base_ts) / 3600,
        })

    if not results:
        sys.exit("No items matched your filters (try lowering --min-rap).")

    sort_keys = {
        "score": lambda r: r["score"],
        "rap": lambda r: r["rap_chg"] if r["rap_chg"] is not None else -9,
        "exist": lambda r: r["exist_chg"] if r["exist_chg"] is not None else -9,
        "vol": lambda r: r["vol"] if r["vol"] is not None else -1,
    }
    results.sort(key=sort_keys[args.sort], reverse=not args.ascending)

    typical_span = statistics.median(r["span_h"] for r in results)
    print(f"\nLatest snapshot: {datetime.fromtimestamp(latest_ts):%Y-%m-%d %H:%M}  |  "
          f"{snap_count} snapshots in the last {lookback / 86400:.0f}d  |  "
          f"comparing over ~{typical_span:.1f}h (asked for {args.window}h)")
    if typical_span < args.window * 0.5:
        print("  Note: not enough history for the full window yet; changes cover a shorter span.")

    header = f"{'Item':<40}{'RAP':>10}{'RAP chg':>10}{'Exist':>10}{'Exist chg':>11}{'Vol':>8}  Signal"
    print("\n" + header)
    print("-" * len(header) + "-------------")
    for r in results[: args.top]:
        vol = "-" if r["vol"] is None else f"{r['vol'] * 100:.1f}%" + ("*" if r["vol"] >= 0.10 else "")
        print(f"{r['name'][:39]:<40}{fmt_num(r['rap']):>10}{fmt_pct(r['rap_chg']):>10}"
              f"{fmt_num(r['exist']):>10}{fmt_pct(r['exist_chg']):>11}{vol:>8}  {r['signal']}")

    print(
        "\nSignals (change over the window, threshold = "
        f"{args.threshold:g}%):\n"
        "  SCARCITY       RAP up, supply flat or shrinking\n"
        "  STRONG DEMAND  RAP up even though supply is growing\n"
        "  OVERSUPPLY     RAP down while supply grows\n"
        "  COOLING        RAP down, supply not growing\n"
        "  Vol            std dev of RAP % change per snapshot; * = 10% or more (risky/manipulable)\n"
        "  Sort score     RAP change minus half of exist change (a rough heuristic, not a prediction)"
    )


EXPORT_WINDOWS = (24, 72, 168)  # hours; the website offers these as tabs


def _r4(x):
    return None if x is None else round(x, 4)


def cmd_export(args):
    """Write a compact JSON file that docs/index.html reads."""
    conn = connect()
    latest = conn.execute("SELECT ts FROM snapshots ORDER BY ts DESC LIMIT 1").fetchone()
    if not latest:
        sys.exit("No snapshots yet. Run: python ps99_tracker.py snapshot")
    latest_ts = latest[0]
    since = latest_ts - args.days * 86400

    snaps = [r[0] for r in conn.execute(
        "SELECT ts FROM snapshots WHERE ts >= ? ORDER BY ts", (since,))]
    index = {ts: i for i, ts in enumerate(snaps)}
    series = load_series(conn, since)

    items = []
    for key, points in series.items():
        if points[-1][0] != latest_ts:
            continue
        cur_rap, cur_exist = points[-1][1], points[-1][2]
        if cur_rap is None or cur_rap < args.min_rap:
            continue

        changes = {}
        prior = points[:-1]
        for hours in EXPORT_WINDOWS:
            if not prior:
                break
            target = latest_ts - hours * 3600
            base_ts, base_rap, base_exist = min(prior, key=lambda p: abs(p[0] - target))
            if latest_ts - base_ts < hours * 3600 * 0.5:
                continue  # not enough history for this window yet
            changes[str(hours)] = [_r4(pct_change(cur_rap, base_rap)),
                                   _r4(pct_change(cur_exist, base_exist))]

        rap_series = [None] * len(snaps)
        exist_series = [None] * len(snaps)
        for ts, rap, exist in points:
            rap_series[index[ts]] = rap
            exist_series[index[ts]] = exist

        items.append({
            "n": pretty_name(key), "c": key.split("|")[0],
            "rap": cur_rap, "ex": cur_exist, "vol": _r4(volatility(points)),
            "ch": changes, "r": rap_series, "e": exist_series,
        })

    items.sort(key=lambda i: -i["rap"])
    out_dir = os.path.dirname(args.out)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    with open(args.out, "w") as f:
        json.dump({"generated": latest_ts, "snaps": snaps, "items": items},
                  f, separators=(",", ":"))
    size_kb = os.path.getsize(args.out) / 1024
    print(f"Wrote {args.out}: {len(items)} items, {len(snaps)} snapshots, {size_kb:.0f} KB")


def cmd_history(args):
    conn = connect()
    since = int(time.time()) - args.days * 86400
    series = load_series(conn, since)
    needle = args.name.lower()
    matches = [k for k in series if needle in pretty_name(k).lower()]
    if not matches:
        sys.exit(f"No item matching '{args.name}' in the last {args.days} days.")

    matches.sort(key=lambda k: -(series[k][-1][1] or 0))
    for key in matches[: args.limit]:
        print(f"\n{pretty_name(key)}")
        print(f"  {'Time':<18}{'RAP':>12}{'Exist':>12}")
        for ts, rap, exist in series[key]:
            print(f"  {datetime.fromtimestamp(ts):%Y-%m-%d %H:%M}  {fmt_num(rap):>12}{fmt_num(exist):>12}")
    if len(matches) > args.limit:
        print(f"\n({len(matches) - args.limit} more matches; be more specific or raise --limit)")


def main():
    parser = argparse.ArgumentParser(description="PS99 RAP history tracker + demand signals")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("snapshot", help="fetch RAP + exists once and store it").set_defaults(func=cmd_snapshot)

    p = sub.add_parser("watch", help="take snapshots on a loop")
    p.add_argument("--interval", type=int, default=DEFAULT_INTERVAL, help="seconds between snapshots (default 14400)")
    p.set_defaults(func=cmd_watch)

    p = sub.add_parser("report", help="show price/supply signals")
    p.add_argument("--window", type=float, default=24, help="hours to compare over (default 24)")
    p.add_argument("--min-rap", type=int, default=10_000, help="ignore items below this RAP (default 10000)")
    p.add_argument("--threshold", type=float, default=5, help="%% move that counts as a signal (default 5)")
    p.add_argument("--category", help="e.g. Pet, Enchant, Potion, Charm, Misc")
    p.add_argument("--top", type=int, default=25)
    p.add_argument("--sort", choices=["score", "rap", "exist", "vol"], default="score")
    p.add_argument("--ascending", action="store_true", help="lowest first instead of highest first")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("export", help="write the JSON file the website reads")
    p.add_argument("--out", default="docs/data.json")
    p.add_argument("--days", type=int, default=7, help="days of history to include (default 7)")
    p.add_argument("--min-rap", type=int, default=10_000, help="skip items below this RAP (default 10000)")
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("history", help="show stored history for items matching a name")
    p.add_argument("name")
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--limit", type=int, default=3)
    p.set_defaults(func=cmd_history)

    args = parser.parse_args()
    try:
        args.func(args)
    except KeyboardInterrupt:
        print("\nStopped.")
    except RuntimeError as exc:
        sys.exit(str(exc))


if __name__ == "__main__":
    main()
