#!/usr/bin/env python3
"""Pull GTA VI PC port data from the sources, grade every project with OUR rules,
and write data/tracker.json plus a history snapshot in data/history.json.

Sources
  - PortWatch Lab community data (live):  https://portwatch-vi.xyz/data/community.json
  - vuyp/gta6-pc-race final data (frozen 2026-11-28): data/sources/vuyp-final.json
  - BuildWatch (live list of its own hands-on tests): https://buildwatch.online/builds.js
    Raw copy kept in data/sources/buildwatch-last.json; graded BY HAND in data/buildwatch.json
  - Hand-checked entries kept by the scheduled Claude check: data/manual.json

PortWatch's own scores (siteScore, lab.score, need, ...) are never used. Only raw
measurements are read: fps, VRAM, RAM, crashes per hour, render/feature ratings.
BuildWatch's scores and status labels are never used either.

Standard library only. Run from the repo root:  python3 scripts/update.py
"""
import tempfile
import json, os, re, subprocess, sys, datetime, statistics, urllib.parse
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import timeline
import hardware
import fluxer
import gitsrc
import dmca
import hwtracks
import activity

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
PORTWATCH_URL = "https://portwatch-vi.xyz/data/community.json"
PORTWATCH_HOST = "portwatch-vi.xyz"

# ---- Our rules -------------------------------------------------------------
RULES = {
    "fps":       "Median of at least 35 fps, with 1% lows of at least 25 fps and no frame spike over 150 ms outside loading menus",
    "rt":        "Ray-traced lighting on, at Xbox Series S quality or better",
    "image":     "No immersion-breaking artefacts",
    "vram":      "16 GB of VRAM or less",
    "ram":       "32 GB of system RAM or less",
    "stability": "No crashes, or very rare ones (at most 1 per 4 hours, averaged over the last 3 runs)",
}
MEDIAN_MIN, LOW_MIN, VRAM_MAX, RAM_MAX = 35.0, 25.0, 16.0, 32.0   # RAM: site owner lowered 40 -> 32 GB on 7 Dec 2026
SPIKE_MAX_MS = 150.0              # site owner (10 Dec): no frame spike over 150 ms outside loading menus
CRASH_MAX_PER_HOUR = 0.25         # "very rare" = at most one crash per 4 hours (site owner raised it from 0.2 on 12 Dec 2026)
STABILITY_RUNS = 3                # site owner (12 Dec 2026): the crash rule uses the average of the last 3 runs of this site's
RUN_SLOT_HOURS = 3                # check (one every 3 hours, so about 9 hours); runs within one 3-hour slot count once
MIN_REPORTS = 25                  # site owner (1 Dec): standings rely only on builds with 25+ RT-on reports
WATCH_MIN = 15                    # 15-24 RT-on reports: shown on the To Watch tab, never in the standings
SLOW_FPS = 30                     # site owner (3 Dec; raised from 10 on 7 Dec, to 20 on 8 Dec, to 30 on 19 Dec): builds under 30 fps median leave the main list
SLOW_SURE_FPS = 30.5              # site owner (23 Dec): at or over this a build enters at once; closer to SLOW_FPS it crosses
                                  # the line, in or out, only when two checks in a row agree (see fps_line)
FPS_LINE_RUNS = 14                # checks kept per build in data/sources/fps-line.json
ACTIVE_HOURS = 48                 # site owner (1 Dec): a project whose repo had no push in 48 h is excluded
RT_FEATURE_MIN = 0.8              # crowd rating of lighting (Yes 1, Partly 0.5, No 0) needed to call it console-quality
RT_YES_MIN = 0.7                  # site owner (14 Dec 2026): ray tracing is graded on the figure PortWatch's site shows,
                                  # the share of RT-on ratings answering "Yes" (Partly and No count 0), and needs 0.7
RENDER_MIN = 0.9                  # crowd render rating needed for "no immersion-breaking artefacts"
# Site owner (11 Dec): the picture figure is a weighted average of PortWatch's RT-on picture rating, BuildWatch's
# graphics rating and actiVIty's fidelity, over the sources that have one.
PICTURE_WEIGHTS = {"portwatch": 2 / 3, "activity": 1 / 3}   # site owner (18 Dec 2026): BuildWatch dropped
BUILDWATCH_ACTIVE = False         # site owner (18 Dec 2026): BuildWatch has shut down; its tests are kept on file, unused
RAW_FPS_MIN = 5                   # PortWatch's raw median (see raw_fps) needs at least this many frame-rate reports
RAW_FPS_PENALTY = 2               # site owner (26 Dec 2026): fps taken off that raw median before it meets the SLOW_FPS line
FEATURE_FLOOR = 0.7               # any single feature rated below this counts as an immersion-breaking artefact


def fps_line(runs, slot, fps, as_of=None):
    """Which side of the SLOW_FPS line a build is on (site owner, 23 Dec 2026). Returns (in_standings, runs).
    runs: this build's earlier checks, oldest first, [{"t": slot, "fps", "asOf", "in"}]. SLOW_SURE_FPS or more is in at
    once; otherwise a build changes side only when this check and the one before are both on the other side. A build with
    no earlier check starts out. Two runs of the script in one slot count once, and so does the same PortWatch data
    (as_of) read twice, e.g. the cached copy while PortWatch is down."""
    before = [r for r in runs if r["t"] != slot]
    prev = before[-1] if before else None
    if prev and as_of and prev.get("asOf") == as_of:
        return prev["in"], before
    if fps >= SLOW_SURE_FPS:
        inside = True
    elif prev is None:
        inside = False
    elif (fps >= SLOW_FPS) == (prev["fps"] >= SLOW_FPS):
        inside = fps >= SLOW_FPS
    else:
        inside = prev["in"]
    return inside, (before + [{"t": slot, "fps": fps, "asOf": as_of, "in": inside}])[-FPS_LINE_RUNS:]


def raw_fps(evals):
    """PortWatch's raw median ("Typically N fps" in its stats view) for a build whose published median is blank (site
    owner, 26 Dec 2026). PortWatch publishes its median, adjusted to one reference PC, only once it has enough reports; the
    raw one is what testers got on their own PCs, all with RT on. The two are never mixed: this one only keeps a build
    under SLOW_FPS out of the standings, and is never graded nor used by the timeline or the hardware estimates.
    Testers often have faster cards than that reference PC, so RAW_FPS_PENALTY comes off it first ("counted").
    Returns {"median", "n", "counted"} or None (published median available, under WATCH_MIN RT-on reports, or under RAW_FPS_MIN)."""
    pwe = [ev["metrics"] for ev in evals if ev["source"] == "portwatch" and (ev["metrics"].get("reportsRtOn") or 0) >= WATCH_MIN]
    if not pwe or any(m.get("medianFps") is not None for m in pwe):
        return None
    f = max(pwe, key=lambda m: m["reportsRtOn"]).get("rawFps") or {}
    if num(f.get("median")) is None or (f.get("n") or 0) < RAW_FPS_MIN:
        return None
    return {"median": f["median"], "n": f["n"], "counted": round(f["median"] - RAW_FPS_PENALTY, 1)}


def fps_line_swing(builds):
    """The typical (median) check-to-check change in PortWatch's median fps, for builds within 3 fps of the line (None
    under 20 changes). Hand-checked figures (no asOf) never move by themselves, so they are left out."""
    d = sorted(abs(b["fps"] - a["fps"]) for runs in builds.values() for a, b in zip(runs, runs[1:])
               if a.get("asOf") and b.get("asOf") and abs(a["fps"] - SLOW_FPS) <= 3)
    return round(d[len(d) // 2], 1) if len(d) >= 20 else None


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def save(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


# Site owner (11 Dec): the data sources are looked up with public DNS, not the machine's own resolver, which may
# block them (e.g. a VPN's blocklist). DNS-over-HTTPS: Cloudflare, then Google, then Quad9.
DOH_HOSTS = {"buildwatch.online", "portwatch-vi.xyz", "activity.wtf"}
DOH = ["https://cloudflare-dns.com/dns-query?name={}&type=A", "https://dns.google/resolve?name={}&type=A",
       "https://dns.quad9.net:5053/dns-query?name={}&type=A"]
_doh_cache = {}


def doh_ip(host):
    if host not in _doh_cache:
        _doh_cache[host] = None
        for u in DOH:
            try:
                out = subprocess.run(["curl", "-sS", "-f", "-m", "15", "-H", "accept: application/dns-json", u.format(host)],
                                     capture_output=True, timeout=25)
                ips = [a["data"] for a in json.loads(out.stdout).get("Answer", []) if a.get("type") == 1]
                if ips:
                    _doh_cache[host] = ips[0]
                    break
            except Exception:
                continue
    return _doh_cache[host]


def curl(url, extra=()):
    host = urllib.parse.urlsplit(url).hostname
    if host in DOH_HOSTS and "--resolve" not in extra:
        ip = doh_ip(host)
        if ip:
            extra = [*extra, "--resolve", f"{host}:443:{ip}"]
    out = subprocess.run(["curl", "-sS", "-f", "-L", "-m", "40", *extra, url],
                         capture_output=True, timeout=60)
    if out.returncode != 0:
        raise RuntimeError(out.stderr.decode(errors="replace").strip())
    return out.stdout


PORTWATCH_RAW = "https://raw.githubusercontent.com/4lwayz/portwatch-vi/main/data/community.json"


def fetch_portwatch():
    """Newest of: the site itself (may be blocked) and the copy PortWatch commits to GitHub."""
    got, errs = [], []
    for fn in (fetch_portwatch_site, lambda: (json.loads(curl(PORTWATCH_RAW)), "github")):
        try:
            got.append(fn())
        except Exception as e:
            errs.append(str(e)[:200])
    if not got:
        raise RuntimeError("; ".join(errs))
    return max(got, key=lambda g: g[0].get("updated") or "")


def parse_t(iso):
    return datetime.datetime.fromisoformat(iso.replace("Z", "+00:00")) if iso else None


def repo_activity(repos, errors):
    """Last push time per repo ('owner/name' -> ISO or None if not found), cached in data/sources/repo-activity.json.
    Tries gh's GraphQL (one call per 50 repos), then the REST API (GITHUB_TOKEN if set), then plain git (GitHub, then
    the GTA HUB mirror). Every repo is asked on every run: the site shows these dates, so they must not go stale."""
    path = os.path.join(DATA, "sources", "repo-activity.json")
    cache = load(path, {"repos": {}})
    now = datetime.datetime.now(datetime.timezone.utc)
    need = sorted(set(repos))
    got, failed = {}, []
    for i in range(0, len(need), 50):
        chunk = need[i:i + 50]
        q = "query{" + " ".join(
            f'r{j}: repository(owner: {json.dumps(r.split("/")[0])}, name: {json.dumps(r.split("/")[1])}){{pushedAt}}'
            for j, r in enumerate(chunk)) + "}"
        try:
            out = subprocess.run(["gh", "api", "graphql", "-f", f"query={q}"], capture_output=True, timeout=90)
            data = (json.loads(out.stdout or b"{}").get("data") or {})
            if not data:
                raise RuntimeError(out.stderr.decode(errors="replace")[:200] or "no data")
            for j, r in enumerate(chunk):
                got[r] = (data.get(f"r{j}") or {}).get("pushedAt")   # None: not found or private
        except Exception:
            failed += chunk
    tok = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    rest_errors = 0
    unreached = set()

    def ask(r):
        """REST first; if the API is closed to this machine (cloud sessions only reach their own repo), read the
        date of the newest commit with a blobless shallow git fetch, which works for any public repo."""
        try:
            extra = ["-H", "Accept: application/vnd.github+json"] + (["-H", f"Authorization: Bearer {tok}"] if tok else [])
            out = subprocess.run(["curl", "-sS", "-L", "-m", "30", "-w", "\n%{http_code}", *extra,
                                  f"https://api.github.com/repos/{r}"], capture_output=True, timeout=45)
            body, code = out.stdout.decode(errors="replace").rsplit("\n", 1)
            if code == "404":
                return r, "missing"
            if code == "200":
                return r, json.loads(body).get("pushed_at")
        except Exception:
            pass
        # Plain git: GitHub first, then the GTA HUB mirror if GitHub cannot be reached (not if the repo is gone).
        try:
            iso, via = gitsrc.head_date(r)
            if via == "missing":
                return r, "missing"
            if iso:
                return r, iso
        except Exception:
            pass
        return r, "error"

    if failed:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=8) as ex:
            for r, v in ex.map(ask, failed):
                if v == "missing":
                    got[r] = None
                elif v == "error":
                    rest_errors += 1
                    unreached.add(r.lower())
                else:
                    got[r] = v
    if rest_errors:
        errors.append(f"GitHub: could not check activity for {rest_errors} repos, so they are kept in")
    t = now_iso()
    for r, v in got.items():
        cache["repos"][r.lower()] = {"pushedAt": v, "found": v is not None, "checked": t}
    save(path, cache)
    # A repo that could not be asked this time keeps its last known push date but is marked unverified, so an
    # outdated cache never excludes a project that may well have been updated since.
    res = {}
    for r in repos:
        c = cache["repos"].get(r.lower())
        res[r.lower()] = dict(c or {}, unverified=True) if r.lower() in unreached else c
    return res


BUILDWATCH_URL = "https://buildwatch.online/builds.js"


def apply_spike(checks, m, max_ms, p99_ms):
    """Frame-spike part of the frame rate rule: no frame over SPIKE_MAX_MS outside loading menus.
    A known worst frame over the limit fails. So does a 99th percentile over it (1% of frames were that slow, so
    spikes that long certainly happened). A pass needs the worst frame time to be known and within the limit;
    a median and 1% lows that pass with no worst frame time on record stay 'unknown'."""
    c = checks["fps"]
    if c["state"] == "fail":
        return
    worst = max((v for v in (max_ms, p99_ms) if v is not None), default=None)
    if max_ms is not None:
        m["maxFrameMs"] = max_ms
    if worst is not None and worst > SPIKE_MAX_MS:
        src = f"worst frame {max_ms:g} ms" if max_ms is not None and max_ms >= (p99_ms or 0) else f"99th percentile {p99_ms:g} ms"
        checks["fps"] = chk("fail", f"{c['why']}; frame spike over {SPIKE_MAX_MS:g} ms ({src}) outside loading menus")
    elif c["state"] == "pass":
        if max_ms is None:
            checks["fps"] = chk("unknown", c["why"] + f"; worst frame time not published, needs no spike over {SPIKE_MAX_MS:g} ms outside loading menus")
        else:
            checks["fps"] = chk("pass", c["why"] + f", worst frame {max_ms:g} ms")


def bw_frametime(p):
    """BuildWatch's own measured frame-time percentiles (benchmark.frameTime), kept as data."""
    b = p.get("benchmark") or {}
    ft = b.get("frameTime") or {}
    out = {k: ft.get(k) for k in ("totalFrames", "medianMs", "p95Ms", "p99Ms", "maxMs") if ft.get(k) is not None}
    rt = (b.get("specs") or {}).get("rayTracing")
    return {"frameTime": out, "specRayTracing": rt} if out else {}


def fetch_buildwatch():
    """builds.js is a JS file holding one object literal. It is parsed as JSON, never run."""
    raw = curl(BUILDWATCH_URL, ["-A", "Mozilla/5.0 (compatible; gta6-pc-realistic tracker)"])
    text = raw.decode("utf-8")
    start = text.index("{", text.index("BUILDWATCH_DATA"))
    data, _ = json.JSONDecoder().raw_decode(text[start:])
    keep = ("name", "url", "updated", "verified", "vendor", "desc", "details", "metrics", "pros", "cons")
    return {"updated": data.get("updated"),
            "projects": [dict({k: p.get(k) for k in keep}, **bw_frametime(p)) for p in data.get("projects") or []]}


def fetch_portwatch_site():
    """Fetch PortWatch data. Some DNS resolvers block the domain, so fall back to
    resolving it through Cloudflare DNS-over-HTTPS and pinning the address."""
    try:
        return json.loads(curl(PORTWATCH_URL)), "direct"
    except Exception as first:
        ans = json.loads(curl(f"https://cloudflare-dns.com/dns-query?name={PORTWATCH_HOST}&type=A",
                              ["-H", "accept: application/dns-json"]))
        ips = [a["data"] for a in ans.get("Answer", []) if a.get("type") == 1]
        if not ips:
            raise RuntimeError(f"PortWatch unreachable ({first}); DoH gave no address")
        for ip in ips:
            try:
                return json.loads(curl(PORTWATCH_URL, ["--resolve", f"{PORTWATCH_HOST}:443:{ip}"])), f"doh:{ip}"
            except Exception:
                continue
        raise RuntimeError(f"PortWatch unreachable on {ips}")


PORTWATCH_STATS_URL = "https://portwatch-vi.xyz/api/lab/stats/"
STATS_MIN_RATINGS = 5             # an RT-on feature share from the stats endpoint needs at least this many ratings


def fetch_portwatch_rt_stats(pw, errors):
    """RT-on feature ratings for builds whose published PortWatch result is their RT-off mode.

    community.json carries feature ratings (lighting, ray tracing, textures...) only for the mode PortWatch publishes
    for a build, which is RT off for most of them; its per-mode summaries drop them. PortWatch's public stats endpoint
    (/api/lab/stats/<build>, what its RT on/off toggle reads) gives each mode's ratings as counts of Yes / Partly / No
    over the last 30 days. Cached in data/sources/portwatch-rt-stats.json; a build that cannot be fetched keeps its
    last good copy."""
    path = os.path.join(DATA, "sources", "portwatch-rt-stats.json")
    cache = load(path, {"builds": {}})
    # Every build with enough RT-on reports to rate a feature, also those published with RT on: the RT rule uses the
    # share of "Yes" answers that PortWatch's stats view shows (site owner, 14 Dec 2026), which community.json lacks.
    want = [bid for bid, b in ((pw or {}).get("builds") or {}).items()
            if (((b.get("modes") or {}).get("on") or {}).get("reports") or 0) >= STATS_MIN_RATINGS]
    if not want:
        return cache["builds"]
    pin, failed = [], []
    for bid in want:
        url = PORTWATCH_STATS_URL + urllib.parse.quote(bid, safe="")
        try:
            d = json.loads(curl(url, pin))
        except Exception:
            d = None
        if d is None and not pin:
            try:   # same DNS-over-HTTPS fallback as community.json
                ans = json.loads(curl(f"https://cloudflare-dns.com/dns-query?name={PORTWATCH_HOST}&type=A",
                                      ["-H", "accept: application/dns-json"]))
                ip = next(a["data"] for a in ans.get("Answer", []) if a.get("type") == 1)
                pin = ["--resolve", f"{PORTWATCH_HOST}:443:{ip}"]
                d = json.loads(curl(url, pin))
            except Exception:
                d = None
        on = ((d or {}).get("modes") or {}).get("on")
        if not on or not isinstance(on.get("features"), dict):
            failed.append(bid)
            continue
        cache["builds"][bid] = {"fetched": now_iso(), "at": d.get("at"), "reports": on.get("reports"),
                                "features": on["features"], "picture": on.get("picture"),
                                "fps": {k: (on.get("fps") or {}).get(k) for k in ("median", "n")}}
    if failed:
        errors.append(f"PortWatch stats: RT-on ratings not fetched for {len(failed)} builds "
                      f"({', '.join(failed[:5])}); their last good copy is used")
    save(path, cache)
    return cache["builds"]


def stats_feature_shares(st):
    """Yes / Partly / No counts -> share on PortWatch's 0-1 scale (Yes 1, Partly 0.5, No 0), unweighted."""
    out = {}
    for k, c in ((st or {}).get("features") or {}).items():
        if isinstance(c, list) and len(c) == 3 and all(isinstance(x, (int, float)) for x in c):
            n = sum(c)
            if n >= STATS_MIN_RATINGS:
                out[k] = round((c[0] + 0.5 * c[1]) / n, 2)
    return out


def stats_yes_share(st, key):
    """The share of ratings answering Yes, as PortWatch's stats view shows it (a whole percent, half rounded up)."""
    c = ((st or {}).get("features") or {}).get(key)
    if isinstance(c, list) and len(c) == 3 and all(isinstance(x, (int, float)) for x in c) and sum(c) >= STATS_MIN_RATINGS:
        return int(c[0] * 100 / sum(c) + 0.5) / 100
    return None


def num(x):
    try:
        return None if x is None else float(x)
    except (TypeError, ValueError):
        return None


def chk(state, why):
    return {"state": state, "why": why}


# ---- Graders: each returns {metrics, checks{key:{state,why}}} -------------
def grade_portwatch(b, p99_ms=None, rt_stats=None, max_ms=None, cph_prev=None):
    on = (b.get("modes") or {}).get("on")
    # Feature ratings must come from RT-on runs. community.json has them only for the build's published mode:
    # when that is RT on, use them (PortWatch's weighted figures); when it is RT off, use the RT-on counts from
    # PortWatch's stats endpoint (unweighted); with neither, there are no RT-on feature ratings.
    if b.get("rt") == "on":
        feats, feat_src = b.get("features") or {}, "published"
    elif rt_stats:
        feats, feat_src = stats_feature_shares(rt_stats), "stats"
    else:
        feats, feat_src = {}, None
    feats = {k: v for k, v in feats.items() if isinstance(v, (int, float))}
    if not feats:
        feat_src = None
    m = {"route": "Community reports (PortWatch Lab)"}
    checks = {}
    n_on = (on or {}).get("reports") or 0
    m.update(reportsTotal=b.get("reports"), reportsRtOn=n_on, withEvidence=b.get("withEvidence"))
    off = (b.get("modes") or {}).get("off") or {}
    m["fpsRtOff"] = num(off.get("fps"))

    if not on or not n_on:
        checks["rt"] = chk("fail", "No community runs with ray tracing on")
        for k in ("fps", "image", "vram", "ram", "stability"):
            checks[k] = chk("unknown", "Graded only on RT-on runs, and there are none")
        return m, checks

    g = on.get("gta") or {}
    # Since 29 Dec 2026 PortWatch's "fps" is the raw median (testers' own PCs, never graded: see raw_fps) and the one
    # adjusted to its reference PC is "refFps". Copies from before that have no "fpsMedian", and "fps" is the adjusted one.
    med = num(on.get("refFps") if "fpsMedian" in on else on.get("fps"))
    vram, ram = num(g.get("vramGb")), num(g.get("ramGb"))
    cph, render = num(on.get("crashesPerHour")), num(on.get("render"))
    m.update(medianFps=med, fpsRt="on" if med is not None else None, low1=None, fpsRange=on.get("refFpsRange") or on.get("fpsRange"), vram=vram, ram=ram,
             crashesPerHour=cph, render=render,
             rtRating=stats_yes_share(rt_stats, "raytracing"), lightingRating=num(feats.get("lighting")))
    if med is None and (rt_stats or {}).get("fps"):
        m["rawFps"] = rt_stats["fps"]   # kept apart from medianFps: see raw_fps
    # Below WATCH_MIN the evaluation is never shown as primary; To Watch (15-24) shows its real pass/fail.
    thin = n_on < WATCH_MIN
    thin_note = f" (only {n_on} RT-on reports)" if thin else ""

    def gate(state, why):
        # Not enough reports: a pass is not trusted, a clear fail still stands for speed.
        if thin and state == "pass":
            return chk("unknown", why + thin_note)
        return chk(state, why)

    if med is None:
        checks["fps"] = chk("unknown", "No frame rate reported with RT on")
    elif med < MEDIAN_MIN:
        checks["fps"] = chk("fail", f"Median {med:g} fps with RT on, needs {MEDIAN_MIN:g}")
    elif p99_ms is None:
        checks["fps"] = chk("unknown", f"Median {med:g} fps passes; 1% lows not measured yet (BuildWatch, which gave them, has shut down)")
    else:
        low = 1000.0 / p99_ms
        m["low1"], m["low1Source"] = round(low, 1), f"BuildWatch 99th percentile: {p99_ms:g} ms per frame"
        if low < LOW_MIN:
            checks["fps"] = chk("fail", f"Median {med:g} fps, but 1% lows {low:.1f} fps (BuildWatch 99th percentile {p99_ms:g} ms); needs {LOW_MIN:g}")
        else:
            checks["fps"] = gate("pass", f"Median {med:g} fps, 1% lows {low:.1f} fps (BuildWatch 99th percentile {p99_ms:g} ms)")
    apply_spike(checks, m, max_ms, p99_ms)

    rt, li = m["rtRating"], m["lightingRating"]
    m["featureSource"] = feat_src
    src_note = " (from RT-on reports on PortWatch's stats, unweighted)" if feat_src == "stats" else ""
    if feat_src is None:
        checks["rt"] = chk("unknown", f"{n_on} runs with RT on, but PortWatch's feature ratings for them could not be read"
                           if b.get("rt") != "on" else "Runs with RT on exist, but RT quality is not rated")
    elif rt is None or li is None:
        checks["rt"] = chk("unknown", "Runs with RT on exist, but RT quality is not rated" + src_note)
    elif rt >= RT_YES_MIN and li >= RT_FEATURE_MIN:
        checks["rt"] = gate("pass", f"{rt:.0%} of RT-on testers say the ray tracing works (PortWatch), lighting rated {li:.2f}" + src_note)
    else:
        checks["rt"] = chk("fail", f"{rt:.0%} of RT-on testers say the ray tracing works (PortWatch; needs {RT_YES_MIN:.0%}), "
                                   f"lighting rated {li:.2f} (needs {RT_FEATURE_MIN})" + src_note)

    low_feats = sorted((k, v) for k, v in feats.items() if v < FEATURE_FLOOR)
    if render is None:
        checks["image"] = chk("unknown", "Picture quality not rated")
    elif render >= RENDER_MIN and not low_feats:
        if feat_src is None:
            checks["image"] = chk("unknown", f"Picture rated {render:.2f}, but no RT-on feature ratings to check for weak spots")
        else:
            checks["image"] = gate("pass", f"Picture rated {render:.2f}" + src_note)
    else:
        bad = ", ".join(f"{k} {v:.2f}" for k, v in low_feats[:4])
        checks["image"] = chk("fail", f"Picture rated {render:.2f}" + (f"; weak: {bad}" if bad else "")
                              + (src_note if bad else ""))

    for key, val, lim, label in (("vram", vram, VRAM_MAX, "VRAM"), ("ram", ram, RAM_MAX, "RAM")):
        if val is None:
            checks[key] = chk("unknown", f"{label} not reported")
        elif val <= lim:
            checks[key] = gate("pass", f"{val:g} GB {label}")
        else:
            checks[key] = chk("fail", f"{val:g} GB {label}, limit {lim:g}")

    if cph is None:
        checks["stability"] = chk("unknown", "Crash rate not reported")
    else:
        # Average the crash rate over this run and the previous ones (up to STABILITY_RUNS), so one run's swing
        # does not flip the rule back and forth.
        # Testers come and go, so PortWatch's rate swings: wait for 3 runs of this site's check (about 9 hours)
        # and judge their average.
        runs = [v for v in (cph_prev or [])][-(STABILITY_RUNS - 1):] + [cph]
        avg = round(sum(runs) / len(runs), 3)
        m["crashesPerHourAvg"], m["crashRuns"] = avg, len(runs)
        how = f"{avg:g} crashes per hour on average over the last {len(runs)} checks, about {len(runs) * RUN_SLOT_HOURS} hours (latest {cph:g})"
        if len(runs) < STABILITY_RUNS:
            checks["stability"] = chk("unknown", f"{how}; waiting for {STABILITY_RUNS} checks before judging, limit {CRASH_MAX_PER_HOUR:g}")
        elif avg <= CRASH_MAX_PER_HOUR:
            checks["stability"] = gate("pass", how)
        else:
            checks["stability"] = chk("fail", f"{how}, limit {CRASH_MAX_PER_HOUR:g}")
    return m, checks


def grade_vuyp(p):
    lanes = p.get("lanes") or {}
    sp, pic, st = lanes.get("speed") or {}, lanes.get("picture") or {}, lanes.get("stability") or {}
    hi = num(sp.get("high"))
    m = {"route": "vuyp tracker (frozen 28 Nov)", "fpsRt": None, "fpsRange": [num(sp.get("low")), hi] if hi is not None else None,
         "medianFps": hi, "picture": pic.get("text"), "speedNote": sp.get("text"), "stabilityNote": st.get("text"),
         "minutesTested": num(st.get("minutes")), "pictureStep": pic.get("step")}
    checks = {}
    if hi is None:
        checks["fps"] = chk("unknown", "No frame rate reported")
    elif hi < MEDIAN_MIN:
        checks["fps"] = chk("fail", f"Best reported {hi:g} fps, needs a {MEDIAN_MIN:g} fps median")
    else:
        checks["fps"] = chk("unknown", f"{hi:g} fps reported, 1% lows not reported")
    text = (pic.get("text") or "").lower()
    if "ray tracing off" in text or "rt off" in text:
        checks["rt"] = chk("fail", "Reported with ray tracing off")
    else:
        checks["rt"] = chk("unknown", "Ray-tracing state not measured")
    step = pic.get("step")
    if step is None:
        checks["image"] = chk("unknown", "Picture not rated")
    elif step >= 5:
        checks["image"] = chk("pass", "Picture rated 5 of 5 by vuyp")
    else:
        checks["image"] = chk("fail", f"Picture {step} of 5 by vuyp: {pic.get('text') or 'known artefacts'}")
    checks["vram"] = chk("unknown", "VRAM not reported")
    checks["ram"] = chk("unknown", "RAM not reported")
    mins = num(st.get("minutes"))
    if mins is None:
        checks["stability"] = chk("unknown", "No stability run reported")
    elif mins >= 240:
        checks["stability"] = chk("pass", f"{mins:g} minutes without a crash")
    else:
        checks["stability"] = chk("unknown", f"Only {mins:g} minutes tested; 4 hours needed to show crashes are rare")
    return m, checks


def grade_manual(e, bw=False):
    """Hand-checked entry written by the scheduled Claude check from a project's own README or a report,
    or (bw=True) from BuildWatch's test cross-checked with PortWatch and the repo."""
    med, low, vram, ram = (num(e.get(k)) for k in ("medianFps", "low1", "vram", "ram"))
    p99 = num(e.get("p99Ms"))   # BuildWatch's 99th-percentile frame time in ms: 1% lows = 1000 / p99
    dropped = e.get("fpsDropped")   # site owner set this measurement aside (e.g. measured only on one easy stretch)
    if dropped:
        med = low = p99 = None
    if p99:
        derived = round(1000.0 / p99, 1)
        low = derived if low is None else min(low, derived)   # worst figure wins
    route = "BuildWatch test, cross-checked" if bw else (e.get("route") or "Project's own README (self-reported, unverified)")
    m = {"route": route, "selfReported": not bw, "fpsRt": e.get("fpsRt"),
         "skeptic": e.get("skeptic"), "medianFps": med, "low1": low, "vram": vram, "ram": ram,
         "note": e.get("note"), "crossCheck": e.get("crossCheck"),
         "sourceUrl": e.get("sourceUrl") or ("https://buildwatch.online/" if bw else None)}
    checks = {}
    rt_tag = {"on": " with RT on", "off": " with RT off"}.get(e.get("fpsRt"), ", RT state not stated")
    if med is None:
        checks["fps"] = chk("unknown", f"Frame rate set aside: {dropped}" if dropped else "No frame rate reported")
    elif med < MEDIAN_MIN or (low is not None and low < LOW_MIN):
        checks["fps"] = chk("fail", f"Median {med:g} fps{rt_tag}" + (f", 1% lows {low:g}" if low is not None else "") + f"; needs {MEDIAN_MIN:g}/{LOW_MIN:g} with RT on")
    elif low is None:
        checks["fps"] = chk("unknown", f"Median {med:g} fps passes; 1% lows not measured yet (BuildWatch, which gave them, has shut down)")
    else:
        checks["fps"] = chk("pass", f"Median {med:g} fps, 1% lows {low:g}")
    apply_spike(checks, m, num(e.get("maxFrameMs")), p99)
    rt = e.get("rt")
    rn = e.get("rtNote")
    checks["rt"] = {"full": chk("pass", rn or "Full RT lighting"), "partial": chk("fail", rn or "Reduced or partial RT"),
                    "off": chk("fail", rn or "RT off")}.get(rt, chk("unknown", rn or "RT state not reported"))
    art = e.get("artefacts")
    checks["image"] = {"none": chk("pass", "No artefacts reported"), "minor": chk("pass", "Minor artefacts only"),
                       "breaking": chk("fail", e.get("artefactNote") or "Immersion-breaking artefacts")}.get(art, chk("unknown", "Picture not described"))
    for key, val, lim, label in (("vram", vram, VRAM_MAX, "VRAM"), ("ram", ram, RAM_MAX, "RAM")):
        checks[key] = chk("unknown", f"{label} not reported") if val is None else (
            chk("pass", f"{val:g} GB {label}") if val <= lim else chk("fail", f"{val:g} GB {label}, limit {lim:g}"))
    stab = e.get("stability")
    checks["stability"] = {"none": chk("pass", "No crashes reported"), "rare": chk("pass", "Very rare crashes"),
                           "occasional": chk("fail", "Crashes about once every 1 to 4 hours"),
                           "frequent": chk("fail", "Crashes more than once an hour")}.get(stab, chk("unknown", e.get("stabilityNote") or "Stability not reported"))
    if e.get("stabilityNote") and stab in ("occasional", "frequent"):
        checks["stability"]["why"] += ": " + e["stabilityNote"]
    if bw and checks["fps"]["state"] == "pass" and checks["rt"]["state"] != "pass":
        # BuildWatch tests mostly run with RT off: such a frame rate can fail the rule, never pass it.
        checks["fps"] = chk("unknown", checks["fps"]["why"] + ", but not measured with console-quality RT on")
    if bw and stab in ("none", "rare"):
        # One BuildWatch session cannot show at most one crash per 5 hours.
        checks["stability"] = chk("unknown", (e.get("stabilityNote") or "No crashes in BuildWatch's test") +
                                  "; one session cannot show at most one crash per 4 hours")
    return m, checks


def grade_activity(a):
    """actiVIty's fair test (site owner, 11 Dec): fidelity for the picture rule, frame pacing and the longest frame
    for the frame-spike rule. Its frame rates are from single cards (its own RTX 5050 Laptop and testers' PCs), so
    they are shown, never graded."""
    runs = a.get("runs") or []
    ours = [r for r in runs if r["ours"]]
    m = {"route": "actiVIty fair test (Series S settings, ray tracing at its lowest)", "fpsRt": "on",
         "fidelity": a.get("fidelity"), "shortcuts": a.get("shortcuts") or [], "runs": runs,
         "improbable": a.get("improbable") or [], "verified": a.get("verified"),
         "sourceUrl": activity.SITE + "builds/" + a["id"]}
    checks = {}
    spikes = [r for r in runs if r.get("longestMs") is not None]
    worst = max(spikes, key=lambda r: r["longestMs"]) if spikes else None
    fps_txt = "; ".join(f"{r['medianFps']:g} fps median on {r['gpu']}" + (" (actiVIty's)" if r["ours"] else " (a tester's)")
                        for r in runs if r.get("medianFps") is not None)
    if worst and worst["longestMs"] > SPIKE_MAX_MS:
        m["maxFrameMs"] = worst["longestMs"]
        checks["fps"] = chk("fail", f"Frame spike of {worst['longestMs']:g} ms in a fair-test run on {worst['gpu']} "
                                    f"(every frame logged, open world), over {SPIKE_MAX_MS:g} ms")
    elif runs:
        checks["fps"] = chk("unknown", "Not graded from actiVIty (single cards): " + fps_txt)
    else:
        checks["fps"] = chk("unknown", "No fair-test run yet")
    checks["rt"] = chk("unknown", "Ray tracing on at its lowest in the Series S profile; its quality is not rated")
    fid = a.get("fidelity")
    if fid is None:
        checks["image"] = chk("unknown", "No fidelity rating (actiVIty has not run the fair test itself)")
    else:
        checks["image"] = chk("pass" if fid / 100 >= RENDER_MIN else "fail",
                              f"Fidelity {fid:g} of 100" + (f"; needs {RENDER_MIN * 100:g}" if fid / 100 < RENDER_MIN else ""))
    vr = [r["peakVramGb"] for r in ours if r.get("peakVramGb") is not None]
    ra = [r["peakRamGb"] for r in ours if r.get("peakRamGb") is not None]
    for key, vals, lim, label in (("vram", vr, VRAM_MAX, "VRAM"), ("ram", ra, RAM_MAX, "RAM")):
        if not vals:
            checks[key] = chk("unknown", f"{label} not measured")
        else:
            v = max(vals)
            checks[key] = chk("pass", f"{v:g} GB {label} at peak in the fair test") if v <= lim else \
                chk("fail", f"{v:g} GB {label} at peak in the fair test, limit {lim:g}")
    checks["stability"] = chk("unknown", "actiVIty rates stability; it does not count crashes per hour")
    return m, checks


ACT_LOW_RUNS = 3   # site owner (20 Dec 2026): actiVIty's 1% lows count from the median of at least 3 fair-test runs


def frame_rule_rest(best, evals, verdict):
    """Site owner (20 Dec 2026): since BuildWatch shut down, the 1% lows of a PortWatch-graded build whose median passes
    come from actiVIty's fair-test runs (median of the runs' 1% lows, at least ACT_LOW_RUNS runs; improbable and old-test
    runs are already left out), and its worst frame from actiVIty's per-frame logs or a hand-checked entry's stated
    worst frame (the worst wins). Where these give nothing, the site owner's own verdict decides: manual.json ->
    projectInfo[<repo>].fpsVerdict = {"met": true|false, "since", "text"}, on the 1% lows and frame spike parts."""
    c, m = best["checks"]["fps"], best["metrics"]
    med = m.get("medianFps")
    if c["state"] != "unknown" or med is None or med < MEDIAN_MIN or m.get("low1") is not None:
        return
    runs = [r for ev in evals if ev["source"] == "activity" for r in ev["metrics"].get("runs") or []]
    lows = [r["low1Fps"] for r in runs if r.get("low1Fps") is not None]
    spikes = [(r["longestMs"], "actiVIty's per-frame logs") for r in runs if r.get("longestMs") is not None]
    spikes += [(ev["metrics"]["maxFrameMs"], "a hand-checked report") for ev in evals
               if ev["source"] == "manual" and ev["metrics"].get("maxFrameMs") is not None]
    parts, missing = [f"Median {med:g} fps with RT on"], []
    low_state = spike_state = "unknown"
    if len(lows) >= ACT_LOW_RUNS:
        low = round(statistics.median(lows), 1)
        m["low1"], m["low1Source"] = low, f"actiVIty: median of {len(lows)} fair-test runs"
        low_state = "pass" if low >= LOW_MIN else "fail"
        parts.append(f"1% lows {low:g} fps (median of {len(lows)} actiVIty fair-test runs)" + ("" if low_state == "pass" else f", needs {LOW_MIN:g}"))
    if spikes:
        worst, src = max(spikes)
        m["maxFrameMs"] = worst
        spike_state = "pass" if worst <= SPIKE_MAX_MS else "fail"
        parts.append(f"worst frame {worst:g} ms ({src})" + ("" if spike_state == "pass" else f", over {SPIKE_MAX_MS:g} ms outside loading menus"))
    owner = verdict if verdict and isinstance(verdict.get("met"), bool) else None
    if owner and "unknown" in (low_state, spike_state):
        st = "pass" if owner["met"] else "fail"
        what = " and ".join(w for w, s in (("1% lows", low_state), ("frame spikes", spike_state)) if s == "unknown")
        parts.append(f"{what}: site owner's verdict, {'met' if owner['met'] else 'not met'}"
                     + (f" ({owner['since']})" if owner.get("since") else "") + (f": {owner['text']}" if owner.get("text") else ""))
        low_state = st if low_state == "unknown" else low_state
        spike_state = st if spike_state == "unknown" else spike_state
    if low_state == "unknown":
        missing.append(f"1% lows not measured (needs {LOW_MIN:g} fps; actiVIty has fewer than {ACT_LOW_RUNS} fair-test runs)")
    if spike_state == "unknown":
        missing.append(f"worst frame time not known (needs no spike over {SPIKE_MAX_MS:g} ms outside loading menus)")
    why = "; ".join(parts + missing)
    if "fail" in (low_state, spike_state):
        best["checks"]["fps"] = chk("fail", why)
    elif low_state == spike_state == "pass" and (m.get("reportsRtOn") or 0) >= WATCH_MIN:
        best["checks"]["fps"] = chk("pass", why)
    else:
        best["checks"]["fps"] = chk("unknown", why)


def picture_blend(p, bw_graphics):
    """Site owner (11 Dec, reweighted 18 Dec): picture = weighted average of PortWatch's RT-on picture rating (2/3, from
    15+ RT-on reports) and actiVIty's fidelity (1/3), over the sources that have one (BuildWatch's rating dropped).
    PortWatch's weak-feature floor still applies. Returns (value, parts, weak) or None when only PortWatch rates it."""
    parts = {}
    weak = []
    for ev in p["evaluations"]:
        m = ev["metrics"]
        if ev["source"] == "portwatch" and m.get("render") is not None and (m.get("reportsRtOn") or 0) >= WATCH_MIN:
            parts.setdefault("portwatch", m["render"])
            weak = [c["why"] for c in [ev["checks"]["image"]] if c["state"] == "fail" and "weak:" in c["why"]]
        if ev["source"] == "activity" and m.get("fidelity") is not None:
            parts.setdefault("activity", m["fidelity"] / 100)
    if bw_graphics is not None:
        parts["buildwatch"] = bw_graphics
    if set(parts) <= {"portwatch"}:
        return None
    w = sum(PICTURE_WEIGHTS[k] for k in parts)
    return round(sum(PICTURE_WEIGHTS[k] * v for k, v in parts.items()) / w, 3), parts, weak


def summarise(checks, source=None):
    passed = sum(1 for c in checks.values() if c["state"] == "pass")
    failed = sum(1 for c in checks.values() if c["state"] == "fail")
    if passed == len(RULES):
        # A project's own README is read with skepticism: it can claim the bar, never prove it.
        # A BuildWatch test is one tester, so it can only claim the bar too, until 25 community reports confirm it.
        status = "claimed" if source in ("manual", "buildwatch", "activity") else "playable"
    elif failed:
        status = "not-playable"
    else:
        status = "no-data" if passed == 0 else "unproven"
    return passed, failed, status


ALIASES = {}


def key_of(name, repo):
    k = (repo or name or "").strip().lower()
    return ALIASES.get(k, k)


def main():
    errors = []
    pw, pw_via = None, None
    try:
        pw, pw_via = fetch_portwatch()
    except Exception as e:
        errors.append(f"PortWatch: {e}")
        pw = load(os.path.join(DATA, "sources", "portwatch-last.json"), None)
        pw_via = "cached copy" if pw else None
    if pw and pw_via != "cached copy":
        save(os.path.join(DATA, "sources", "portwatch-last.json"), pw)

    bw_raw, bw_via = None, None
    if not BUILDWATCH_ACTIVE:
        bw_via = "shut down"
    else:
      try:
        bw_raw, bw_via = fetch_buildwatch(), "direct"
        save(os.path.join(DATA, "sources", "buildwatch-last.json"), bw_raw)
      except Exception as e:
        errors.append(f"BuildWatch: {str(e)[:200]}")
        bw_raw = load(os.path.join(DATA, "sources", "buildwatch-last.json"), None)
        bw_via = "cached copy" if bw_raw else None
    bwg = load(os.path.join(DATA, "buildwatch.json"), {"entries": []})
    # Its hand-graded tests stay on file for their links, aliases and git homes, but are never graded while it is down.
    bw_tests = bwg.get("entries", []) if BUILDWATCH_ACTIVE else []

    aw, aw_via = None, None
    try:
        aw, aw_via = activity.fetch(curl), "direct"
        aw["fetched"] = now_iso()
        save(os.path.join(DATA, "sources", "activity-last.json"), aw)
    except Exception as e:
        errors.append(f"actiVIty: {str(e)[:200]}")
        aw = load(os.path.join(DATA, "sources", "activity-last.json"), None)
        aw_via = "cached copy" if aw else None

    vuyp = load(os.path.join(DATA, "sources", "vuyp-final.json"), {"projects": [], "watching": []})
    manual = load(os.path.join(DATA, "manual.json"), {"entries": [], "watchlist": []})
    for e in manual.get("entries", []) + bwg.get("entries", []):
        for a in e.get("aliases") or []:
            ALIASES[a.strip().lower()] = key_of(e["name"], e.get("repo"))

    bw_p99 = {(bp.get("name") or "").lower(): num((bp.get("frameTime") or {}).get("p99Ms")) for bp in (bw_raw or {}).get("projects", [])}
    for e in bwg.get("entries", []):
        if num(e.get("p99Ms")) is None and not e.get("fpsDropped"):
            e["p99Ms"] = bw_p99.get((e.get("bwName") or e.get("name") or "").lower())

    projects = {}

    def add(name, repo, source, metrics, checks, extra=None, platforms=None):
        k = key_of(name, repo)
        passed, failed, status = summarise(checks, source)
        ev = {"source": source, "metrics": metrics, "checks": checks, "passed": passed, "failed": failed, "status": status,
              "lanes": timeline.lanes_for(metrics) if source == "portwatch" else None}
        if extra:
            ev.update(extra)
        p = projects.setdefault(k, {"id": k, "name": name, "repo": repo, "evaluations": [], "platforms": {"os": [], "gpu": []}})
        if source == "manual":
            p["name"], p["repo"] = name, repo or p.get("repo")   # hand-checked entry holds the current name
        for kind in ("os", "gpu"):
            for v in (platforms or {}).get(kind) or []:
                if v and v not in p["platforms"][kind]:
                    p["platforms"][kind].append(v)
        if repo and not p.get("repo"):
            p["repo"] = repo
        p["evaluations"].append(ev)

    rt_stats = fetch_portwatch_rt_stats(pw, errors) if pw else {}
    stab_path = os.path.join(DATA, "sources", "stability-runs.json")
    stab = load(stab_path, {"builds": {}})
    stab["about"] = ("PortWatch RT-on crash rate per build, one value per 3-hour run of this site's check (t = slot start), "
                     "newest last. The crash rule averages the last 3, about 9 hours (site owner, 12 Dec 2026).")
    _now = datetime.datetime.now(datetime.timezone.utc)
    slot = _now.replace(hour=_now.hour - _now.hour % RUN_SLOT_HOURS, minute=0, second=0, microsecond=0).isoformat().replace("+00:00", "Z")
    if pw:
        for bid, b in (pw.get("builds") or {}).items():
            hist_runs = [r for r in stab["builds"].get(bid, []) if r.get("t") != slot]
            _bw = next((x for x in bw_tests if (x.get("repo") or "").lower() == (b.get("repo") or "").lower() and b.get("repo")), None)
            m, c = grade_portwatch(b, None if (_bw or {}).get("fpsDropped") else num((_bw or {}).get("p99Ms")), rt_stats.get(bid), num((_bw or {}).get("maxFrameMs")),
                                   [r["cph"] for r in hist_runs])
            if m.get("crashesPerHour") is not None:
                stab["builds"][bid] = (hist_runs + [{"t": slot, "cph": m["crashesPerHour"]}])[-STABILITY_RUNS:]
            vend = [v for v, x in (b.get("byVendor") or {}).items() if (x or {}).get("reports", 0) >= 1]
            add(b.get("name") or bid, b.get("repo"), "portwatch", m, c, {"asOf": pw.get("updated")},
                {"gpu": vend})
    for p in vuyp.get("projects", []):
        m, c = grade_vuyp(p)
        stage = p.get("stage")
        stages = vuyp.get("stages") or []
        add(p["name"], p.get("repo"), "vuyp", m, c,
            {"asOf": p.get("changed") or vuyp.get("ended"),
             "stage": stages[stage] if isinstance(stage, int) and stage < len(stages) else None},
            p.get("tested"))
    for e in manual.get("entries", []):
        m, c = grade_manual(e)
        add(e["name"], e.get("repo"), "manual", m, c, {"asOf": e.get("checkedAt"), "stage": e.get("stage")},
            e.get("platforms"))
    for e in bw_tests:
        m, c = grade_manual(e, bw=True)
        add(e["name"], e.get("repo"), "buildwatch", m, c, {"asOf": e.get("bwUpdated"), "checkedAt": e.get("checkedAt")},
            e.get("platforms"))

    # Site owner's corrections of the repo link actiVIty gives a build, by actiVIty build id (14 Dec: GIMZZY's was a
    # file-host download link, replaced by its GTA HUB repo). The raw copy in activity-last.json is left as fetched.
    repo_fixes = manual.get("activityRepos") or {}
    for a in (aw or {}).get("builds") or []:
        fix = repo_fixes.get(a.get("id"))
        if fix:
            a["repoUrl"], a["repoKey"] = fix["url"], activity._repo_key(fix["url"])
    # actiVIty: match its builds to ours by repo (also a hand-checked entry's git homes), else they enter by their own.
    git_home = {}
    for e in manual.get("entries", []) + bwg.get("entries", []):
        for u in e.get("gitUrls") or []:
            git_home[activity._repo_key(u)] = key_of(e["name"], e.get("repo"))
    for a in (aw or {}).get("builds") or []:
        if not a.get("runs") and a.get("fidelity") is None:
            continue
        rk = a.get("repoKey")
        k = git_home.get(rk) or key_of(a["name"], rk)
        if k not in projects and key_of(a["name"], None) in projects:
            k = key_of(a["name"], None)
        m, c = grade_activity(a)
        dates = [r["date"] for r in a.get("runs") or [] if r.get("date")]
        disp = re.sub(r"^https?://(github\.com/)?", "", (a.get("repoUrl") or "").rstrip("/")) or None
        name, repo = (projects[k]["name"], projects[k].get("repo")) if k in projects else (a["name"], disp)
        add(name, repo, "activity", m, c, {"asOf": (aw or {}).get("fetched"), "runDates": [min(dates), max(dates)] if dates else None},
            {"gpu": [{"nvidia": "NVIDIA", "amd": "AMD"}.get(v, v) for v in a.get("vendors") or []]})
        p = projects[key_of(name, repo)]
        if rk and rk.count("/") == 2 and not p.get("gitUrls"):
            p["gitUrls"] = [a["repoUrl"].rstrip("/")]   # hosted outside GitHub (e.g. OceanDrive): read activity there
        fix = repo_fixes.get(a.get("id"))
        if fix and not p.get("links"):
            p["links"] = [{"label": fix.get("label") or "Repo", "url": fix["url"]}]

    # BuildWatch tests that are new or changed since they were last hand-graded: the scheduled check grades these.
    graded = {(e.get("repo") or "").lower(): e.get("bwUpdated") or "" for e in bw_tests}
    skipped = {x.get("bwName") for x in bwg.get("skipped", [])}
    bw_pending = []
    for bp in (bw_raw or {}).get("projects", []):
        r = re.sub(r"^https://github\.com/", "", bp.get("url") or "").strip("/").lower()
        if bp.get("name") in skipped and r not in graded:
            continue
        if r not in graded or (bp.get("updated") or "") > graded[r]:
            bw_pending.append({"name": bp.get("name"), "repo": r or None, "updated": bp.get("updated")})

    # BuildWatch's graphics rating per project (for the picture average), matched like its hand-graded entries.
    bw_graphics = {}
    bw_by_name = {(bp.get("name") or "").lower(): bp for bp in (bw_raw or {}).get("projects", [])}
    for e in bw_tests:
        bp = bw_by_name.get((e.get("bwName") or e.get("name") or "").lower())
        g = str(((bp or {}).get("metrics") or {}).get("graphics") or "").rstrip("%")
        try:
            bw_graphics[key_of(e["name"], e.get("repo"))] = float(g) / 100
        except ValueError:
            pass
    order = {"portwatch": 0, "buildwatch": 1, "activity": 1.5, "manual": 3, "vuyp": 4}

    def n_on(ev):
        return (ev["metrics"].get("reportsRtOn") or 0) if ev["source"] == "portwatch" else None

    def rank(ev):
        # PortWatch with 25+ RT-on reports first; then BuildWatch's cross-checked test (site owner, 1 Dec);
        # then PortWatch with 15-24 (To watch); then the README, vuyp; PortWatch under 15 is not relied on.
        if ev["source"] == "portwatch":
            n = n_on(ev)
            return 0 if n >= MIN_REPORTS else 2 if n >= WATCH_MIN else 9
        return order[ev["source"]]

    def cross_check(p, best):
        # Worst figure wins: a fail in PortWatch's few RT-on reports or in the README entry stands over BuildWatch.
        for ev in p["evaluations"][1:]:
            if ev["source"] == "portwatch" and not n_on(ev):
                continue
            if ev["source"] not in ("portwatch", "manual"):
                continue
            label = (f"PortWatch's {n_on(ev)} RT-on reports" if ev["source"] == "portwatch" else "The project's README")
            for k, c in ev["checks"].items():
                if c["state"] == "fail" and best["checks"][k]["state"] != "fail":
                    best["checks"][k] = chk("fail", f"{label}: {c['why']}")
        best["passed"], best["failed"], best["status"] = summarise(best["checks"], "buildwatch")

    out, to_watch, too_few, inactive, too_slow, rt_off_only = [], [], [], [], [], []
    line_path = os.path.join(DATA, "sources", "fps-line.json")
    line = load(line_path, {"builds": {}})
    line.setdefault("raw", {})   # PortWatch's raw medians less RAW_FPS_PENALTY, kept apart from the published ones
    line["about"] = (f"Median fps with RT on per build and check (t = slot start), newest last, and whether it was on the "
                     f"standings side of the {SLOW_FPS} fps line (site owner, 23 Dec 2026). See fps_line in update.py.")
    # Site owner (4 Dec): read GitHub's DMCA archive for new Take-Two notices on every run.
    try:
        tracked_repos = {(p.get("repo") or "").lower(): p["name"] for p in projects.values() if p.get("repo")}
        td, td_new = dmca.update(os.path.join(DATA, "takedowns.json"), tracked_repos)
        if td_new > 0:
            print(f"DMCA: {td_new} new Take-Two notice(s), latest {td['latest']}; named: {', '.join(td['namedProjects'])}")
    except Exception as e:
        errors.append(f"DMCA archive: {str(e)[:200]}")
    td_data = load(os.path.join(DATA, "takedowns.json"), {})
    takedown_repos = {r.lower() for r in (td_data.get("repos") or [])}
    takedown_on = {}
    for f in td_data.get("files") or []:
        for r in f.get("repos") or []:
            takedown_on.setdefault(r.lower(), f.get("date"))
    # Extra links and non-GitHub git homes from hand-checked entries (site owner, 4 Dec: e.g. Darner on GTA HUB).
    for e in manual.get("entries", []) + bwg.get("entries", []):
        p = projects.get(key_of(e["name"], e.get("repo")))
        if p is not None:
            for k in ("links", "gitUrls"):
                for v in e.get(k) or []:
                    p.setdefault(k, [])
                    if v not in p[k]:
                        p[k].append(v)
    # Site owner's per-project facts (e.g. "Linux first"): badges shown next to the name, extra tested-on systems.
    owner_tests_other = []
    # Site owner's verdict on the 1% lows and frame spike parts of the frame rate rule where actiVIty has no figures (20 Dec).
    fps_verdicts = {ALIASES.get(k.lower(), k.lower()): info["fpsVerdict"]
                    for k, info in (manual.get("projectInfo") or {}).items() if info.get("fpsVerdict")}
    for k, info in (manual.get("projectInfo") or {}).items():
        p = projects.get(ALIASES.get(k.lower(), k.lower()))
        if p is None and info.get("ownerTests"):
            # Play tests of projects the tracker does not list: still shown in the play test section.
            owner_tests_other.append({"name": info.get("name") or k, "repo": k, "ownerTests": info["ownerTests"]})
        if p is not None:
            p["badges"] = info.get("badges") or []
            # Site owner's own play tests: shown on the row, never graded (one tester).
            if info.get("ownerTests"):
                p["ownerTests"] = info["ownerTests"]
            for v in info.get("os") or []:
                if v not in p["platforms"]["os"]:
                    p["platforms"]["os"].append(v)
    act = repo_activity([p["repo"] for p in projects.values() if p.get("repo") and "/" in p["repo"]], errors)
    for p in projects.values():
        reached = False
        for u in p.get("gitUrls") or []:
            try:
                iso, via = gitsrc.head_date(u)
            except Exception:
                iso, via = None, "error"
            reached = reached or via != "error"
            k = (p.get("repo") or u).lower()
            cur = act.get(k) or {}
            if iso and (not cur.get("found") or not cur.get("pushedAt") or iso > cur["pushedAt"] or cur.get("unverified")):
                act[k] = {"pushedAt": iso, "found": True, "via": u}
        if p.get("gitUrls") and not reached:
            # Its official home could not be reached from this machine (host down or blocked): never exclude on that.
            k = (p.get("repo") or p["gitUrls"][0]).lower()
            if not (act.get(k) or {}).get("found"):
                act[k] = dict(act.get(k) or {}, unverified=True)
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=ACTIVE_HOURS)
    for p in projects.values():
        # Primary evaluation: community testing first; a project's README only when there is none; vuyp last.
        p["evaluations"].sort(key=lambda ev: ev.get("asOf") or "", reverse=True)
        p["evaluations"].sort(key=rank)
        best = p["evaluations"][0]
        # Site owner (1 Dec): a project whose repo saw no update in 48 hours is excluded from everything.
        a = act.get((p.get("repo") or "").lower()) if p.get("repo") and "/" in p["repo"] else None
        why = None
        if a is not None and a.get("unverified"):
            pass   # GitHub could not be reached for this repo: never exclude on an old or missing date
        elif not p.get("repo") or "/" not in p["repo"]:
            # Site owner: keep a build with no repo as long as it is on PortWatch.
            if not any(ev["source"] == "portwatch" for ev in p["evaluations"]):
                why = "No public repo and not on PortWatch, so no update can be seen"
        elif a is None:
            why = "Last update not known yet"
        elif not a.get("found"):
            why = "Repo not found (deleted, renamed or private)"
        elif parse_t(a["pushedAt"]) < cutoff:
            why = "No update in 48 hours"
        # Site owner (1 Dec): builds taken down by DMCA notices stay listed, as they are expected back elsewhere.
        down = (p.get("repo") or "").lower() in takedown_repos
        if down:
            why = None
        if why:
            inactive.append({"name": p["name"], "repo": p.get("repo"), "pushedAt": (a or {}).get("pushedAt"),
                             "why": why, "passed": best["passed"]})
            continue
        p["pushedAt"] = (a or {}).get("pushedAt")
        if down:
            p["takenDown"] = True
            p["takenDownOn"] = takedown_on.get((p.get("repo") or "").lower())
            if p.get("gitUrls") and (a or {}).get("via") in (p.get("gitUrls") or []):
                p["movedTo"] = a["via"]  # taken down on GitHub, alive at its new home: keep that home's date
            else:
                p["pushedAt"] = None    # the last date before the takedown is not "updated"
        if best["source"] == "buildwatch":
            cross_check(p, best)
        # Frame-spike rule: a longest frame over the limit in actiVIty's per-frame logs fails the frame rate rule.
        for ev in p["evaluations"]:
            mx = ev["metrics"].get("maxFrameMs") if ev["source"] == "activity" else None
            if ev is not best and mx and mx > SPIKE_MAX_MS and best["checks"]["fps"]["state"] != "fail":
                best["checks"]["fps"] = chk("fail", best["checks"]["fps"]["why"] + "; actiVIty: " + ev["checks"]["fps"]["why"])
        # Site owner (20 Dec): 1% lows and worst frame of a PortWatch-graded build from actiVIty, else the owner's verdict.
        if best["source"] == "portwatch":
            frame_rule_rest(best, p["evaluations"], fps_verdicts.get(p["id"]))
        # Picture rule from the weighted average of PortWatch, BuildWatch and actiVIty (site owner, 11 Dec).
        blend = picture_blend(p, bw_graphics.get(key_of(p["name"], p.get("repo"))))
        if blend:
            val, parts, weak = blend
            names = {"portwatch": "PortWatch", "buildwatch": "BuildWatch", "activity": "actiVIty fidelity"}
            how = ", ".join(f"{names[k]} {v:.2f}" + (f" x{PICTURE_WEIGHTS[k]:.2f}" if len(parts) > 1 else "") for k, v in parts.items())
            best["metrics"]["picture"] = {"value": val, "parts": parts}
            if val >= RENDER_MIN and not weak:
                best["checks"]["image"] = chk("pass", f"Picture {val:.2f} ({how})")
            else:
                best["checks"]["image"] = chk("fail", f"Picture {val:.2f} ({how})" + (f"; needs {RENDER_MIN:g}" if val < RENDER_MIN else "")
                                              + ("; " + weak[0].split("; ", 1)[1] if weak and "; " in weak[0] else ""))
        best["passed"], best["failed"], best["status"] = summarise(best["checks"], best["source"])
        if best["source"] == "portwatch" and n_on(best) < WATCH_MIN:
            # Fewer than 15 RT-on reports and nothing else to go on: listed, not graded.
            too_few.append({"name": p["name"], "repo": p.get("repo"), "reportsRtOn": n_on(best),
                            "reportsTotal": best["metrics"].get("reportsTotal")})
            continue
        tier = "watch" if best["source"] == "portwatch" and n_on(best) < MIN_REPORTS else "standings"
        # Site owner (26 Dec): PortWatch's published median is blank, but its raw one is under the line: not in the standings.
        raw = raw_fps(p["evaluations"])
        if raw:
            inside, line["raw"][p["id"]] = fps_line(line["raw"].get(p["id"], []), slot, raw["counted"], (pw or {}).get("updated"))
            if tier == "standings" and not inside:
                too_slow.append({"name": p["name"], "repo": p.get("repo"), "medianFps": raw["median"], "fpsKind": "raw", "fpsCounted": raw["counted"],
                                 "fpsReports": raw["n"], "passed": best["passed"], "fpsSource": "portwatch",
                                 "waiting": raw["counted"] >= SLOW_FPS, "takenDown": bool(p.get("takenDown")),
                                 "pushedAt": p.get("pushedAt")})
                continue
        # Site owner (4 Dec): the frame rate that counts is with RT on. A project whose only frame rates are with RT off
        # (or with the RT state not stated) is excluded. PortWatch counts only with 15+ RT-on reports.
        rt_on = [ev for ev in p["evaluations"] if ev["metrics"].get("fpsRt") == "on" and ev["metrics"].get("medianFps") is not None
                 and (ev["source"] != "portwatch" or n_on(ev) >= WATCH_MIN)]
        any_fps = [ev for ev in p["evaluations"] if ev["metrics"].get("medianFps") is not None]
        if any_fps and not rt_on:
            ev0 = any_fps[0]
            rt_off_only.append({"name": p["name"], "repo": p.get("repo"), "medianFps": ev0["metrics"]["medianFps"],
                                "fpsRt": ev0["metrics"].get("fpsRt"), "source": ev0["source"],
                                "takenDown": bool(p.get("takenDown"))})
            continue
        if rt_on:
            p["fpsRtOn"], p["fpsRtOnSource"] = rt_on[0]["metrics"]["medianFps"], rt_on[0]["source"]
        p.update(passed=best["passed"], failed=best["failed"], status=best["status"], primary=best["source"])
        # A platform named in the project's own name or repo counts too (e.g. "VIctory-NVIDIA-HWRT").
        label = (p["name"] + " " + (p.get("repo") or "")).lower()
        implied = {"gpu": [], "os": []}
        if re.search(r"nvidia|rtx|geforce", label): implied["gpu"].append("NVIDIA")
        if re.search(r"amd|rdna|radeon|7900xtx|9070|9060", label): implied["gpu"].append("AMD")
        if re.search(r"intel|\barc\b", label): implied["gpu"].append("Intel")
        if re.search(r"macos|\bmac\b", label): implied["os"].append("macOS"); implied["gpu"].append("Apple")
        if re.search(r"linux|proton|tuxbox", label): implied["os"].append("Linux")
        p["platforms"]["os"] = ["macOS" if v == "Mac" else v for v in p["platforms"]["os"]]
        for kind in ("os", "gpu"):
            for v in implied[kind]:
                if v not in p["platforms"][kind]:
                    p["platforms"][kind].append(v)
            p["platforms"][kind] = list(dict.fromkeys(p["platforms"][kind]))
        order_os, order_gpu = ["Windows", "Linux", "macOS"], ["NVIDIA", "AMD", "Intel", "Apple"]
        p["platforms"]["os"].sort(key=lambda v: order_os.index(v) if v in order_os else 9)
        p["platforms"]["gpu"].sort(key=lambda v: order_gpu.index(v) if v in order_gpu else 9)
        # Site owner's override: GPU makers shown only as listed until other makers are confirmed to work.
        _info = (manual.get("projectInfo") or {}).get((p.get("repo") or "").lower()) or {}
        if _info.get("gpuOnly"):
            p["platforms"]["gpu"] = list(_info["gpuOnly"])
        fps = p.get("fpsRtOn")
        inside = True
        if fps is not None:
            as_of = (pw or {}).get("updated") if p.get("fpsRtOnSource") == "portwatch" else None
            inside, line["builds"][p["id"]] = fps_line(line["builds"].get(p["id"], []), slot, fps, as_of)
        if tier == "standings" and not inside:
            # Still listed, but in a fold of its own instead of the standings.
            too_slow.append({"name": p["name"], "repo": p.get("repo"), "medianFps": fps, "passed": p["passed"],
                             "fpsSource": p.get("fpsRtOnSource"), "waiting": fps >= SLOW_FPS,
                             "takenDown": bool(p.get("takenDown")), "pushedAt": p.get("pushedAt")})
            continue
        (to_watch if tier == "watch" else out).append(p)
    save(line_path, line)
    swing = fps_line_swing(line["builds"])
    if swing is not None and swing > SLOW_SURE_FPS - SLOW_FPS:
        print(f"fps line: medians near {SLOW_FPS} fps now typically move {swing} fps between checks, more than the "
              f"{SLOW_SURE_FPS - SLOW_FPS:g} fps margin. See CLAUDE.md, Inclusion threshold.")
    standing = lambda p: (p["status"] != "playable", p["status"] == "no-data", -p["passed"], p["failed"],
                          -(p.get("fpsRtOn") or 0), p["name"].lower())
    out.sort(key=standing)
    to_watch.sort(key=standing)
    too_slow.sort(key=lambda x: (-x.get("fpsCounted", x["medianFps"]), x["name"].lower()))
    rt_off_only.sort(key=lambda x: (-(x["medianFps"] or 0), x["name"].lower()))
    too_few.sort(key=lambda x: (-(x["reportsRtOn"] or 0), x["name"].lower()))

    playable = [p for p in out if p["status"] == "playable"]
    inactive.sort(key=lambda x: (x["pushedAt"] or "", x["name"].lower()), reverse=True)
    tracked = {key_of(p["name"], p.get("repo")) for p in out + to_watch + too_few + inactive + too_slow + rt_off_only}
    watch = []
    for w in (manual.get("watchlist") or []) + (vuyp.get("watching") or []):
        k = key_of(w.get("name"), w.get("repo"))
        if k not in tracked and k not in {key_of(x.get("name"), x.get("repo")) for x in watch}:
            watch.append({"name": w.get("name"), "repo": w.get("repo"), "note": w.get("note")})

    # Site owner's hall of fame (8 Dec): projects honoured for what they did first, wherever they stand today.
    where = {}
    for lst, label in ((out, "standings"), (to_watch, "watch"), (too_slow, "slow"), (rt_off_only, "rtOff"),
                       (too_few, "few"), (inactive, "inactive")):
        for x in lst:
            where.setdefault(key_of(x["name"], x.get("repo")), (label, x))
    honours = []
    for k, info in (manual.get("projectInfo") or {}).items():
        h = info.get("honour")
        if not h:
            continue
        label, x = where.get(ALIASES.get(k.lower(), k.lower()), (None, {}))
        honours.append({"name": info.get("name") or x.get("name") or k, "repo": x.get("repo") or k, "since": h.get("since"),
                        "text": h.get("text"), "where": label, "fpsRtOn": None if x.get("fpsKind") == "raw" else x.get("fpsRtOn", x.get("medianFps")),
                        "fpsSource": x.get("fpsRtOnSource", x.get("fpsSource", x.get("source"))),
                        "badges": info.get("badges") or []})

    best_fps = max((p["evaluations"][0]["metrics"].get("medianFps") or 0 for p in out
                    if p["evaluations"][0]["source"] == "portwatch"), default=0)
    t = now_iso()
    tracker = {
        "generated": t,
        "rules": RULES,
        "thresholds": {"medianFps": MEDIAN_MIN, "low1Fps": LOW_MIN, "spikeMs": SPIKE_MAX_MS, "vramGb": VRAM_MAX, "ramGb": RAM_MAX,
                       "crashesPerHour": CRASH_MAX_PER_HOUR, "stabilityRuns": STABILITY_RUNS, "minReports": MIN_REPORTS, "slowFps": SLOW_FPS, "slowSureFps": SLOW_SURE_FPS, "watchMinReports": WATCH_MIN,
                       "activeHours": ACTIVE_HOURS,
                       "rtRating": RT_YES_MIN, "lightingRating": RT_FEATURE_MIN, "renderRating": RENDER_MIN, "pictureWeights": PICTURE_WEIGHTS, "featureFloor": FEATURE_FLOOR},
        "verdict": {"playable": bool(playable), "playableCount": len(playable),
                    "leader": out[0]["name"] if out else None, "leaderPassed": out[0]["passed"] if out else 0},
        "sources": {
            "portwatch": {"url": "https://portwatch-vi.xyz/lab/", "updated": (pw or {}).get("updated"),
                          "totals": (pw or {}).get("totals"), "via": pw_via},
            "vuyp": {"url": "https://github.com/vuyp/gta6-pc-race", "ended": vuyp.get("ended")},
            "buildwatch": {"url": "https://buildwatch.online/", "updated": (bw_raw or {}).get("updated"), "via": bw_via,
                           "graded": len(bwg.get("entries", [])), "gradedAt": bwg.get("checkedAt"), "pending": bw_pending},
            "manual": {"entries": len(manual.get("entries", [])), "lastCheck": manual.get("lastCheck")},
            "activity": {"url": activity.SITE, "via": aw_via, "fetched": (aw or {}).get("fetched"),
                         "builds": len([a for a in (aw or {}).get("builds") or [] if a.get("runs") or a.get("fidelity") is not None])},
        },
        "errors": errors,
        "notes": manual.get("notes") or [],
        "projects": out,
        "toWatch": to_watch,
        "tooFew": too_few,
        "inactive": inactive,
        "tooSlow": too_slow,
        "rtOffOnly": rt_off_only,
        "watching": watch,
        "ownerTestsOther": owner_tests_other,
        "honours": honours,
    }
    # Hardware support tracks (site owner, 8 Dec): Hardware tab only, never graded. PortWatch builds not excluded as inactive.
    gone = {key_of(x["name"], x.get("repo")) for x in inactive}
    active_ids = {bid for bid, b in ((pw or {}).get("builds") or {}).items() if key_of(b.get("name"), b.get("repo")) not in gone}
    try:
        hw_warn = hwtracks.update(tracker, pw, active_ids, curl, save, now_iso)
    except Exception as e:
        hw_warn = [f"Hardware tracks: {str(e)[:200]}"]
    # Fluxer: posts forwarded into the site owner's server, kept in private/ (never committed). Leads only.
    try:
        fx = fluxer.update([p.get("repo") for p in out + to_watch + too_few + inactive + too_slow + rt_off_only])
    except Exception as e:
        fx = {"connected": True, "error": str(e)[:200]}
    tracker["sources"]["fluxer"] = {k: fx.get(k) for k in ("connected", "checked")}
    hist = load(os.path.join(DATA, "history.json"), {"snapshots": []})
    tl_state = load(os.path.join(DATA, "timeline-state.json"), {})
    best = timeline.update(tracker, hist, tl_state)
    hardware.update(tracker, tl_state)
    save(os.path.join(DATA, "timeline-state.json"), tl_state)
    save(os.path.join(DATA, "tracker.json"), tracker)
    save(stab_path, stab)

    snap = {"t": t, "playable": len(playable), "bestPassed": out[0]["passed"] if out else 0,
            "bestRtOnFps": best.get("fps") or best_fps, "projects": len(out), "best": best}
    hist["snapshots"].append(snap)
    hist["snapshots"] = hist["snapshots"][-1500:]
    save(os.path.join(DATA, "history.json"), hist)

    print(f"{len(out)} projects graded; playable: {len(playable)}; leader: {tracker['verdict']['leader']} "
          f"({tracker['verdict']['leaderPassed']}/6); PortWatch via {pw_via}; BuildWatch via {bw_via}")
    if fx.get("connected"):
        print(f"Fluxer: {fx.get('new', 0)} new messages, {fx.get('toRead', 0)} relevant to read in private/fluxer-inbox.json"
              + (f" (error: {fx['error']})" if fx.get("error") else ""))
    if bw_pending:
        print("BuildWatch tests to grade by hand:", ", ".join(f"{x['name']} ({x['repo']})" for x in bw_pending))
    for e in errors:
        print("WARNING:", e, file=sys.stderr)
    for e in hw_warn:
        print("WARNING (Hardware tab only):", e, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
