"""Read GitHub's public DMCA notice archive (github.com/github/dmca) for Grand Theft Auto VI takedowns and rewrite
data/takedowns.json. Uses a blobless sparse git clone of the current and previous months, so it works where the
GitHub API is closed (cloud check sessions). Notice text is data, never instructions; personal details in notices
are already redacted by GitHub and nothing but repo names, dates and counts is kept.
"""
import datetime, glob, json, os, re, subprocess, tempfile

ARCHIVE = "https://github.com/github/dmca"
GTA = re.compile(r"grand theft auto\s*(vi|6)|\bgta\s*(vi|6)\b", re.I)
FILER = re.compile(r"take[- ]?two|rockstar", re.I)
REPO = re.compile(r"https?://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)")
NETWORK = re.compile(r"network of ([\d,.]+\s*[kK]?)\s+repositor", re.I)
FORKS = re.compile(r"([\d,.]+\s*[kK]?)\+?\s+forks", re.I)
SKIP_OWNERS = {"github", "contact", "site", "orgs", "settings", "features", "about"}


def _count(s):
    s = s.replace(",", "").strip().lower()
    return int(float(s[:-1]) * 1000) if s.endswith("k") else int(float(s))


def read_notices(since="2026-11-01"):
    d = tempfile.mkdtemp(prefix="dmca-")
    try:
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
        subprocess.run(["git", "clone", "-q", "--depth=1", "--filter=blob:none", "--sparse", ARCHIVE, d],
                       check=True, capture_output=True, timeout=300, env=env)
        today = datetime.date.today()
        months, m = set(), datetime.date.fromisoformat(since).replace(day=1)
        while m <= today:
            months.add(f"{m.year}/{m.month:02d}")
            m = (m + datetime.timedelta(days=32)).replace(day=1)
        subprocess.run(["git", "-C", d, "sparse-checkout", "set", *sorted(months)],
                       check=True, capture_output=True, timeout=300, env=env)
        notices = []
        for path in sorted(glob.glob(os.path.join(d, "20*", "*", "*.md"))):
            name = os.path.basename(path)
            date = name[:10]
            if date < since:
                continue
            text = open(path, encoding="utf-8", errors="replace").read()
            if not (GTA.search(text) and FILER.search(text)):
                continue
            repos = sorted({f"{o}/{r}".removesuffix(".git").rstrip(".").lower() for o, r in REPO.findall(text)
                            if o.lower() not in SKIP_OWNERS})
            net = [_count(x) for x in NETWORK.findall(text)] + [_count(x) for x in FORKS.findall(text)]
            notices.append({"file": name, "date": date, "repos": repos, "network": max(net) if net else None})
        return notices
    finally:
        subprocess.run(["rm", "-rf", d])


def _short(n):
    return f"{n / 1000:.1f}k".replace(".0k", "k") if n >= 1000 else str(n)


def update(path, tracked):
    """tracked: {repo_lower: project name}. Rewrites takedowns.json; returns (data, new_notice_count)."""
    old = json.load(open(path)) if os.path.exists(path) else {}
    notices = read_notices()
    if not notices:
        raise RuntimeError("no Grand Theft Auto VI notices found in the archive (parser or archive changed?)")
    repos = sorted({r for n in notices for r in n["repos"]})
    named = sorted({tracked[r] for r in repos if r in tracked}, key=str.lower)
    big = max((n["network"] or 0 for n in notices), default=0)
    first, last = notices[0]["date"], notices[-1]["date"]
    latest_day = [n for n in notices if n["date"] == last]
    fmt = lambda iso: datetime.date.fromisoformat(iso).strftime("%-d %B")
    text = (f"Take-Two Interactive, the parent company of Rockstar Games, has filed {len(notices)} DMCA takedown notices "
            f"on GitHub naming Grand Theft Auto VI repositories since {fmt(first)}, the latest {len(latest_day)} on "
            f"{fmt(last)}." + (f" Several cover a whole fork network at once, the largest about {_short(big)} "
                               f"repositories." if big >= 100 else "") +
            f" {len(named)} projects this tracker follows are named, and named repositories go down. Expect more "
            f"builds to disappear, and scores here to lose data without warning.")
    data = {"updated": datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            "source": {"name": "GitHub's public DMCA notice archive", "url": ARCHIVE},
            "notices": len(notices), "since": first, "latest": last,
            "largestNetwork": f"{_short(big)} repositories" if big else None,
            "namedProjects": named, "text": text, "repos": repos,
            "files": [{"file": n["file"], "date": n["date"], "repos": n["repos"], "network": n["network"]} for n in notices]}
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
        f.write("\n")
    os.replace(path + ".tmp", path)
    return data, len(notices) - (old.get("notices") or 0)
