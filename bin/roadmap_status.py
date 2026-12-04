#!/usr/bin/env python3
"""The /status page of roadmap.homerslotr.com: server uptime, tick rate, latency.

Reads the SQLite that bin/netmon writes (read-only) and serves:

  /status       the page (open to logged-out visitors, like the board itself)
  /api/status   its JSON; ?range=24h (default) or ?range=7d

## Public vs admin

Same rule as bin/roadmap_public.py: the payload itself differs, so hiding things
in the page is never the privacy mechanism. A logged-out visitor gets uptime,
tick rate and latency for the realms players can be on -- the live season and
any archived season that still starts at boot. A caller holding `serverlog`
(the admin monitor capability) also gets the WiFi link (band, signal, bitrate),
the alert log and the on-demand test realm. Never on either: IP addresses, the
gateway address, the WiFi network name or anything else that maps the home
network.

## Cost

Every request is answered from a 30 s cache per (range, detail) pair, so a busy
page reads SQLite at most twice a minute; the 7-day aggregation is ~60k rows in
Python. The game servers are not involved at all.
"""
from __future__ import annotations

import os
import sqlite3
import statistics
import threading
import time
from pathlib import Path

DB_PATH = Path(os.environ.get(
    "NETMON_DB", Path.home() / ".local/state/nwn-netmon/netmon.sqlite3"))
INTERNET = ("cloudflare", "quad9")
RANGES = {"24h": (86400, 600), "7d": (7 * 86400, 3600)}
CACHE_S = 30
NOW_WINDOW = 300

_cache: dict = {}
_lock = threading.Lock()


def _pct(vals: list[float], p: float) -> float | None:
    """Nearest-rank percentile; None for no data."""
    if not vals:
        return None
    s = sorted(vals)
    k = max(0, min(len(s) - 1, int(round(p / 100.0 * (len(s) - 1)))))
    return s[k]


def _r(v, nd=1):
    return None if v is None else round(v, nd)


def _best_internet(rows: list[tuple]) -> dict[int, tuple]:
    """Per cycle, the better of the two resolvers: (loss_pct, rtt_avg).

    "Better" = lower loss, then lower latency -- so one resolver having a bad
    minute is not reported as the server's whole internet being bad.
    """
    by_ts: dict[int, tuple] = {}
    for ts, target, sent, recv, avg in rows:
        if target not in INTERNET or not sent:
            continue
        cand = (100.0 * (sent - recv) / sent, avg)
        cur = by_ts.get(ts)
        if cur is None or (cand[0], cand[1] if cand[1] is not None else 1e9) < \
                (cur[0], cur[1] if cur[1] is not None else 1e9):
            by_ts[ts] = cand
    return by_ts


def _link_stats(samples: list[tuple]) -> dict:
    """samples: [(ts, loss_pct, rtt_avg)] -> p50/p95 latency + mean loss."""
    rtts = [a for _, _, a in samples if a is not None]
    losses = [l for _, l, _ in samples]
    return {"p50_ms": _r(_pct(rtts, 50)), "p95_ms": _r(_pct(rtts, 95)),
            "loss_pct": _r(statistics.mean(losses), 2) if losses else None,
            "checks": len(samples)}


def build(range_key: str, detail: bool) -> dict:
    span, bucket = RANGES.get(range_key, RANGES["24h"])
    now = int(time.time())
    start = now - span
    out: dict = {"generated_at": now, "range": range_key, "bucket_s": bucket,
                 "available": False}
    if not DB_PATH.exists():
        return out
    db = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=5)
    try:
        first = db.execute("SELECT MIN(ts) FROM ping").fetchone()[0]
        if first is None:
            return out
        out["available"] = True
        out["monitoring_since"] = first

        pings = db.execute(
            "SELECT ts, target, sent, recv, rtt_avg FROM ping WHERE ts >= ?",
            (start,)).fetchall()
        inet = sorted((ts, l, a) for ts, (l, a) in _best_internet(pings).items())
        router = sorted((ts, 100.0 * (s - r) / s if s else 0.0, a)
                        for ts, t, s, r, a in pings if t == "router")

        def now_of(samples):
            recent = [x for x in samples if x[0] >= now - NOW_WINDOW]
            st = _link_stats(recent)
            return {"rtt_ms": st["p50_ms"], "loss_pct": st["loss_pct"],
                    "fresh": bool(recent)}

        out["now"] = {"internet": now_of(inet), "router": now_of(router)}
        out["summary"] = {"internet": _link_stats(inet), "router": _link_stats(router)}

        # Buckets aligned to the bucket size, oldest first.
        b0 = start - start % bucket
        nb = (now - b0) // bucket + 1
        t_axis = [b0 + i * bucket for i in range(nb)]

        def bucketize(samples, fn):
            groups: list[list] = [[] for _ in range(nb)]
            for s in samples:
                i = (s[0] - b0) // bucket
                if 0 <= i < nb:
                    groups[i].append(s)
            return [fn(g) if g else None for g in groups]

        series = {"t": t_axis}
        for name, samples in (("internet", inet), ("router", router)):
            series[f"{name}_p50"] = bucketize(samples, lambda g: _r(_pct([a for _, _, a in g if a is not None], 50)))
            series[f"{name}_p95"] = bucketize(samples, lambda g: _r(_pct([a for _, _, a in g if a is not None], 95)))
            series[f"{name}_loss"] = bucketize(samples, lambda g: _r(statistics.mean(l for _, l, _ in g), 2))

        # ---- realms
        rrows = db.execute(
            "SELECT ts, realm, role, label, enabled, active, since, tick_min, tick_med "
            "FROM realm WHERE ts >= ? ORDER BY ts", (now - 7 * 86400,)).fetchall()
        latest: dict[str, tuple] = {}
        for row in rrows:
            latest[row[1]] = row
        realms = []
        for name, row in sorted(latest.items(), key=lambda kv: (
                {"live": 0, "archive": 1}.get(kv[1][2], 2), [-ord(c) for c in kv[1][3]])):
            _, _, role, label, enabled, active, since, tmin, tmed = row
            public = role == "live" or (role == "archive" and enabled)
            if not public and not (detail and (role == "dev" or active)):
                continue
            mine = [r for r in rrows if r[1] == name]
            fresh = row[0] >= now - 180

            def uptime(sec):
                xs = [r[5] for r in mine if r[0] >= now - sec]
                return _r(100.0 * sum(xs) / len(xs), 2) if xs else None

            in_range = [r for r in mine if r[0] >= start]
            ticks = [r[7] for r in in_range if r[7] is not None]
            realms.append({
                "label": label, "role": role, "public": public,
                "up": bool(active) and fresh, "since": since if active else None,
                # The test realm is off by design (bin/test-realm), so an uptime
                # figure for it would only ever read as an outage.
                "uptime_24h": None if role == "dev" else uptime(86400),
                "uptime_7d": None if role == "dev" else uptime(7 * 86400),
                "tick_now_min": tmin if fresh else None,
                "tick_now_med": tmed if fresh else None,
                "tick_p05": _r(_pct(ticks, 5), 0),
                "series_tick_min": bucketize(
                    [(r[0], r[7]) for r in in_range],
                    lambda g: (min(v for _, v in g if v is not None)
                               if any(v is not None for _, v in g) else None)),
                "series_up_pct": bucketize(
                    [(r[0], r[5]) for r in in_range],
                    lambda g: _r(100.0 * sum(v for _, v in g) / len(g), 1)),
            })
        out["realms"] = realms
        out["series"] = series

        if detail:
            w = db.execute("SELECT ts, iface, band, freq, signal, tx_mbit, rx_mbit "
                           "FROM wifi ORDER BY ts DESC LIMIT 1").fetchone()
            if w:
                out["link"] = {"ts": w[0], "iface": w[1], "band": w[2], "freq": w[3],
                               "signal_dbm": w[4], "tx_mbit": w[5], "rx_mbit": w[6]}
            bands = db.execute("SELECT band, COUNT(*) FROM wifi WHERE ts >= ? "
                               "GROUP BY band", (start,)).fetchall()
            out["band_share"] = {b or "unknown": n for b, n in bands}
            out["alerts_open"] = [
                {"key": k, "started": s, "message": m} for k, s, m in db.execute(
                    "SELECT key, started, message FROM alerts WHERE cleared IS NULL "
                    "ORDER BY started DESC")]
            out["alerts_recent"] = [
                {"key": k, "started": s, "cleared": c, "message": m}
                for k, s, c, m in db.execute(
                    "SELECT key, started, cleared, message FROM alerts "
                    "WHERE cleared IS NOT NULL ORDER BY started DESC LIMIT 15")]
        return out
    finally:
        db.close()


def status_payload(range_key: str, detail: bool) -> dict:
    range_key = range_key if range_key in RANGES else "24h"
    key = (range_key, detail)
    with _lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < CACHE_S:
            return hit[1]
    try:
        payload = build(range_key, detail)
    except sqlite3.Error as exc:
        payload = {"available": False, "error": f"database unavailable ({exc.__class__.__name__})"}
    with _lock:
        _cache[key] = (time.time(), payload)
    return payload


STATUS_PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Server status — Homer's LotR</title>
<style>
.viz-root{color-scheme:light;
  --page:#f9f9f9;--surface-1:#ffffff;--text-primary:#191919;--text-secondary:#666666;
  --grid:#e7e7e7;--axis:#c2c2c2;--border:rgba(11,11,11,.10);--series-1:#257de0;
  --good:#0aac23;--warning:#fbb315;--critical:#dc3c3d}
@media (prefers-color-scheme:dark){.viz-root{color-scheme:dark;
  --page:#0b0b0b;--surface-1:#191919;--text-primary:#efefef;--text-secondary:#9c9c9c;
  --grid:#303030;--axis:#474747;--border:rgba(255,255,255,.10);--series-1:#338ced}}
*{box-sizing:border-box}
body{margin:0;background:var(--page);color:var(--text-primary);
  font:15px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1040px;margin:0 auto;padding:20px 16px 48px}
header{display:flex;flex-wrap:wrap;align-items:baseline;gap:8px 16px;margin-bottom:6px}
h1{font-size:24px;margin:0}
h2{font-size:17px;margin:28px 0 10px}
a{color:var(--series-1)}
.sub{color:var(--text-secondary);font-size:13px}
.row{display:flex;flex-wrap:wrap;gap:12px}
.card{background:var(--surface-1);border:1px solid var(--border);border-radius:10px;padding:14px 16px}
.realm{flex:1 1 300px}
.realm h3{margin:0 0 8px;font-size:16px;display:flex;justify-content:space-between;gap:8px}
.chip{display:inline-flex;align-items:center;gap:6px;font-size:13px;font-weight:600}
.chip .ico{display:inline-grid;place-items:center;width:18px;height:18px;border-radius:50%;
  color:#fff;font-size:11px;line-height:1}
.chip.good .ico{background:var(--good)} .chip.critical .ico{background:var(--critical)}
.chip.warning .ico{background:var(--warning);color:#0b0b0b}
.chip.neutral .ico{background:var(--axis);color:var(--text-primary)}
.kv{display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:10px}
.kv div b{display:block;font-size:20px;font-weight:600}
.kv div span{color:var(--text-secondary);font-size:12px}
.tile{flex:1 1 200px}
.tile b{display:block;font-size:26px;font-weight:600}
.tile span{color:var(--text-secondary);font-size:12px}
.seg{display:inline-flex;border:1px solid var(--border);border-radius:8px;overflow:hidden}
.seg button{background:var(--surface-1);color:var(--text-primary);border:0;padding:6px 12px;
  font:inherit;font-size:13px;cursor:pointer}
.seg button[aria-pressed=true]{background:var(--series-1);color:#fff}
.chart{position:relative;margin-top:12px}
.chart h4{margin:0;font-size:14px}
.chart svg{display:block;width:100%;height:auto;overflow:visible}
.chart .tip{position:absolute;pointer-events:none;background:var(--surface-1);
  border:1px solid var(--border);border-radius:8px;padding:6px 9px;font-size:12px;
  box-shadow:0 2px 8px rgba(0,0,0,.15);white-space:nowrap;display:none}
.tip b{font-size:14px}
details{margin-top:6px;font-size:13px}
table{border-collapse:collapse;font-variant-numeric:tabular-nums}
td,th{padding:2px 10px 2px 0;text-align:right}
th:first-child,td:first-child{text-align:left}
.note{color:var(--text-secondary);font-size:13px;margin:6px 0 0}
.admin{border-left:3px solid var(--series-1)}
.alert{margin:4px 0}
</style></head>
<body class="viz-root"><main>
<header><h1>Server status</h1><a href="/">← Roadmap</a>
<span class="seg" role="group" aria-label="Time range">
<button data-r="24h" aria-pressed="true">24 hours</button><button data-r="7d" aria-pressed="false">7 days</button></span></header>
<p class="sub" id="asof">Loading…</p>
<section id="admin"></section>
<h2>Game servers</h2><div class="row" id="realms"></div>
<h2>Connection</h2>
<div class="row" id="tiles"></div>
<div class="card chart" id="c-inet"></div>
<div class="card chart" id="c-router"></div>
<h2>Server frame rate</h2>
<p class="note">How many times a second the game server runs its main loop. Higher is better; a dip is a moment when the server was busy and the game could feel sluggish. Each point is the slowest second in that period.</p>
<div id="ticks"></div>
<p class="note">Uptime counts only time the monitor was running, so the box's own daily 3 AM reboot is mostly left out; a server restart or crash is counted. Times are in your local time zone.</p>
</main>
<script>
"use strict";
let RANGE = "24h", DATA = null;
const $ = (id) => document.getElementById(id);
const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
const fmtMs = (v) => v == null ? "—" : (v < 10 ? v.toFixed(1) : Math.round(v)) + " ms";
const fmtPct = (v, d = 2) => v == null ? "—" : v.toFixed(d) + "%";
const fmtWhen = (ts) => new Date(ts * 1000).toLocaleString([], {weekday: "short", hour: "2-digit", minute: "2-digit"});
function fmtDur(s){ if (s == null) return "—"; const d = Math.floor(s/86400), h = Math.floor(s%86400/3600), m = Math.floor(s%3600/60);
  return d ? `${d}d ${h}h` : h ? `${h}h ${m}m` : `${m}m`; }
function chip(ok, upText, downText){ const c = el("span", "chip " + (ok ? "good" : "critical"));
  c.append(el("span", "ico", ok ? "✓" : "✕"), el("span", null, ok ? upText : downText)); return c; }
function kv(parent, value, label){ const d = el("div"); d.append(el("b", null, value), el("span", null, label)); parent.append(d); }

function lineChart(host, title, sub, t, line, band, fmt){
  host.textContent = "";
  host.append(el("h4", null, title), el("div", "sub", sub));
  const W = 960, H = 220, L = 48, R = 12, T = 12, B = 26;
  const vals = line.concat(band ? band : []).filter(v => v != null);
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`); svg.setAttribute("role", "img");
  svg.setAttribute("aria-label", title);
  const mk = (n, a) => { const e = document.createElementNS(ns, n); for (const k in a) e.setAttribute(k, a[k]); return e; };
  if (!vals.length){ host.append(el("p", "note", "No data for this period yet.")); return; }
  let max = Math.max(...vals) * 1.1; const step = niceStep(max / 4); max = Math.ceil(max / step) * step || 1;
  const x = (i) => L + (W - L - R) * (t.length < 2 ? 0 : i / (t.length - 1));
  const y = (v) => T + (H - T - B) * (1 - v / max);
  for (let v = 0; v <= max + 1e-9; v += step){
    svg.append(mk("line", {x1: L, x2: W - R, y1: y(v), y2: y(v), stroke: v === 0 ? "var(--axis)" : "var(--grid)", "stroke-width": 1}));
    const tx = mk("text", {x: L - 6, y: y(v) + 4, "text-anchor": "end", "font-size": 11, fill: "var(--text-secondary)"});
    tx.textContent = fmt(v, true); svg.append(tx);
  }
  const span = t[t.length - 1] - t[0], every = span > 2 * 86400 ? 86400 : 4 * 3600;
  t.forEach((ts, i) => { if (ts % every === 0 || (every === 86400 && new Date(ts*1000).getHours() === 0 && new Date(ts*1000).getMinutes() === 0)){
    const tx = mk("text", {x: x(i), y: H - 6, "text-anchor": "middle", "font-size": 11, fill: "var(--text-secondary)"});
    const d = new Date(ts * 1000);
    tx.textContent = every === 86400 ? d.toLocaleDateString([], {weekday: "short", day: "numeric"}) : d.toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"});
    svg.append(tx); } });
  const path = (arr) => { let d = "", pen = false; arr.forEach((v, i) => { if (v == null){ pen = false; return; }
    d += (pen ? "L" : "M") + x(i).toFixed(1) + "," + y(v).toFixed(1); pen = true; }); return d; };
  if (band){
    let d = "", seg = [];
    const flush = () => { if (seg.length){ d += "M" + seg.map(i => x(i).toFixed(1) + "," + y(band[i]).toFixed(1)).join("L")
      + "L" + seg.slice().reverse().map(i => x(i).toFixed(1) + "," + y(line[i]).toFixed(1)).join("L") + "Z"; } seg = []; };
    band.forEach((v, i) => { if (v == null || line[i] == null) flush(); else seg.push(i); }); flush();
    svg.append(mk("path", {d, fill: "var(--series-1)", "fill-opacity": 0.10, stroke: "none"}));
  }
  svg.append(mk("path", {d: path(line), fill: "none", stroke: "var(--series-1)", "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round"}));
  const last = line.map((v, i) => [v, i]).filter(p => p[0] != null).pop();
  if (last){ svg.append(mk("circle", {cx: x(last[1]), cy: y(last[0]), r: 4, fill: "var(--series-1)", stroke: "var(--surface-1)", "stroke-width": 2})); }
  const cross = mk("line", {y1: T, y2: H - B, stroke: "var(--axis)", "stroke-width": 1, visibility: "hidden"});
  const dot = mk("circle", {r: 4, fill: "var(--series-1)", stroke: "var(--surface-1)", "stroke-width": 2, visibility: "hidden"});
  svg.append(cross, dot);
  const hit = mk("rect", {x: L, y: T, width: W - L - R, height: H - T - B, fill: "transparent", tabindex: 0});
  svg.append(hit);
  const wrap = el("div"); wrap.style.position = "relative"; wrap.append(svg);
  const tip = el("div", "tip"); wrap.append(tip); host.append(wrap);
  const show = (i) => {
    const v = line[i]; cross.setAttribute("x1", x(i)); cross.setAttribute("x2", x(i)); cross.setAttribute("visibility", "visible");
    if (v != null){ dot.setAttribute("cx", x(i)); dot.setAttribute("cy", y(v)); dot.setAttribute("visibility", "visible"); } else dot.setAttribute("visibility", "hidden");
    tip.textContent = ""; tip.append(el("b", null, v == null ? "no data" : fmt(v)));
    if (band && band[i] != null) tip.append(el("div", null, "slowest 5%: " + fmt(band[i])));
    tip.append(el("div", "sub", fmtWhen(t[i])));
    tip.style.display = "block";
    const r = svg.getBoundingClientRect(), px = x(i) / W * r.width;
    tip.style.left = Math.min(Math.max(0, px + 12), r.width - tip.offsetWidth) + "px"; tip.style.top = "8px";
  };
  const idxAt = (clientX) => { const r = svg.getBoundingClientRect(); const fx = (clientX - r.left) / r.width * W;
    return Math.max(0, Math.min(t.length - 1, Math.round((fx - L) / (W - L - R) * (t.length - 1)))); };
  let cur = t.length - 1;
  hit.addEventListener("pointermove", (e) => { cur = idxAt(e.clientX); show(cur); });
  hit.addEventListener("pointerleave", () => { tip.style.display = "none"; cross.setAttribute("visibility", "hidden"); dot.setAttribute("visibility", "hidden"); });
  hit.addEventListener("focus", () => show(cur));
  hit.addEventListener("blur", () => { tip.style.display = "none"; cross.setAttribute("visibility", "hidden"); dot.setAttribute("visibility", "hidden"); });
  hit.addEventListener("keydown", (e) => { if (e.key === "ArrowLeft"){ cur = Math.max(0, cur - 1); show(cur); } if (e.key === "ArrowRight"){ cur = Math.min(t.length - 1, cur + 1); show(cur); } });
  const det = el("details"); det.append(el("summary", null, "Show as table"));
  const tb = el("table"); const hr = el("tr"); hr.append(el("th", null, "Period starting"), el("th", null, "Value"));
  if (band) hr.append(el("th", null, "Slowest 5%")); tb.append(hr);
  t.forEach((ts, i) => { if (line[i] == null) return; const r = el("tr"); r.append(el("td", null, fmtWhen(ts)), el("td", null, fmt(line[i])));
    if (band) r.append(el("td", null, band[i] == null ? "—" : fmt(band[i]))); tb.append(r); });
  det.append(tb); host.append(det);
}
function niceStep(raw){ if (!(raw > 0)) return 1; const p = Math.pow(10, Math.floor(Math.log10(raw))); const f = raw / p;
  return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 5 ? 5 : 10) * p; }

function render(){
  const d = DATA;
  if (!d || !d.available){ $("asof").textContent = d && d.error ? d.error : "No monitoring data yet — check back in a few minutes."; return; }
  $("asof").textContent = `Updated ${new Date(d.generated_at * 1000).toLocaleTimeString()} · monitoring since ${new Date(d.monitoring_since * 1000).toLocaleString()} · refreshes every minute`;
  const rs = $("realms"); rs.textContent = "";
  for (const r of d.realms){
    const c = el("div", "card realm"); const h = el("h3"); let st = chip(r.up, "Online", "Offline");
    if (r.role === "dev" && !r.up){ st = el("span", "chip neutral"); st.append(el("span", "ico", "–"), el("span", null, "Off — on demand")); }
    h.append(el("span", null, r.label + (r.public ? "" : " (admin only)")), st); c.append(h);
    const g = el("div", "kv");
    kv(g, r.up && r.since ? fmtDur(d.generated_at - r.since) : "—", "up for");
    kv(g, fmtPct(r.uptime_24h), "uptime, 24 hours");
    kv(g, fmtPct(r.uptime_7d), "uptime, 7 days");
    kv(g, r.tick_now_med == null ? "—" : Math.round(r.tick_now_med) + "/s", "frame rate now");
    c.append(g); rs.append(c);
  }
  const ti = $("tiles"); ti.textContent = "";
  const tile = (value, label) => { const c = el("div", "card tile"); c.append(el("b", null, value), el("span", null, label)); ti.append(c); };
  tile(fmtMs(d.now.internet.rtt_ms), "server → internet, last 5 minutes");
  tile(fmtMs(d.now.router.rtt_ms), "server → home router, last 5 minutes");
  tile(fmtPct(d.summary.internet.loss_pct), "packets lost to the internet, " + (RANGE === "7d" ? "7 days" : "24 hours"));
  const s = d.series, lbl = RANGE === "7d" ? "hourly" : "every 10 minutes";
  lineChart($("c-inet"), "Latency from the server to the internet", `Typical round trip (line) and the slowest 5% of checks (shaded), ${lbl}. This is the server's half of your ping; your own connection adds to it.`,
            s.t, s.internet_p50, s.internet_p95, (v, ax) => ax ? Math.round(v) : fmtMs(v));
  lineChart($("c-router"), "Latency from the server to its home router", `Should sit at a few milliseconds. When it climbs, the server's own WiFi is the bottleneck, ${lbl}.`,
            s.t, s.router_p50, s.router_p95, (v, ax) => ax ? Math.round(v) : fmtMs(v));
  const tk = $("ticks"); tk.textContent = "";
  for (const r of d.realms){ if (!r.series_tick_min.some(v => v != null)) continue;
    const c = el("div", "card chart"); tk.append(c);
    lineChart(c, r.label + " — frame rate", `Slowest second, ${lbl}. 5th percentile for the period: ${r.tick_p05 == null ? "—" : r.tick_p05 + "/s"}.`,
              s.t, r.series_tick_min, null, (v, ax) => ax ? Math.round(v) : Math.round(v) + " frames/s"); }
  const ad = $("admin"); ad.textContent = "";
  if (d.link){
    const c = el("div", "card admin"); c.append(el("h3", null, "Admin — host link"));
    const l = d.link, okBand = l.band === "5" || l.band === "6" || l.band === "wired";
    const ch = el("span", "chip " + (okBand ? "good" : "warning")); ch.append(el("span", "ico", okBand ? "✓" : "!"),
      el("span", null, l.band === "wired" ? "Wired" : l.band ? `${l.band} GHz WiFi` : String(l.band)));
    c.append(ch);
    const g = el("div", "kv"); kv(g, l.signal_dbm == null ? "—" : l.signal_dbm + " dBm", "signal");
    kv(g, l.tx_mbit == null ? "—" : l.tx_mbit + " Mbit/s", "send rate"); kv(g, l.rx_mbit == null ? "—" : l.rx_mbit + " Mbit/s", "receive rate");
    const share = d.band_share || {}, tot = Object.values(share).reduce((a, b) => a + b, 0);
    kv(g, tot ? Math.round(100 * (share["2.4"] || 0) / tot) + "%" : "—", "time on 2.4 GHz this period");
    c.append(g);
    c.append(el("h4", null, d.alerts_open.length ? "Open alerts" : "No open alerts"));
    for (const a of d.alerts_open) c.append(el("div", "alert", `⚠ since ${fmtWhen(a.started)} — ${a.message}`));
    if (d.alerts_recent.length){ const det = el("details"); det.append(el("summary", null, "Recent alerts"));
      for (const a of d.alerts_recent) det.append(el("div", "alert", `${fmtWhen(a.started)} → ${fmtWhen(a.cleared)} — ${a.message}`)); c.append(det); }
    ad.append(c);
  }
}
async function load(){
  try { const r = await fetch("/api/status?range=" + RANGE, {credentials: "same-origin"}); DATA = await r.json(); }
  catch (e){ $("asof").textContent = "Could not reach the status service."; return; }
  render();
}
document.querySelectorAll(".seg button").forEach(b => b.addEventListener("click", () => {
  RANGE = b.dataset.r; document.querySelectorAll(".seg button").forEach(x => x.setAttribute("aria-pressed", String(x === b))); load(); }));
load(); setInterval(load, 60000);
</script></body></html>
"""
