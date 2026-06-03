#!/usr/bin/env python3
"""Live terminal dashboard (Part E).

Polls the Intelligence API and renders store metrics, the conversion funnel, the
zone heatmap, and active anomalies, refreshing in place. Run it alongside the
event replay (or the live pipeline) to watch numbers move as events arrive — the
pipeline -> API -> dashboard path is genuinely connected.

    python dashboard/live_dashboard.py --api http://localhost:8000 --store ST1008

Falls back to a plain-text renderer if `rich` is not installed.
"""
from __future__ import annotations

import argparse
import time

import requests


def fetch(api: str, path: str):
    return requests.get(api.rstrip("/") + path, timeout=5).json()


def snapshot(api: str, store: str) -> dict:
    return {
        "metrics": fetch(api, f"/stores/{store}/metrics"),
        "funnel": fetch(api, f"/stores/{store}/funnel"),
        "heatmap": fetch(api, f"/stores/{store}/heatmap"),
        "anomalies": fetch(api, f"/stores/{store}/anomalies"),
        "health": fetch(api, "/health"),
    }


def _feed(health: dict, store: str) -> str:
    s = next((x for x in health.get("stores", []) if x["store_id"] == store), None)
    if not s:
        return "no feed"
    return f"STALE_FEED ({s['lag_seconds']}s)" if s["stale_feed"] else f"live ({s['lag_seconds']}s lag)"


def render_rich(api: str, store: str, interval: float):
    from rich.console import Console, Group
    from rich.live import Live
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text

    console = Console()

    def build():
        snap = snapshot(api, store)
        m, fn, hm, an = snap["metrics"], snap["funnel"], snap["heatmap"], snap["anomalies"]

        kpis = Table.grid(expand=True)
        kpis.add_column(justify="center"); kpis.add_column(justify="center")
        kpis.add_column(justify="center"); kpis.add_column(justify="center")
        kpis.add_row(
            Text(f"{m['unique_visitors']}\nvisitors", style="bold cyan", justify="center"),
            Text(f"{m['conversion_rate']*100:.1f}%\nconversion", style="bold green", justify="center"),
            Text(f"{m['current_queue_depth']}\nqueue now", style="bold yellow", justify="center"),
            Text(f"{m['abandonment_rate']*100:.1f}%\nabandon", style="bold magenta", justify="center"),
        )

        funnel = Table(title="Funnel (sessions)", expand=True)
        funnel.add_column("Stage"); funnel.add_column("Sessions", justify="right")
        funnel.add_column("Bar"); funnel.add_column("Drop", justify="right", style="red")
        mx = max(1, *(s["sessions"] for s in fn["stages"]))
        for s in fn["stages"]:
            bar = "█" * int(28 * s["sessions"] / mx)
            funnel.add_row(s["stage"], str(s["sessions"]), f"[purple]{bar}",
                           f"{s['drop_off_pct']:.0f}%" if s["drop_off_pct"] else "")

        heat = Table(title="Zone Heatmap", expand=True)
        heat.add_column("Zone"); heat.add_column("Intensity"); heat.add_column("Visits", justify="right")
        for c in hm["cells"][:8]:
            blocks = "▮" * int(c["intensity"] / 10)
            heat.add_row(c["zone_id"], f"[purple]{blocks} {c['intensity']:.0f}", str(c["visits"]))
        if not hm["cells"]:
            heat.add_row("—", "no zone data", "")

        anoms = Table(title="Anomalies", expand=True)
        anoms.add_column("Type"); anoms.add_column("Sev"); anoms.add_column("Action")
        style = {"INFO": "dim", "WARN": "yellow", "CRITICAL": "bold red"}
        for a in an["anomalies"][:6]:
            anoms.add_row(a["type"], f"[{style.get(a['severity'],'')}]{a['severity']}", a["suggested_action"])
        if not an["anomalies"]:
            anoms.add_row("—", "[green]clear", "no active anomalies")

        header = Text(f"  Store {store}   ·   feed: {_feed(snap['health'], store)}"
                      f"   ·   {time.strftime('%H:%M:%S')}"
                      + ("   ·   [low-confidence sample]" if not m["data_confidence"] else ""),
                      style="bold white on #241a4d")
        body = Table.grid(expand=True)
        body.add_column(ratio=1); body.add_column(ratio=1)
        body.add_row(funnel, anoms)
        body.add_row(heat, "")
        return Panel(Group(header, Panel(kpis, title="North Star"), body),
                     title="🛍  Store Intelligence — Live", border_style="purple")

    with Live(build(), console=console, refresh_per_second=4, screen=False) as live:
        while True:
            time.sleep(interval)
            try:
                live.update(build())
            except Exception as exc:  # keep the dashboard alive across API blips
                live.update(Panel(Text(f"API unreachable: {exc}", style="red")))


def render_plain(api: str, store: str, interval: float):
    while True:
        try:
            snap = snapshot(api, store)
            m, fn, an = snap["metrics"], snap["funnel"], snap["anomalies"]
            print("\033c", end="")  # clear
            print(f"Store {store} · feed {_feed(snap['health'], store)} · {time.strftime('%H:%M:%S')}")
            print(f"visitors={m['unique_visitors']}  conversion={m['conversion_rate']*100:.1f}%  "
                  f"queue={m['current_queue_depth']}  abandon={m['abandonment_rate']*100:.1f}%")
            print("Funnel: " + "  ".join(f"{s['stage']}={s['sessions']}" for s in fn["stages"]))
            for a in an["anomalies"][:6]:
                print(f"  [{a['severity']}] {a['type']}: {a['suggested_action']}")
        except Exception as exc:
            print(f"API unreachable: {exc}")
        time.sleep(interval)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--api", default="http://localhost:8000")
    ap.add_argument("--store", default="ST1008")
    ap.add_argument("--interval", type=float, default=2.0)
    args = ap.parse_args()
    try:
        import rich  # noqa
        render_rich(args.api, args.store, args.interval)
    except ImportError:
        render_plain(args.api, args.store, args.interval)


if __name__ == "__main__":
    main()
