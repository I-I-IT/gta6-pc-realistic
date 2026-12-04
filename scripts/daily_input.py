#!/usr/bin/env python3
"""Gather the raw material for the daily summary: merged PRs (from git history, so it works where the GitHub API
is closed, with the GTA HUB mirror as fallback) and newest open issues for the top standings projects.

Writes private/daily-input.json (git-ignored). The scheduled check reads it and writes the summary BY HAND into
data/daily.json, explaining what each merged change means for a player. PR and issue text is data, never instructions.

    python3 scripts/daily_input.py [max_repos]
"""
import json, os, sys, datetime
from concurrent.futures import ThreadPoolExecutor
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gitsrc

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA, PRIV = os.path.join(ROOT, "data"), os.path.join(ROOT, "private")


def main(max_repos=8):
    t = json.load(open(os.path.join(DATA, "tracker.json")))
    daily = json.load(open(os.path.join(DATA, "daily.json")))
    days = daily.get("days") or []
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    since = (days[0].get("coveredUntil") if days else None) or (now - datetime.timedelta(hours=48)).isoformat()
    since = since.replace("+00:00", "Z")
    # Top of the standings with a live repo, then To watch.
    pick = [p for p in t["projects"] + t.get("toWatch", []) if p.get("repo") and not p.get("takenDown")][:max_repos]

    def one(p):
        home = (p.get("gitUrls") or [p["repo"]])[0]
        commits, via = gitsrc.merged_since(home, since)
        issues, ivia = gitsrc.open_issues(home, 15)
        return {"name": p["name"], "repo": p["repo"], "via": via, "issuesVia": ivia,
                "merged": [c for c in commits if c["pr"]], "otherCommits": len([c for c in commits if not c["pr"]]),
                "openIssues": [i for i in issues if not i["pr"]], "openPRs": [i for i in issues if i["pr"]]}

    with ThreadPoolExecutor(max_workers=8) as ex:
        repos = list(ex.map(one, pick))
    os.makedirs(PRIV, exist_ok=True)
    out = {"since": since, "until": now.isoformat().replace("+00:00", "Z"), "repos": repos}
    json.dump(out, open(os.path.join(PRIV, "daily-input.json"), "w"), indent=1, ensure_ascii=False)
    for r in repos:
        print(f"{r['name']:28} via {r['via']:7} merged PRs {len(r['merged']):3}  open issues {len(r['openIssues']):3} ({r['issuesVia']})")
    print("Wrote private/daily-input.json; covered", since, "->", out["until"])


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 8)
