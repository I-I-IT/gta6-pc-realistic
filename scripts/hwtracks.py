"""Hardware support tracks (site owner, 8 Dec 2026): Steam Deck, 8 GB cards, cards under 8 GB, GTX 10 series.

Shown on the Hardware tab only, never graded, never in the standings, the verdict, the timeline or the estimates.
Two inputs:
  - PortWatch's public stats endpoint (/api/lab/stats/<build>), read for every active build: reports by VRAM size
    (`vram.byCap`: reports, how many ran out of VRAM, median VRAM used), frame rates per card (`sameCards`) and the
    newest reports (`recent`: card, RT on/off, how far it got, fps). `recent` holds only the newest 15 per build, so
    sightings of rare cards (GTX 10, Steam Deck, small cards) are kept in data/sources/portwatch-cards.json.
  - data/hwtracks.json, kept by hand by the scheduled check from tracked projects' issues and pull requests (and
    Reddit when it can be reached): plain-language work items and, per track, the furthest a project says it got.
Frame rates here are testers' or projects' own, rendered, and always shown with their RT state.
"""
import calendar, json, os, re, time, urllib.parse

DATA = os.path.join(os.path.dirname(__file__), "..", "data")
STATS_URL = "https://portwatch-vi.xyz/api/lab/stats/"

TRACKS = [
    {"id": "steamdeck", "name": "Steam Deck",
     "goal": "Runs on Valve's handheld: SteamOS, a 4-core APU, 16 GB of memory shared by the CPU and the GPU.",
     "takes": "The Deck has about 40% of the Series S's graphics power (8 RDNA 2 compute units against 20), half its "
              "processor cores at lower clocks, and 16 GB of slower memory (88-102 GB/s against 224) shared by the game, "
              "its graphics and SteamOS, with the graphics driver allowed 8 GB of it by default. The game also goes "
              "through two translation layers there: the port, then Proton to Vulkan. Getting it to run means rendering "
              "well below the console's resolution, ray tracing at its lowest or off, a lower frame-rate target than the "
              "console's 30, and careful memory limits so the whole system does not freeze."},
    {"id": "vram8", "name": "8 GB cards",
     "goal": "Runs on 8 GB cards without running out of video memory: RTX 4060, 3060 Ti, 3070, RX 6600, 7600 and the like.",
     "takes": "The Series S gives the game about 8 GB in all, for its processor and graphics work together. An 8 GB card "
              "has to hold the graphics share plus what the port adds (translated copies, ray-tracing structures, "
              "pipeline caches) and what Windows keeps for itself. It fits only with the Series S profile, smaller "
              "streaming budgets and trimmed textures, and when it spills over, frame rates collapse until memory is freed."},
    {"id": "vramUnder8", "name": "Under 8 GB",
     "goal": "Then 6 GB cards (RTX 2060, GTX 1660, 6 GB laptops), then 4 GB ones (GTX 1650, RTX 3050 laptops).",
     "takes": "This is less than the console gives the game. Its texture streaming pool alone is about 4 GB in the "
              "Series S profile, so ports have to patch the game's own budgets down, keep textures at reduced quality "
              "and stream constantly over the PCIe bus. GTX 16 cards also have no ray-tracing hardware, so RT is "
              "replaced by stand-ins. 4 GB is another step down: rendering at 720p or below, with blurry textures and "
              "late-loading faces and objects."},
    {"id": "gtx10", "name": "GTX 10 series",
     "goal": "Runs on Pascal cards (GTX 1060 to 1080 Ti). They lack mesh shaders, which the game draws most of its world with, and hardware RT.",
     "takes": "Pascal has no mesh shaders, no ray-tracing hardware and none of the inline ray tracing the game uses, and "
              "it lacks other features the translated shaders rely on. Each has to be redone with general-purpose "
              "compute work, which costs far more than on cards built for it, or the world does not draw. These cards "
              "are often paired with 4-core processors too. The realistic goal is \"it runs\": RT off with stand-in "
              "lighting, low resolution and frame rates well under the console's. Our bar needs RT at Series S "
              "quality, which these cards cannot reach in hardware."},
]

# PortWatch's "how far it got", in order. Its own "playable" label is never used as ours: it counts as "in the world".
REACHED = ["none", "loads", "boots", "menu", "world", "playable"]
STAGES = ["Tried", "Starts", "Menu", "In the world", "20 fps", "Our bar"]
STAGE_OF = {"none": 0, "loads": 1, "boots": 1, "menu": 2, "world": 3, "playable": 3}
FPS_STEP = 20

DECK_RE = re.compile(r"steam\s*deck|custom\s*gpu\s*0(405|932)|van\s*gogh|sephiroth|aerith", re.I)
GTX10_RE = re.compile(r"\bGTX\s*10[5-8]0\b|\bGT\s*1030\b|\bTitan\s*Xp?\b", re.I)
SIZE_RE = re.compile(r"(\d+)\s*GB", re.I)
# Cards whose VRAM is not in their name. Only sizes that card was sold with in one size.
KNOWN_VRAM = {
    "rtx 4060": 8, "rtx 4060 laptop": 8, "rtx 3060 ti": 8, "rtx 3070": 8, "rtx 3070 ti": 8, "rtx 3070 laptop": 8,
    "rtx 5060": 8, "rtx 5060 laptop": 8, "rtx 2070": 8, "rtx 2070 super": 8, "rtx 2080": 8, "rtx 2080 super": 8,
    "rtx 3050": 8, "rtx 4070 laptop": 8, "rtx 5070 laptop": 8, "rx 6600": 8, "rx 6600 xt": 8, "rx 6650 xt": 8,
    "rx 7600": 8, "rx 5700": 8, "rx 5700 xt": 8, "rx 7650 gre": 8, "arc a750": 8, "arc a580": 8,
    "rtx 2060": 6, "rtx 3060 laptop": 6, "rtx 4050 laptop": 6, "rtx 5050 laptop": 8, "gtx 1660": 6, "gtx 1660 super": 6,
    "gtx 1660 ti": 6, "rx 5600 xt": 6, "rtx 2050 laptop": 4, "rtx 3050 laptop": 4, "gtx 1650": 4, "gtx 1650 super": 4,
    "arc a380": 6, "gtx 960m": 2, "gt 710": 2, "gtx 1070": 8, "gtx 1080": 8, "gtx 1080 ti": 11,
}


def card_vram(name):
    m = SIZE_RE.search(name or "")
    if m:
        return int(m.group(1))
    return KNOWN_VRAM.get(re.sub(r"\s+", " ", (name or "").strip().lower()))


def load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return default


REFRESH_HOURS = 20                # once a day: the per-card figures move slowly and the endpoint is rate-limited


def fetch_stats(build_ids, curl, warnings, cache):
    """Refresh the per-card cache for these builds. A build that cannot be fetched keeps its last good copy."""
    failed = []
    for bid in build_ids:
        d = None
        for attempt in range(3):   # the endpoint answers 500 when asked too fast
            try:
                d = json.loads(curl(STATS_URL + urllib.parse.quote(bid, safe="")))
                break
            except Exception:
                time.sleep(5 * (attempt + 1))
        if not isinstance(d, dict) or not isinstance(d.get("modes"), dict):
            failed.append(bid)
            continue
        c = cache["builds"].setdefault(bid, {"seen": []})
        c["name"] = (d.get("build") or {}).get("name") or c.get("name") or bid
        c["fetched"] = d.get("at")
        c["byCap"] = {m: ((d["modes"].get(m) or {}).get("vram") or {}).get("byCap") or [] for m in ("on", "off")}
        c["sameCards"] = d.get("sameCards") or []
        seen = {json.dumps(x, sort_keys=True) for x in c["seen"]}
        for r in d.get("recent") or []:
            g = r.get("gpu") or ""
            v = card_vram(g)
            if DECK_RE.search(g) or GTX10_RE.search(g) or (v is not None and v <= 8):
                k = json.dumps(r, sort_keys=True)
                if k not in seen:
                    c["seen"].append(r)
                    seen.add(k)
        c["seen"] = sorted(c["seen"], key=lambda r: r.get("at") or 0)[-300:]
        time.sleep(2)
    if failed:
        warnings.append(f"PortWatch stats: per-card figures not fetched for {len(failed)} builds; their last good copy is used")
    return failed


MIN_FPS_REPORTS = 3               # the "20 fps" step needs the median of at least 3 in-world reports (same build, same RT)


def furthest(reports, names):
    """Furthest point PortWatch's testers reached on this hardware.
    "Starts", "Menu" and "In the world" can come from one report. The "20 fps" step needs the median of at least
    MIN_FPS_REPORTS in-world reports from one build with the same RT state: one tester's figure is not enough."""
    best = None
    groups = {}
    for bid, r in reports:
        s = STAGE_OF.get(r.get("reached") or "none", 0)
        cand = {"stage": s, "project": names.get(bid, bid), "card": r.get("gpu"), "fps": r.get("fps") if s >= 3 else None,
                "rt": r.get("rt"), "at": r.get("at"), "n": 1, "source": "portwatch"}
        key = (s, False, 0, r.get("at") or 0)   # newest single report at the furthest stage
        if best is None or key > best[0]:
            best = (key, cand)
        if s >= 3 and r.get("fps") is not None:
            groups.setdefault((bid, r.get("rt")), []).append(r)
    for (bid, rt), rs in groups.items():
        if len(rs) < MIN_FPS_REPORTS:
            continue
        f = sorted(x["fps"] for x in rs)
        med = f[len(f) // 2] if len(f) % 2 else round((f[len(f) // 2 - 1] + f[len(f) // 2]) / 2, 1)
        cards = sorted({x.get("gpu") for x in rs if x.get("gpu")})
        cand = {"stage": 4 if med >= FPS_STEP else 3, "project": names.get(bid, bid), "card": ", ".join(cards[:3]) + ("…" if len(cards) > 3 else ""),
                "fps": med, "rt": rt, "at": max(x.get("at") or 0 for x in rs), "n": len(rs), "source": "portwatch"}
        key = (cand["stage"], True, med + (0.01 if rt == "on" else 0), cand["at"])
        if key > best[0]:
            best = (key, cand)
    return best[1] if best else None


def build(cache, curated, names):
    """Per-track figures for tracker.json -> hardwareTracks."""
    hand = {t.get("id"): t for t in (curated.get("tracks") or [])}
    all_seen = [(bid, r) for bid, c in cache["builds"].items() if bid in names for r in c.get("seen") or []]
    out = []
    for t in TRACKS:
        tid = t["id"]
        if tid == "steamdeck":
            reps = [(b, r) for b, r in all_seen if DECK_RE.search(r.get("gpu") or "")]
        elif tid == "gtx10":
            reps = [(b, r) for b, r in all_seen if GTX10_RE.search(r.get("gpu") or "")]
        elif tid == "vram8":
            reps = [(b, r) for b, r in all_seen if card_vram(r.get("gpu")) == 8 and not GTX10_RE.search(r.get("gpu") or "")]
        else:
            reps = [(b, r) for b, r in all_seen if (card_vram(r.get("gpu")) or 99) < 8 and not GTX10_RE.search(r.get("gpu") or "")]
        auto = furthest(reps, names)
        h = hand.get(tid) or {}
        claimed = h.get("furthest")
        if claimed and isinstance(claimed.get("stage"), int):
            claimed = dict(claimed, source="project")
        best = max([x for x in (auto, claimed) if x], key=lambda x: (x["stage"], x.get("fps") or 0), default=None)
        row = {"id": tid, "name": t["name"], "goal": t["goal"], "takes": t["takes"], "stages": STAGES, "stage": best["stage"] if best else None,
               "furthest": auto, "claimed": claimed, "reports": len(reps),
               "items": sorted(h.get("items") or [], key=lambda x: x.get("date") or "", reverse=True)}
        if tid in ("vram8", "vramUnder8"):
            sizes = [8] if tid == "vram8" else [6, 4, 3, 2]
            builds = []
            for bid, c in cache["builds"].items():
                if bid not in names:
                    continue
                for mode in ("on", "off"):
                    caps = [x for x in (c.get("byCap") or {}).get(mode) or [] if x.get("gb") in sizes]
                    n = sum(x.get("reports") or 0 for x in caps)
                    if n:
                        builds.append({"project": names[bid], "rt": mode, "reports": n,
                                       "out": sum(x.get("out") or 0 for x in caps),
                                       "median": caps[0].get("median") if len(caps) == 1 else None})
            row["byBuild"] = builds
            on8 = [b for b in builds if b["rt"] == "on" and b["reports"] >= 10]
            row["fewestOut"] = min(on8, key=lambda b: (b["out"] / b["reports"], -b["reports"]), default=None)
            if tid == "vram8":
                fps = []
                for bid, c in cache["builds"].items():
                    if bid not in names:
                        continue
                    for sc in c.get("sameCards") or []:
                        on = sc.get("on") or {}
                        if card_vram(sc.get("card")) == 8 and (on.get("n") or 0) >= 5 and on.get("median") is not None:
                            fps.append({"project": names[bid], "card": sc["card"], "n": on["n"], "median": on["median"]})
                row["bestFpsRtOn"] = max(fps, key=lambda x: x["median"], default=None)
        out.append(row)
    return {"tracks": out, "checkedAt": curated.get("checkedAt"), "reddit": curated.get("reddit")}


def update(tracker, pw, active_ids, curl, save, now_iso):
    """Fetch per-card stats for active PortWatch builds (once a day) and write tracker['hardwareTracks'].
    Returns warnings; they are printed, and shown on the Hardware tab only, never in the main tab's errors."""
    path = os.path.join(DATA, "sources", "portwatch-cards.json")
    cache = load(path, {"builds": {}})
    cache.setdefault("builds", {})
    names = {bid: (b.get("name") or bid) for bid, b in ((pw or {}).get("builds") or {}).items() if bid in active_ids}
    warnings = []
    last = cache.get("refreshed")
    due = not last or time.time() - calendar.timegm(time.strptime(last, "%Y-%m-%dT%H:%M:%SZ")) > REFRESH_HOURS * 3600
    want = sorted(b for b in names if due or b not in cache["builds"])
    if want:
        failed = fetch_stats(want, curl, warnings, cache)
        if due and len(failed) < len(want):
            cache["refreshed"] = now_iso()
        save(path, cache)
    curated = load(os.path.join(DATA, "hwtracks.json"), {"tracks": []})
    tracker["hardwareTracks"] = build(cache, curated, names)
    tracker["hardwareTracks"].update({"cardsRefreshed": cache.get("refreshed"), "warnings": warnings})
    return warnings
