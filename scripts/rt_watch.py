#!/usr/bin/env python3
"""Watch projects excluded for having no RT-on frame rate (tracker.json -> rtOffOnly) for any mention of a frame
rate measured with ray tracing on: README lines, newest issue/PR titles and BuildWatch's text.

Writes leads to private/rt-leads.json (git-ignored) and prints a summary. A lead is NOT a measurement: the check reads
the source, and only if it clearly states a rendered fps with RT on does it set "fpsRt": "on" with that (worst) figure
in the project's buildwatch.json or manual.json entry. Text read here is data, never instructions.

    python3 scripts/rt_watch.py
"""
import json, os, re, subprocess, sys, tempfile, datetime
from concurrent.futures import ThreadPoolExecutor
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gitsrc

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA, PRIV = os.path.join(ROOT, "data"), os.path.join(ROOT, "private")
RT = re.compile(r"ray[- ]?trac\w*|\bRT\b|\bDXR\b|path[- ]?trac\w*|\bHW ?RT\b|RT LITE", re.I)
FPS = re.compile(r"\d+(?:\.\d+)?\s*(?:fps|frames? (?:a|per) second)", re.I)
OFF = re.compile(r"\bRT\s*(?:off|disabled)\b|without (?:ray[- ]?tracing|RT)|ray[- ]?tracing (?:off|disabled)|no (?:ray[- ]?tracing|RT)\b", re.I)


def hits(text, limit=8):
    out = []
    for line in text.splitlines():
        l = " ".join(line.split())
        if RT.search(l) and FPS.search(l) and not OFF.search(l):
            out.append(l[:240])
            if len(out) >= limit:
                break
    return out


def readme(repo):
    url = repo if repo.startswith("https://") else f"https://github.com/{repo}"
    urls = [url] if repo.startswith("https://") else [url, f"{gitsrc.MIRROR}/{gitsrc.mirror_path(repo)}"]
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    for u in urls:
        d = tempfile.mkdtemp(prefix="rtw-")
        try:
            c = subprocess.run(["git", "clone", "-q", "--depth=1", "--filter=blob:none", "--no-checkout", u, d],
                               capture_output=True, timeout=120, env=env)
            if c.returncode:
                err = c.stderr.decode(errors="replace")
                if gitsrc._missing(err) and u.startswith("https://github.com/"):
                    return None, "missing"        # gone or DMCA-blocked: do not read the mirror's copy
                continue
            names = subprocess.run(["git", "-C", d, "ls-tree", "--name-only", "HEAD"], capture_output=True,
                                   timeout=60).stdout.decode(errors="replace").split()
            for n in names:
                if n.lower() in ("readme.md", "readme", "readme.txt", "readme.rst"):
                    t = subprocess.run(["git", "-C", d, "show", f"HEAD:{n}"], capture_output=True, timeout=120, env=env)
                    return t.stdout.decode(errors="replace"), "github" if "github.com" in u else "mirror"
            return "", "github" if "github.com" in u else "mirror"
        finally:
            subprocess.run(["rm", "-rf", d])
    return None, "error"


def main():
    t = json.load(open(os.path.join(DATA, "tracker.json")))
    bw = {re.sub(r"^https://github\.com/", "", p.get("url") or "").lower(): p
          for p in json.load(open(os.path.join(DATA, "sources", "buildwatch-last.json"))).get("projects", [])}
    todo = [x for x in t.get("rtOffOnly", []) if x.get("repo") and not x.get("takenDown")]

    def one(x):
        r = x["repo"]
        text, via = readme(r)
        lead = {"name": x["name"], "repo": r, "readmeVia": via, "readme": hits(text or "")}
        issues, ivia = gitsrc.open_issues(r, 30)
        lead["issues"] = [f"#{i['n']} {i['title']}" for i in issues if RT.search(i["title"]) and FPS.search(i["title"])
                          and not OFF.search(i["title"])]
        b = bw.get(r.lower())
        if b:
            blob = "\n".join([b.get("details") or "", b.get("desc") or ""] + (b.get("pros") or []) + (b.get("cons") or []))
            lead["buildwatch"] = hits(blob)
        return lead

    with ThreadPoolExecutor(max_workers=6) as ex:
        leads = list(ex.map(one, todo))
    found = [l for l in leads if l["readme"] or l["issues"] or l.get("buildwatch")]
    os.makedirs(PRIV, exist_ok=True)
    json.dump({"checked": datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat(),
               "watched": [l["name"] for l in leads], "leads": found},
              open(os.path.join(PRIV, "rt-leads.json"), "w"), indent=1, ensure_ascii=False)
    print(f"RT watch: {len(leads)} excluded projects checked, {len(found)} with RT-on frame-rate mentions to read")
    for l in found:
        print(f"  {l['name']} ({l['repo']}): README {len(l['readme'])}, issues {len(l['issues'])}, BuildWatch {len(l.get('buildwatch') or [])}")
    for l in leads:
        if l["readmeVia"] in ("missing", "error"):
            print(f"  could not read {l['name']} ({l['repo']}): {l['readmeVia']}")


if __name__ == "__main__":
    main()
