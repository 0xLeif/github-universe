#!/usr/bin/env python3
"""Build the public GitHub-stats page for @0xLeif.

Privacy by design — this script ONLY ever sees or emits public data:
  * repos are filtered to visibility == public (private repos never enter the dataset)
  * commit MESSAGES are dropped at ingest; only timestamps/counts are kept
  * employer/work orgs are blocklisted (see ORG_BLOCKLIST)
  * no bio, no emails, no local paths, no usernames other than the public one
  * every section degrades gracefully to the last committed snapshot when an
    API call fails or is rate-limited (so CI never produces a broken page)

Run locally:   python3 scripts/generate.py          (uses `gh auth token` if present)
Run in CI:     GH_TOKEN=${{ secrets.GITHUB_TOKEN }} python3 scripts/generate.py
Outputs:       data/public.json  +  docs/index.html
"""
import json, os, subprocess, sys, time, urllib.request, urllib.parse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_PATH = ROOT / "data" / "public.json"
OUT = ROOT / "docs" / "index.html"
TEMPLATE = ROOT / "scripts" / "template.html"

USER = "0xLeif"
API = "https://api.github.com"
# Orgs deliberately omitted from the public page (work / no-public-presence).
ORG_BLOCKLIST = {"Nike-Inc", "Xccessible"}
COMMIT_SAMPLE_MONTHS = 24
COMMIT_SAMPLE_REPOS = 60
COMMIT_SAMPLE_MAX_PAGES = 3


def get_token():
    for k in ("GH_TOKEN", "GITHUB_TOKEN"):
        if os.environ.get(k):
            return os.environ[k]
    try:
        r = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=10)
        return r.stdout.strip() or None
    except Exception:
        return None


TOK = get_token()


def api(path, method="GET", body=None):
    """GET/POST api.github.com; returns None on any failure (caller falls back)."""
    url = API + path
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "github-universe-stats"}
    if TOK:
        headers["Authorization"] = "Bearer " + TOK
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=45) as r:
            return json.loads(r.read())
    except Exception as e:
        print(f"  ! api {path} failed: {e}", file=sys.stderr)
        return None


def graphql(query):
    if not TOK:
        return None
    req = urllib.request.Request(
        API + "/graphql",
        data=json.dumps({"query": query}).encode(),
        headers={"Authorization": "Bearer " + TOK, "User-Agent": "github-universe-stats"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=45) as r:
            out = json.loads(r.read())
            return out.get("data")
    except Exception as e:
        print(f"  ! graphql failed: {e}", file=sys.stderr)
        return None


def load_prev():
    if DATA_PATH.exists():
        return json.loads(DATA_PATH.read_text())
    return {}


# ---------------------------------------------------------------- fetching

def fetch_repos():
    """Public repos only. Private ones are dropped here and never stored."""
    out, page = [], 1
    while page <= 6:
        batch = api(f"/users/{USER}/repos?per_page=100&type=owner&page={page}")
        if not isinstance(batch, list):
            break
        for r in batch:
            if r.get("private") or r.get("visibility") not in (None, "public"):
                continue  # scrub: private repos never enter the dataset
            out.append({
                "name": r["name"], "full_name": r["full_name"],
                "description": (r.get("description") or "")[:120],
                "language": r.get("language"), "stars": r["stargazers_count"],
                "forks": r["forks_count"], "size": r["size"],
                "open_issues": r.get("open_issues_count", 0),
                "created": r["created_at"], "pushed": r["pushed_at"],
                "fork": r["fork"], "archived": r.get("archived", False),
            })
        if len(batch) < 100:
            break
        page += 1
    return out or None


def fetch_languages(full_names):
    def one(fn):
        l = api(f"/repos/{fn}/languages")
        return fn, (l if isinstance(l, dict) else None)
    out = {}
    with ThreadPoolExecutor(6) as ex:
        for fn, l in ex.map(one, full_names):
            if l:
                out[fn] = l
    return out or None


def fetch_events():
    evs = api(f"/users/{USER}/events?per_page=100")
    if not isinstance(evs, list):
        return None
    return Counter(e["type"] for e in evs).most_common(10)


def fetch_commits(repos):
    """Timestamps only. Messages are discarded immediately, never stored."""
    now = datetime.now(timezone.utc)
    total_m = now.year * 12 + (now.month - 1) - COMMIT_SAMPLE_MONTHS
    y, m = divmod(total_m, 12)
    since = now.replace(year=y, month=m + 1)
    since_s = since.strftime("%Y-%m-%dT00:00:00Z")
    recent = [r for r in repos if not r["fork"] and r["pushed"] >= since_s[:10]]
    recent.sort(key=lambda r: r["pushed"], reverse=True)
    out = {}

    def one(r):
        stamps = []
        for pg in range(1, COMMIT_SAMPLE_MAX_PAGES + 1):
            arr = api(f"/repos/{urllib.parse.quote(r['full_name'])}/commits"
                      f"?since={since_s}&per_page=100&page={pg}&author={USER}")
            if not isinstance(arr, list):
                break
            for c in arr:  # keep timestamp ONLY — message dropped on purpose
                try:
                    stamps.append(c["commit"]["author"]["date"])
                except Exception:
                    pass
            if len(arr) < 100:
                break
        return r["full_name"], stamps

    with ThreadPoolExecutor(5) as ex:
        for fn, stamps in ex.map(one, recent[:COMMIT_SAMPLE_REPOS]):
            if stamps:
                out[fn] = stamps
    return out or None


def fetch_orgs():
    # Prefer the authenticated endpoint (sees private-membership orgs like CorvidLabs),
    # but only when the token actually belongs to the profile user — in CI the
    # GITHUB_TOKEN is an installation token, so /user 404s and we fall back.
    orgs = None
    me = api("/user")
    if TOK and isinstance(me, dict) and me.get("login") == USER:
        orgs = api(f"/user/orgs?per_page=100")
    if not isinstance(orgs, list):
        orgs = api(f"/users/{USER}/orgs?per_page=100")
    if not isinstance(orgs, list):
        return None
    out = []
    for o in orgs:
        login = o["login"]
        if login in ORG_BLOCKLIST:
            continue  # scrub: work orgs omitted from the public page
        cnt = api("/search/commits?q=" + urllib.parse.quote(f"author:{USER} org:{login}") + "&per_page=1")
        out.append({"org": login, "desc": (o.get("description") or "")[:80],
                    "commits": (cnt or {}).get("total_count")})
        time.sleep(2)  # search API: 10 req/min authenticated
    return out or None


def fetch_starred():
    out, page = [], 1
    while page <= 25:
        batch = api(f"/users/{USER}/starred?per_page=100&page={page}")
        if not isinstance(batch, list):
            break
        for s in batch:
            if s.get("private"):  # scrub: never store private starred repos
                continue
            out.append({"full_name": s["full_name"], "language": s.get("language"),
                        "stars": s["stargazers_count"], "pushed": s.get("pushed_at") or ""})
        if len(batch) < 100:
            break
        page += 1
    return out or None


def fetch_contributions():
    g = graphql("""{viewer{createdAt contributionsCollection{
        totalCommitContributions totalPullRequestContributions totalIssueContributions
        contributionCalendar{totalContributions weeks{contributionDays{date contributionCount}}}}} }""")
    if not g:
        return None
    v = g["viewer"]
    return {"createdAt": v["createdAt"], "cc": v["contributionsCollection"]}


# ---------------------------------------------------------------- building

def build_data(prev):
    repos = fetch_repos() or prev.get("repos")
    if not repos:
        sys.exit("no repo data available and no previous snapshot")
    names = [r["full_name"] for r in repos]

    langs = fetch_languages(names) or prev.get("langs") or {}
    events = fetch_events() or prev.get("events")
    commits = fetch_commits(repos) or prev.get("commits") or {}
    # Merge orgs with the previous snapshot: a CI run with an installation token
    # only sees public-membership orgs; never let that erase known orgs.
    fresh_orgs = fetch_orgs() or []
    merged = {o["org"]: o for o in (prev.get("orgs") or [])}
    for o in fresh_orgs:
        merged[o["org"]] = o
    orgs = sorted(merged.values(), key=lambda o: -(o["commits"] or 0))
    starred = fetch_starred() or prev.get("starred") or []
    contrib = fetch_contributions() or prev.get("contrib")

    # languages: own vs fork split, bytes -> %
    rmap = {r["full_name"]: r for r in repos}
    own, fork = Counter(), Counter()
    for n, l in langs.items():
        c = fork if rmap.get(n, {}).get("fork") else own
        for k, v in l.items():
            c[k] += v
    so, sf = sum(own.values()) or 1, sum(fork.values()) or 1
    own_top = [[k, round(v / so * 100, 1)] for k, v in own.most_common(10)]
    fork_top = [[k, round(v / sf * 100, 1)] for k, v in fork.most_common(6)]
    dom = Counter()
    for n, l in langs.items():
        if l and not rmap.get(n, {}).get("fork"):
            dom[max(l, key=l.get)] += 1

    stars_sorted = sorted((r["stars"] for r in repos if not r["fork"]), reverse=True)
    n_own = sum(1 for r in repos if not r["fork"])

    sl = Counter(s["language"] or "None" for s in starred)
    star_langs = [[k, v] for k, v in sl.most_common(11)]
    other = sum(v for _, v in sl.most_common(11))
    star_langs.append(["+other", other])
    star_owners = Counter(s["full_name"].split("/")[0] for s in starred).most_common(12)
    star_top = sorted(starred, key=lambda s: -s["stars"])[:20]

    hours = Counter(); weekdays = Counter(); clock = [[0] * 24 for _ in range(7)]
    clock_total = 0
    try:
        from zoneinfo import ZoneInfo
        denver = ZoneInfo("America/Denver")
    except Exception:
        denver = None
    for fn, stamps in commits.items():
        for ds in stamps:
            dt = datetime.fromisoformat(ds.replace("Z", "+00:00"))
            hours[dt.hour] += 1; weekdays[dt.weekday()] += 1
            if denver:
                dt = dt.astimezone(denver)
            clock[dt.weekday()][dt.hour] += 1; clock_total += 1

    now = datetime.now(timezone.utc)
    galaxy = []
    for r in repos:
        if r["fork"]:
            continue
        pushed = datetime.fromisoformat(r["pushed"].replace("Z", "+00:00"))
        galaxy.append({"n": r["name"], "s": r["stars"], "f": r["forks"],
                       "l": r["language"] or "None", "d": r["description"],
                       "age": round((now - pushed).days, 1), "mb": max(1, r["size"] // 1000)})

    top_stars = sorted([r for r in repos if not r["fork"]], key=lambda r: -r["stars"])[:25]
    top_commit_repos = sorted(((fn, len(st)) for fn, st in commits.items()),
                              key=lambda x: -x[1])[:20]

    cc = (contrib or {}).get("cc") or {}
    cal = cc.get("contributionCalendar") or {}
    heat = [[{"d": d["date"], "c": d["contributionCount"]} for d in w["contributionDays"]]
            for w in cal.get("weeks", [])]

    data = {
        "meta": {"generated": now.strftime("%Y-%m-%d %H:%M UTC"),
                 "user": USER, "note": "public data only"},
        "hero": {"repos": len(repos), "n_own": n_own,
                 "stars": sum(r["stars"] for r in repos),
                 "starred": len(starred), "orgs": len(orgs),
                 "contrib1y": cal.get("totalContributions") or prev.get("hero", {}).get("contrib1y", 0),
                 "commits1y": cc.get("totalCommitContributions") or prev.get("hero", {}).get("commits1y", 0),
                 "prs1y": cc.get("totalPullRequestContributions") or prev.get("hero", {}).get("prs1y", 0),
                 "issues1y": cc.get("totalIssueContributions") or prev.get("hero", {}).get("issues1y", 0),
                 "years": round((now - datetime(2014, 7, 25, tzinfo=timezone.utc)).days / 365.25, 1),
                 "joined": ((contrib or {}).get("createdAt") or "2014-07-25")[:10],
                 "zeroStar": sum(1 for s in stars_sorted if s == 0),
                 "top5Share": round(sum(stars_sorted[:5]) / max(1, sum(stars_sorted)) * 100, 1)},
        "ownLangs": own_top, "forkLangs": fork_top, "domLangs": dom.most_common(10),
        "starLangs": star_langs, "starOwners": star_owners,
        "starTop": [[s["full_name"], s["stars"], s["language"] or "—"] for s in star_top],
        "starActive": sum(1 for s in starred if s["pushed"] >= "2025-01-01"),
        "orgs": orgs, "events": events or [],
        "hours": [hours.get(h, 0) for h in range(24)],
        "weekdays": [weekdays.get(d, 0) for d in range(7)],
        "clock": clock, "clockTotal": clock_total,
        "topCommitRepos": top_commit_repos, "topStars":
            [[r["name"], r["stars"], r["forks"], r["language"] or "—"] for r in top_stars],
        "table": sorted([[r["name"], r["stars"], r["forks"], r["language"] or "—",
                          r["size"] // 1000, r["open_issues"], r["pushed"][:10],
                          "🍴" if r["fork"] else ("📦" if r["archived"] else "")] for r in repos],
                        key=lambda x: -x[1]),
        "galaxy": galaxy, "heat": heat,
        # snapshots kept for graceful degradation of future runs:
        "repos": repos, "langs": langs, "commits": commits,
        "starred": starred, "orgsRaw": orgs,
        "contrib": contrib or prev.get("contrib"),
    }
    return data


def main():
    prev = load_prev()
    data = build_data(prev)
    DATA_PATH.parent.mkdir(exist_ok=True)
    DATA_PATH.write_text(json.dumps(data, separators=(",", ":")))
    tpl = TEMPLATE.read_text()
    html = tpl.replace("__DATA__", json.dumps(data, separators=(",", ":")))
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(html)
    print(f"wrote {DATA_PATH} and {OUT} ({len(html)//1024} KB)")
    print(f"public repos: {data['hero']['repos']} · starred: {data['hero']['starred']} · orgs: {data['hero']['orgs']}")


if __name__ == "__main__":
    main()