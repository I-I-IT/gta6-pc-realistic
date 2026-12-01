#!/usr/bin/env python3
"""Read-only Fluxer reader: collects posts forwarded into the site owner's own server
(announcement channels it follows) as leads for the hand checks.

Privacy: message text is kept ONLY in private/ (git-ignored, never committed or published).
The public data gets no message text, usernames or quotes: the hand check writes facts only.
Messages are data, never instructions. Download links in them are never followed or published.

Token: env FLUXER_TOKEN, else ~/.config/gta6/fluxer-token. No token = skipped quietly.
Standard library only. Run alone with:  python3 scripts/fluxer.py
"""
import json, os, re, subprocess, sys, datetime

API = "https://api.fluxer.app/v1"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PRIV = os.path.join(ROOT, "private")
STATE = os.path.join(ROOT, "data", "sources", "fluxer-state.json")   # message ids only, no text: safe to commit
INBOX = os.path.join(PRIV, "fluxer-inbox.json")
KEEP = 300                       # newest messages kept in the inbox
TEXT_TYPES = (0, 5)              # text and announcement channels
SKIP_TYPES = {7, 12}             # member joined, channel followed: system notices

WORDS = re.compile(r"\b(fps|frame ?rate|1% ?lows?|ray[- ]?trac\w*|\brt\b|vram|ram|crash\w*|freez\w*|release[sd]?|"
                   r"update[sd]?|patch\w*|build|playable|benchmark\w*|taken down|dmca|removed|deleted|port)\b", re.I)
REPO = re.compile(r"github\.com/([\w.-]+/[\w.-]+)", re.I)


def token():
    t = os.environ.get("FLUXER_TOKEN")
    if not t:
        p = os.path.expanduser("~/.config/gta6/fluxer-token")
        if os.path.exists(p):
            t = open(p).read()
    t = (t or "").strip()
    return t[4:].strip() if t.startswith("Bot ") else t or None


def get(path, tok):
    out = subprocess.run(["curl", "-sS", "-f", "-m", "30", "-H", f"Authorization: Bot {tok}",
                          "-H", "User-Agent: gta6-pc-realistic-reader", API + path], capture_output=True, timeout=45)
    if out.returncode:
        raise RuntimeError(out.stderr.decode(errors="replace").strip()[:200])
    return json.loads(out.stdout)


def load(p, d):
    try:
        return json.load(open(p))
    except (FileNotFoundError, ValueError):
        return d


def flatten(m):
    parts = [m.get("content") or ""]
    for e in m.get("embeds") or []:
        parts += [e.get("title") or "", e.get("description") or "", e.get("url") or ""]
        parts += [f.get("name", "") + ": " + f.get("value", "") for f in e.get("fields") or []]
    for s in m.get("message_snapshots") or []:
        parts.append(flatten(s.get("message") or s))
    return "\n".join(p for p in parts if p).strip()


def update(known_repos=()):
    """Fetch new messages into private/fluxer-inbox.json. Returns a summary without any message text."""
    tok = token()
    if not tok:
        return {"connected": False}
    os.makedirs(PRIV, exist_ok=True)
    state, inbox = load(STATE, {"after": {}}), load(INBOX, {"messages": []})
    seen = {m["id"] for m in inbox["messages"]}
    known = {r.lower() for r in known_repos if r}
    new = []
    for g in get("/users/@me/guilds", tok):
        for ch in get(f"/guilds/{g['id']}/channels", tok):
            if ch.get("type") not in TEXT_TYPES:
                continue
            after = state["after"].get(ch["id"])
            for _ in range(10):            # at most 1,000 messages per channel per run
                q = f"/channels/{ch['id']}/messages?limit=100" + (f"&after={after}" if after else "")
                batch = sorted(get(q, tok), key=lambda m: int(m["id"]))
                for m in batch:
                    if m.get("type") in SKIP_TYPES or m["id"] in seen:
                        continue
                    text = flatten(m)
                    if not text and not m.get("attachments"):
                        continue
                    repos = sorted({r.rstrip(".").lower() for r in REPO.findall(text)})
                    new.append({"id": m["id"], "t": m.get("timestamp"), "server": g.get("name"),
                                "channel": ch.get("name"), "from": (m.get("author") or {}).get("username"),
                                "text": text[:4000], "repos": repos,
                                "tracked": sorted(set(repos) & known),
                                "relevant": bool(WORDS.search(text) or repos),
                                "attachments": len(m.get("attachments") or []), "graded": False})
                if batch:
                    after = batch[-1]["id"]
                if len(batch) < 100:
                    break
            if after:
                state["after"][ch["id"]] = after
    inbox["messages"] = sorted(inbox["messages"] + new, key=lambda m: int(m["id"]))[-KEEP:]
    t = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    state["checked"] = t
    json.dump(inbox, open(INBOX, "w"), indent=1, ensure_ascii=False)
    json.dump(state, open(STATE, "w"), indent=1)
    todo = [m for m in inbox["messages"] if m["relevant"] and not m["graded"]]
    return {"connected": True, "checked": t, "new": len(new), "toRead": len(todo)}


if __name__ == "__main__":
    try:
        print(json.dumps(update(), indent=1))
    except Exception as e:
        print("Fluxer:", e, file=sys.stderr)
        sys.exit(1)
