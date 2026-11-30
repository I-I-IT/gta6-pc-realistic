"""Hardware estimator for GTA VI PC Realistic.

Model (all assumptions are shown on the page):
  - PortWatch's community figures stand for an RTX 4070 / Ryzen 7 7700X-class PC (PortWatch's own reference).
  - A card's frame rate scales with its relative ray-tracing performance (RTX 4070 = 100). These indexes are
    rough estimates from public 1440p ray-tracing benchmarks, not measurements of this game.
  - Ports improve along a logistic curve: fast now, slowing down as they approach a ceiling. The ceiling is
    what a fully optimised port could do: the Xbox Series S runs the game at 30 fps with an index of about 18,
    and a translated port is assumed to keep 80% of native efficiency.
  - Every date gets the same +50% margin as the timeline, and per-card dates are ratcheted: once published,
    they only move earlier unless they pass unmet.
"""
import math, datetime

REF_INDEX = 100            # RTX 4070 class = PortWatch's reference PC
SERIES_S_INDEX = 18        # Xbox Series S GPU on the same scale (about an RX 6500 XT)
CONSOLE_FPS = 30
PORT_EFFICIENCY = 0.8
TARGET_FPS = 35
OPTIMISED_SHARE = 0.9      # "fully optimised" = 90% of the ceiling
MARGIN = 1.5
OPTIMISED_VRAM_GB = 8      # Series S has about 8 GB of fast graphics memory
OPTIMISED_RAM_GB = 16
OFFICIAL_LAUNCH = {"date": "2027-03-31", "label": "Official PC release (rumoured)",
                   "note": "Rumoured for Q1 2027, taken as 31 March 2027. Not confirmed by Rockstar."}

# name, maker, VRAM GB, relative RT performance (RTX 4070 = 100), estimated
GPUS = [
    ("RTX 5090", "NVIDIA", 32, 260), ("RTX 4090", "NVIDIA", 24, 215), ("RTX 5080", "NVIDIA", 16, 165),
    ("RTX 4080 Super", "NVIDIA", 16, 155), ("RTX 4080", "NVIDIA", 16, 150), ("RTX 5070 Ti", "NVIDIA", 16, 140),
    ("RTX 4070 Ti Super", "NVIDIA", 16, 130), ("RTX 4070 Ti", "NVIDIA", 12, 120), ("RTX 4070 Super", "NVIDIA", 12, 112),
    ("RTX 5070", "NVIDIA", 12, 108), ("RTX 4070", "NVIDIA", 12, 100), ("RTX 3090 Ti", "NVIDIA", 24, 95),
    ("RTX 3090", "NVIDIA", 24, 88), ("RTX 3080 Ti", "NVIDIA", 12, 86), ("RTX 3080", "NVIDIA", 10, 80),
    ("RTX 5060 Ti 16 GB", "NVIDIA", 16, 78), ("RTX 4060 Ti 16 GB", "NVIDIA", 16, 72), ("RTX 4060 Ti 8 GB", "NVIDIA", 8, 70),
    ("RTX 3070 Ti", "NVIDIA", 8, 70), ("RTX 5060", "NVIDIA", 8, 68), ("RTX 3070", "NVIDIA", 8, 65),
    ("RTX 4060", "NVIDIA", 8, 58), ("RTX 2080 Ti", "NVIDIA", 11, 58), ("RTX 3060 Ti", "NVIDIA", 8, 56),
    ("RTX 3060 12 GB", "NVIDIA", 12, 45), ("RTX 2070 Super", "NVIDIA", 8, 45), ("RTX 3050", "NVIDIA", 8, 28),
    ("RTX 2060", "NVIDIA", 6, 30),
    ("RX 9070 XT", "AMD", 16, 115), ("RX 7900 XTX", "AMD", 24, 105), ("RX 9070", "AMD", 16, 100),
    ("RX 7900 XT", "AMD", 20, 90), ("RX 7900 GRE", "AMD", 16, 78), ("RX 7800 XT", "AMD", 16, 72),
    ("RX 9060 XT 16 GB", "AMD", 16, 70), ("RX 6950 XT", "AMD", 16, 62), ("RX 7700 XT", "AMD", 12, 60),
    ("RX 6900 XT", "AMD", 16, 58), ("RX 6800 XT", "AMD", 16, 55), ("RX 6800", "AMD", 16, 48),
    ("RX 7600 XT", "AMD", 16, 42), ("RX 6750 XT", "AMD", 12, 40), ("RX 7600", "AMD", 8, 40),
    ("RX 6700 XT", "AMD", 12, 38), ("RX 6650 XT", "AMD", 8, 30), ("RX 6600", "AMD", 8, 28),
    ("Arc B580", "Intel", 12, 60), ("Arc B570", "Intel", 10, 50), ("Arc A770", "Intel", 16, 45), ("Arc A750", "Intel", 8, 40),
]

CPU_TIERS = [
    {"id": "ref", "name": "Ryzen 7000/9000 or Intel 13th/14th gen and newer", "factor": 1.0},
    {"id": "mid", "name": "Ryzen 5000 or Intel 12th gen", "factor": 0.85},
    {"id": "old", "name": "Ryzen 3000 or Intel 10th/11th gen", "factor": 0.7},
    {"id": "older", "name": "Older than that", "factor": 0.55},
]


def parse(t):
    return datetime.datetime.fromisoformat(t.replace("Z", "+00:00"))


def iso_day(dt):
    return dt.replace(hour=0, minute=0, second=0, microsecond=0).isoformat().replace("+00:00", "Z")


def ceiling_ref():
    """Best RT-on fps a fully optimised port could reach on the reference PC."""
    return CONSOLE_FPS * (REF_INDEX / SERIES_S_INDEX) * PORT_EFFICIENCY


def days_to(target_ref, f0, k):
    """Logistic curve from f0 towards the ceiling at early rate k. None = never."""
    P = ceiling_ref()
    if f0 is None or f0 <= 0 or k <= 0:
        return None
    if f0 >= target_ref:
        return 0.0
    if target_ref >= P:
        return None
    return math.log((P / f0 - 1) / (P / target_ref - 1)) / k


def ratchet(st, key, raw, now):
    """Same rule as the timeline: dates only move earlier unless they pass unmet."""
    pub = st.get(key)
    if pub and parse(pub) < now and (raw is None or raw > pub):
        st[key] = raw
        st[key + "_missed"] = st.get(key + "_missed", 0) + 1
    elif raw and (not pub or raw < pub):
        st[key] = raw
    return st.get(key)


def update(tracker, state):
    now = parse(tracker["generated"])
    tl = tracker.get("timeline") or {}
    f0 = (tl.get("best") or {}).get("fps")
    k = ((tl.get("rates") or {}).get("fps") or {}).get("value") or 0
    P = ceiling_ref()
    st = state.setdefault("hardware", {})

    # Memory the current RT-on builds need (lowest among builds with community data).
    vram_now = [p["evaluations"][0]["metrics"].get("vram") for p in tracker["projects"]
                if p["evaluations"][0]["source"] == "portwatch" and p["evaluations"][0]["metrics"].get("vram")]
    ram_now = [p["evaluations"][0]["metrics"].get("ram") for p in tracker["projects"]
               if p["evaluations"][0]["source"] == "portwatch" and p["evaluations"][0]["metrics"].get("ram")]
    need_vram_now = min(vram_now) if vram_now else None
    need_ram_now = min(ram_now) if ram_now else None

    d_opt = days_to(P * OPTIMISED_SHARE, f0, k)
    raw_opt = iso_day(now + datetime.timedelta(days=math.ceil(d_opt * MARGIN))) if d_opt is not None else None
    optimised = ratchet(st, "optimised", raw_opt, now)

    # Frame rate alone is not playable: the picture (RT) and crash rules must be met too, by some build.
    gates = []
    for m in tl.get("milestones") or []:
        if m["id"] in ("picture-5", "stability-3") and m.get("state") != "reached" and m.get("estimate"):
            gates.append(m["estimate"])
    gate = max(gates) if gates else None
    playable_ms = next((m.get("estimate") for m in tl.get("milestones") or []
                        if m["id"] == "playable" and m.get("state") != "reached"), None)

    cards = []
    gst = st.setdefault("gpus", {})
    for name, maker, vram, idx in GPUS:
        need_ref = TARGET_FPS * REF_INDEX / idx
        today = round(f0 * idx / REF_INDEX, 1) if f0 else None
        d = days_to(need_ref, f0, k)
        if need_ref > P * OPTIMISED_SHARE:
            raw, when = None, ("never" if need_ref > P else "optimised")
        elif d is None:
            raw, when = None, "unknown"
        else:
            raw = iso_day(now + datetime.timedelta(days=math.ceil(max(d, 1) * MARGIN))) if d > 0 else None
            g = max([x for x in (gate, playable_ms if idx <= REF_INDEX else None) if x], default=None)
            if g and (raw is None or g > raw):
                raw = g
            when = "date" if raw else "now"
        pub = ratchet(gst.setdefault(name, {}), "date", raw, now) if raw else gst.get(name, {}).get("date")
        if when == "optimised" and optimised:
            pub = optimised
        cards.append({"name": name, "maker": maker, "vram": vram, "index": idx, "fpsToday": today,
                      "fpsOptimised": round(P * idx / REF_INDEX, 1), "reaches35": pub,
                      "fpsAt35": (today or 0) >= TARGET_FPS, "when": when})

    def lowest(by_date, min_vram):
        out = {}
        for maker in ("NVIDIA", "AMD", "Intel"):
            ok = [c for c in cards if c["maker"] == maker and c["vram"] >= min_vram and c["reaches35"]
                  and (by_date is None or c["reaches35"] <= by_date)]
            if ok:
                c = min(ok, key=lambda c: (c["index"], c["vram"]))
                out[maker] = {"name": c["name"], "vram": c["vram"], "date": c["reaches35"]}
        return out

    card_vram_now = (lambda g: next((v for v in (6, 8, 10, 11, 12, 16, 20, 24, 32) if v >= g), 32))(need_vram_now or 12)
    today_ok = {m: {"name": c["name"], "vram": c["vram"], "date": None}
                for m in ("NVIDIA", "AMD", "Intel")
                for c in sorted([c for c in cards if c["maker"] == m and c["when"] == "now" and c["vram"] >= card_vram_now],
                                key=lambda c: c["index"])[:1]}
    tracker["hardware"] = {
        "assumptions": {"refIndex": REF_INDEX, "seriesSIndex": SERIES_S_INDEX, "consoleFps": CONSOLE_FPS,
                        "portEfficiency": PORT_EFFICIENCY, "targetFps": TARGET_FPS, "optimisedShare": OPTIMISED_SHARE,
                        "margin": MARGIN, "ceilingRefFps": round(P, 1), "bestRefFps": f0, "rate": k,
                        "reference": "RTX 4070 / Ryzen 7 7700X class (PortWatch's reference PC)"},
        "officialLaunch": OFFICIAL_LAUNCH,
        "optimised": {"date": optimised, "missed": st.get("optimised_missed", 0)},
        "gate": gate,
        "memory": {"vramNow": need_vram_now, "ramNow": need_ram_now, "cardVramNow": card_vram_now,
                   "vramOptimised": OPTIMISED_VRAM_GB, "ramOptimised": OPTIMISED_RAM_GB},
        "lowest": {
            "today": today_ok,
            "launch": lowest(OFFICIAL_LAUNCH["date"] + "T00:00:00Z", card_vram_now),
            "optimised": lowest(None, OPTIMISED_VRAM_GB),
        },
        "cpuTiers": CPU_TIERS,
        "gpus": cards,
    }
