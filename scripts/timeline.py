"""Timeline estimator for GTA VI PC Realistic.

Milestones come from the site owner's suggestions on vuyp/gta6-pc-race:
  - issue #8: three lanes (picture 1-5, speed 0-6, stability 0-3)
  - issue #24: stage 8 "Pleasantly playable" and stage 9 "Perfect experience"
plus this site's own playable bar. Only ray-tracing-on measurements count.

Estimates are conservative on purpose and RATCHETED: a published date can only move
earlier. It moves later only if the date passes without the milestone, and that is
recorded on the page as a miss.
"""
import math, datetime

DAY = 86400.0
MIN_REPORTS = 25                  # site owner (1 Dec): only builds with 25+ RT-on reports feed the estimates
CRASH_RUNS = 3           # checks averaged for a crash rate; same as STABILITY_RUNS in update.py
WINDOW_DAYS = 4          # trend window
MARGIN = 1.5             # +50% on every raw estimate
CONVERGE_DAYS = 7        # extra time for one build to combine several achievements
HORIZON_DAYS = 365

# Prior rates, used before there is enough history (and as bounds after).
PRIOR = {
    "fps":      ("log", math.log(2) / 21),   # fps doubles every 21 days
    "render":   ("lin", 0.005),              # crowd picture rating +0.005 per day
    "lighting": ("lin", 0.005),
    "rt":       ("lin", 0.005),
    "crash":    ("logdown", math.log(2) / 21),  # crash rate halves every 21 days
}

# Lane steps from issue #8
def speed_step(fps):
    if fps is None: return None
    for step, lo in ((6, 60), (5, 30), (4, 24), (3, 15), (2, 10), (1, 2)):
        if fps >= lo: return step
    return 0

def picture_step(render, lighting, rt):
    if render is None: return None
    if rt is not None and rt >= 0.8 and (lighting or 0) >= 0.8 and render >= 0.9: return 5
    if (lighting or 0) >= 0.8 and render >= 0.75: return 4
    if render >= 0.6: return 3
    if render >= 0.4: return 2
    return 1

def stability_step(cph):
    if cph is None: return None
    if cph <= 0.1: return 3
    if cph <= 1 / 3: return 2
    if cph <= 2: return 1
    return 0

SPEED_NAMES = {0: "Not a video game", 1: "Very, very slow", 2: "Slow", 3: "WIP, starts to be playable",
               4: "Normal speed", 5: "Console-like", 6: "Ultra-fast"}
PICTURE_NAMES = {1: "No usable picture", 2: "Basic shapes and textures", 3: "Detailed shapes",
                 4: "Working lighting", 5: "Fully working graphics, console-like with RT"}
STAB_NAMES = {0: "Unstable", 1: "Mostly works", 2: "Almost stable", 3: "Doesn't crash"}

# Conditions: (metric, op, value). One project must meet all of a milestone's conditions.
MILESTONES = [
    {"id": "speed-3", "lane": "Speed", "name": "Speed 3: WIP, starts to be playable", "rule": "15 fps or more with RT on",
     "cond": [("fps", ">=", 15)], "credit": 8},
    {"id": "picture-4", "lane": "Picture", "name": "Picture 4: Working lighting", "rule": "Lighting rated 0.8+, picture 0.75+",
     "cond": [("lighting", ">=", 0.8), ("render", ">=", 0.75)], "credit": 8},
    {"id": "stability-2", "lane": "Stability", "name": "Stability 2: Almost stable", "rule": "At most one crash every 3 hours",
     "cond": [("crash", "<=", 1 / 3)], "credit": 8},
    {"id": "speed-4", "lane": "Speed", "name": "Speed 4: Normal speed", "rule": "24 fps or more with RT on",
     "cond": [("fps", ">=", 24)], "credit": 8},
    {"id": "speed-5", "lane": "Speed", "name": "Speed 5: Console-like", "rule": "30 fps or more with RT on",
     "cond": [("fps", ">=", 30)], "credit": 8},
    {"id": "stability-3", "lane": "Stability", "name": "Stability 3: Doesn't crash", "rule": "At most one crash every 10 hours",
     "cond": [("crash", "<=", 0.1)], "credit": 8},
    {"id": "picture-5", "lane": "Picture", "name": "Picture 5: Console-like with RT", "rule": "RT and lighting rated 0.8+, picture 0.9+",
     "cond": [("rt", ">=", 0.8), ("lighting", ">=", 0.8), ("render", ">=", 0.9)], "credit": 8},
    {"id": "stage-8", "lane": "Stage", "name": "Stage 8: Pleasantly playable", "rule": "One build: 30 fps, under 1 crash per hour, working lighting",
     "cond": [("fps", ">=", 30), ("crash", "<=", 1), ("lighting", ">=", 0.8), ("render", ">=", 0.75)], "credit": 24},
    {"id": "playable", "lane": "Bar", "name": "Playable by this site's rules", "rule": "One build passes all six rules",
     "cond": [("fps", ">=", 35), ("rt", ">=", 0.7), ("lighting", ">=", 0.8), ("render", ">=", 0.9), ("crash", "<=", 0.25)],
     "extra": "Also needs 1% lows of 25 fps, 16 GB VRAM and 32 GB RAM in the same build.", "credit": None},
    {"id": "stage-9", "lane": "Stage", "name": "Stage 9: Perfect experience", "rule": "One build: 40+ fps, barely any crashes, console-like picture with RT",
     "cond": [("fps", ">=", 40), ("crash", "<=", 0.1), ("rt", ">=", 0.8), ("lighting", ">=", 0.8), ("render", ">=", 0.9)], "credit": 24},
    {"id": "speed-6", "lane": "Speed", "name": "Speed 6: Ultra-fast", "rule": "60 fps or more with RT on",
     "cond": [("fps", ">=", 60)], "credit": 8},
]

# Reached before this site existed, from vuyp's dated record (rendered frames, RT state not stated).
EARLIER = [
    {"name": "Recognisable picture", "date": "2026-11-23", "note": "From vuyp's tracker"},
    {"name": "In-game with control", "date": "2026-11-24", "note": "From vuyp's tracker"},
    {"name": "vuyp's playable bar: 20 fps for 30 min", "date": "2026-11-26",
     "note": "One project's own report (Vice-Tay, 21.1 fps, RT off). Unverified, and below this site's bar"},
]


def parse(t):
    return datetime.datetime.fromisoformat(t.replace("Z", "+00:00"))


def iso(dt):
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def meets(v, op, x):
    return v is not None and (v >= x if op == ">=" else v <= x)


def steady_crash(m):
    """Crashes per hour as the crash rule judges them (site owner, 29 Dec 2026): the average of the last 3 checks,
    None until there are 3."""
    return m.get("crashesPerHourAvg") if (m.get("crashRuns") or 0) >= CRASH_RUNS else None


def samples(projects):
    """Per-project RT-on measurement sets usable for the timeline."""
    out = []
    for p in projects:
        for ev in p["evaluations"]:
            m = ev["metrics"]
            if ev["source"] == "portwatch":
                if (m.get("reportsRtOn") or 0) < MIN_REPORTS:
                    continue
                rt_known = ev["checks"]["rt"]["state"] != "unknown"
                out.append({"name": p["name"], "fps": m.get("medianFps"), "render": m.get("render"),
                            "lighting": m.get("lightingRating"), "rt": m.get("rtRating") if rt_known else None,
                            "crash": steady_crash(m)})
            elif ev["source"] in ("manual", "buildwatch") and ev["checks"]["rt"]["state"] == "pass":
                out.append({"name": p["name"], "fps": m.get("medianFps"), "render": None, "lighting": None,
                            "rt": None, "crash": None})
    return out


def bests(smp):
    b = {}
    for k in ("fps", "render", "lighting", "rt"):
        vals = [s[k] for s in smp if s.get(k) is not None]
        b[k] = max(vals) if vals else None
    vals = [s["crash"] for s in smp if s.get("crash") is not None]
    b["crash"] = min(vals) if vals else None
    return b


def lanes_for(m):
    """Issue #8 lane steps for one evaluation's metrics (RT-on figures)."""
    return {"speed": speed_step(m.get("medianFps")),
            "picture": picture_step(m.get("render"), m.get("lightingRating"), m.get("rtRating")),
            "stability": stability_step(m.get("crashesPerHour"))}


def rate(metric, snaps, now):
    kind, prior = PRIOR[metric]
    pts = [(parse(s["t"]), s.get("best", {}).get(metric)) for s in snaps]
    pts = [(t, v) for t, v in pts if v is not None and (now - t).total_seconds() <= WINDOW_DAYS * DAY]
    if len(pts) < 2 or (pts[-1][0] - pts[0][0]).total_seconds() < 2 * DAY:
        return prior, "prior"
    (t0, v0), (t1, v1) = pts[0], pts[-1]
    days = (t1 - t0).total_seconds() / DAY
    if kind == "lin":
        obs = (v1 - v0) / days
    elif kind == "log":
        obs = math.log(max(v1, 1e-3) / max(v0, 1e-3)) / days
    else:
        obs = math.log(max(v0, 1e-3) / max(v1, 1e-3)) / days
    used = min(max(0.5 * obs, prior / 2), prior * 2) if obs > 0 else prior / 2
    return used, "trend"


def days_needed(metric, current, op, target, r):
    if current is None:
        return None
    if meets(current, op, target):
        return 0.0
    kind = PRIOR[metric][0]
    if kind == "lin":
        return (target - current) / r
    if kind == "log":
        return math.log(target / max(current, 1e-3)) / r
    return math.log(max(current, 1e-3) / target) / r


def update(tracker, hist, state):
    now = parse(tracker["generated"])
    smp = samples(tracker["projects"])
    best = bests(smp)
    snaps = hist.get("snapshots", [])
    rates = {k: rate(k, snaps + [{"t": tracker["generated"], "best": best}], now) for k in PRIOR}
    ms_state = state.setdefault("milestones", {})
    rows = []
    for ms in MILESTONES:
        st = ms_state.setdefault(ms["id"], {"revisions": []})
        winners = [s["name"] for s in smp if all(meets(s.get(m), op, x) for m, op, x in ms["cond"])]
        # Our bar needs the full grading, not just the trended metrics.
        if ms["id"] == "playable":
            winners = [p["name"] for p in tracker["projects"] if p["status"] == "playable"]
        row = {"id": ms["id"], "lane": ms["lane"], "name": ms["name"], "rule": ms["rule"], "extra": ms.get("extra"),
               "credit": ms["credit"]}
        if st.get("reachedAt"):
            row.update(state="reached", reachedAt=st["reachedAt"], by=st.get("by"))
            rows.append(row); continue
        if winners:
            if st.get("pendingSince"):
                st["reachedAt"], st["by"] = st["pendingSince"], winners[0]
                row.update(state="reached", reachedAt=st["reachedAt"], by=winners[0])
                rows.append(row); continue
            st["pendingSince"] = tracker["generated"]
            row.update(state="pending", by=winners[0])
        else:
            st.pop("pendingSince", None)

        # Raw estimate: slowest condition, from the best value any project has reached.
        parts, blocked = [], []
        for m, op, x in ms["cond"]:
            d = days_needed(m, best.get(m), op, x, rates[m][0])
            if d is None:
                blocked.append(m)
            else:
                parts.append(d)
        progress = []
        for m, op, x in ms["cond"]:
            progress.append({"metric": m, "best": best.get(m), "target": x, "op": op})
        row["progress"] = progress
        if blocked:
            raw = None
        else:
            d = max(parts) if parts else 0
            if len(ms["cond"]) > 1:
                d += CONVERGE_DAYS
            d = math.ceil(max(d, 1) * MARGIN)
            raw = None if d > HORIZON_DAYS else iso((now + datetime.timedelta(days=d)).replace(hour=0, minute=0, second=0))

        pub = st.get("published")
        if pub and parse(pub) < now and row.get("state") != "pending":
            # The date passed without the milestone: the only case where a date moves later.
            new = raw or None
            st["revisions"].append({"t": tracker["generated"], "from": pub, "to": new, "why": "missed"})
            st["missed"] = st.get("missed", 0) + 1
            st["published"] = new
        elif raw and (not pub or raw < pub):
            if pub:
                st["revisions"].append({"t": tracker["generated"], "from": pub, "to": raw, "why": "earlier"})
            st.setdefault("firstPublished", raw)
            st["published"] = raw
        st["revisions"] = st["revisions"][-20:]
        row.setdefault("state", "estimated" if st.get("published") else "no-estimate")
        row.update(estimate=st.get("published"), firstEstimate=st.get("firstPublished"),
                   missed=st.get("missed", 0), revisions=st["revisions"][-5:],
                   blockedBy=blocked or None)
        rows.append(row)

    state["updated"] = tracker["generated"]
    tracker["timeline"] = {
        "earlier": EARLIER,
        "milestones": rows,
        "best": best,
        "rates": {k: {"value": v, "basis": b} for k, (v, b) in rates.items()},
        "method": {"margin": MARGIN, "convergeDays": CONVERGE_DAYS, "windowDays": WINDOW_DAYS,
                   "minReports": MIN_REPORTS, "horizonDays": HORIZON_DAYS},
    }
    return best
