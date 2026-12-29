#!/usr/bin/env python3
"""
Daily lines chart for the profile README.

Counting rules (constants below):
  * every non-fork repo owned by USER is cloned (bare, all branches) and read
    with git log --branches --no-merges --numstat --since-as-filter;
  * only commits whose author is in COUNT_AUTHORS count ("you" = AUTHOR_NAMES /
    AUTHOR_EMAIL_PARTS, "claude" = commits authored by Claude);
  * a change is counted once: the same commit on many branches and rebased,
    cherry-picked or copied commits (same author time + subject, or the same
    set of files with the same line counts) count once, also across repos;
  * merge commits and root commits (a repo's first commit = an import) are
    not counted;
  * generated / vendored files are never counted (lockfiles, build output,
    codegen, node_modules, ...);
  * COUNT_KINDS chooses which kinds of files count (code, docs, data, other);
  * COUNT_DELETIONS: False = added lines only, True = added + deleted;
  * the day is the AUTHOR date in America/Vancouver time.

Modes (env):
  default          re-scan the last DAYS days; a stored day is never lowered
  FULL_REBUILD=1   re-scan the whole history and REPLACE the cache
  REPORT_ONLY=1    scan the current year, print a breakdown, write nothing
  * commits that add more than MAX_COMMIT_LINES counted lines are bulk
    operations (copied/moved code) and are not counted;

The Actions log of this public repo is public, so the script prints no
commit messages, file paths, e-mails or names of private repos.
"""

import os
import re
import sys
import json
import time
import base64
import shutil
import hashlib
import tempfile
import subprocess
import urllib.request
import urllib.error
from datetime import datetime, timedelta
from math import sqrt
from pathlib import Path
from zoneinfo import ZoneInfo
from collections import defaultdict, Counter

TOKEN = os.environ.get("GH_TOKEN", "")
USER = "GaponovAlexey"
DAYS = 7                       # re-scan window in normal mode
FULL = os.environ.get("FULL_REBUILD", "").lower() in ("1", "true", "yes")
REPORT = os.environ.get("REPORT_ONLY", "").lower() in ("1", "true", "yes")
TZ = ZoneInfo("America/Vancouver")

# ── what counts ──
COUNT_AUTHORS = {"you", "claude"}                # you + commits written by Claude
COUNT_KINDS = {"code"}                           # file kinds that count
COUNT_DELETIONS = False                          # False = only added lines
MAX_COMMIT_LINES = 5000                          # bigger commits = bulk copy/move, not counted
SKIP_ROOT_COMMITS = True                         # first commit of a repo = import
CONTENT_DEDUP_MIN = 20                           # same-diff copies of >= N lines count once

AUTHOR_NAMES = {"gaponovalexey", "alexey", "alexey gaponov", "gaponov alexey", "kekelberi"}
AUTHOR_EMAIL_PARTS = ("gaponovalexey", "alexei.gaponov")

SKIP_MESSAGES = [
    "update daily lines stats", "update stats", "update readme",
    "auto update", "ci: update", "github actions",
]

CODE_EXT = {
    "rs", "ts", "tsx", "js", "jsx", "mjs", "cjs", "dart", "py", "go", "swift", "kt",
    "kts", "java", "c", "h", "cc", "cpp", "hpp", "cs", "rb", "php", "vue", "svelte",
    "astro", "css", "scss", "sass", "less", "html", "htm", "sql", "sh", "bash", "zsh",
    "fish", "ps1", "wgsl", "glsl", "hlsl", "metal", "proto", "graphql", "gql", "lua",
    "zig", "ex", "exs", "erl", "hs", "ml", "scala", "clj", "r", "m", "mm", "gradle",
    "cmake", "nix", "tf", "hcl", "dockerfile", "makefile", "just", "ipynb",
}
DOC_EXT = {"md", "mdx", "txt", "rst", "adoc", "org"}
DATA_EXT = {
    "json", "jsonc", "json5", "jsonl", "yaml", "yml", "toml", "xml", "csv", "tsv",
    "svg", "ini", "cfg", "conf", "env", "plist", "arb", "po", "properties", "lock",
}
CODE_NAMES = {"dockerfile", "makefile", "justfile", "rakefile", "gemfile", "procfile"}

LOCKFILES = {
    "cargo.lock", "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lockb",
    "bun.lock", "pubspec.lock", "podfile.lock", "composer.lock", "poetry.lock",
    "gemfile.lock", "flake.lock", "go.sum", "package.resolved", "packages.lock.json",
    "uv.lock", "pipfile.lock", "deno.lock", "npm-shrinkwrap.json",
}
GEN_SUFFIXES = (
    ".min.js", ".min.css", ".map", ".g.dart", ".freezed.dart", ".gr.dart",
    ".mocks.dart", ".config.dart", ".pb.go", ".pb.dart", ".pbjson.dart",
    ".pbenum.dart", ".pbserver.dart", ".pb.rs", "_pb2.py", ".snap", ".d.ts.map",
    ".bundle.js", ".chunk.js",
)
GEN_DIRS = {
    "node_modules", "dist", "build", "target", "vendor", ".sqlx", ".dart_tool",
    "pods", ".next", ".nuxt", ".svelte-kit", ".expo", "coverage", "generated",
    "__generated__", "__snapshots__", ".turbo", ".vercel", "bower_components",
    ".gradle", "deriveddata", "pkg",
}

CACHE_PATH = "img/daily_lines_cache.json"
CLONE_TIMEOUT = 1800
LOG_TIMEOUT = 2400


# ───────────────────────── GitHub API (repo list only) ─────────────────────────

def api(url):
    headers = {"Accept": "application/vnd.github+json"}
    if TOKEN:
        headers["Authorization"] = f"token {TOKEN}"
    req = urllib.request.Request(url, headers=headers)
    last = None
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}"
            if e.code in (403, 429, 500, 502, 503):
                time.sleep(20 * (attempt + 1))
                continue
            break
        except Exception as ex:                      # network hiccup
            last = str(ex)
            time.sleep(5)
    raise RuntimeError(f"GitHub API failed: {last}")


def get_repos():
    """All non-fork repos owned by USER (paginated)."""
    repos, page = [], 1
    while True:
        if TOKEN:
            url = ("https://api.github.com/user/repos?affiliation=owner"
                   f"&sort=pushed&direction=desc&per_page=100&page={page}")
        else:
            url = (f"https://api.github.com/users/{USER}/repos?type=owner"
                   f"&sort=pushed&direction=desc&per_page=100&page={page}")
        data = api(url)
        if not isinstance(data, list) or not data:
            break
        repos += [r for r in data
                  if not r.get("fork") and r["owner"]["login"].lower() == USER.lower()]
        if len(data) < 100:
            break
        page += 1
    return repos


# ───────────────────────────── classification ─────────────────────────────

def is_mine(name, email):
    if name.strip().lower() in AUTHOR_NAMES:
        return True
    e = email.lower()
    return any(part in e for part in AUTHOR_EMAIL_PARTS)


def author_kind(name, email):
    if is_mine(name, email):
        return "you"
    n, e = name.lower(), email.lower()
    if "claude" in n or e.endswith("@anthropic.com"):
        return "claude"
    if "[bot]" in n or "bot@" in e or "deploy" in n or "deploy@" in e:
        return "bot"
    return "other"


def skip_msg(msg):
    m = (msg or "").lower()
    return any(s in m for s in SKIP_MESSAGES)


def new_path(path):
    """numstat shows renames as 'a/{old => new}/b' or 'old => new'."""
    if "=>" not in path:
        return path
    if "{" in path and "}" in path:
        pre, rest = path.split("{", 1)
        mid, post = rest.split("}", 1)
        new = mid.split("=>")[-1].strip()
        return (pre + new + post).replace("//", "/")
    return path.split("=>")[-1].strip()


def file_kind(path):
    """code / docs / data / other / generated"""
    p = new_path(path).strip('"').lower()
    parts = p.split("/")
    base = parts[-1]
    if base in LOCKFILES or base.endswith(GEN_SUFFIXES):
        return "generated"
    if any(d in GEN_DIRS for d in parts[:-1]):
        return "generated"
    if base in CODE_NAMES:
        return "code"
    ext = base.rsplit(".", 1)[-1] if "." in base else ""
    if ext in CODE_EXT:
        return "code"
    if ext in DOC_EXT:
        return "docs"
    if ext in DATA_EXT:
        return "data"
    return "other"


def local_date(ts):
    return datetime.fromtimestamp(int(ts), TZ).strftime("%Y-%m-%d")


# ───────────────────────────── git scanning ─────────────────────────────

def run_git(args, cwd=None, timeout=600):
    p = subprocess.run(["git"] + args, cwd=cwd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout,
                       env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    if p.returncode != 0:
        raise RuntimeError(f"git {args[0] if args[0] != '-c' else args[2]} failed: "
                           f"{p.stderr.strip()[:300]}")
    return p.stdout


def clone(full_name, dest):
    url = f"https://github.com/{full_name}.git"
    args = []
    if TOKEN:
        basic = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
        args += ["-c", f"http.extraheader=AUTHORIZATION: basic {basic}"]
    args += ["clone", "--bare", "--no-tags", "--quiet", url, dest]
    run_git(args, timeout=CLONE_TIMEOUT)


def read_commits(path, since):
    """Yield commits: (parents, email, name, ts, subject, [(adds, dels, path)])."""
    out = run_git(
        ["-c", "core.quotepath=off", "log", "--branches", "--no-merges", "-M",
         f"--since-as-filter={since}",
         "--format=@@%H%x09%P%x09%ae%x09%an%x09%at%x09%s", "--numstat"],
        cwd=path, timeout=LOG_TIMEOUT,
    )
    cur = None
    for line in out.splitlines():
        if line.startswith("@@"):
            if cur:
                yield cur
            parts = (line[2:].split("\t", 5) + [""] * 6)[:6]
            _sha, parents, email, name, ts, subj = parts
            cur = (len(parents.split()), email, name, ts, subj, [])
        elif cur and line.strip():
            cols = line.split("\t", 2)
            if len(cols) == 3 and cols[0] != "-" and cols[1] != "-":
                try:
                    cur[5].append((int(cols[0]), int(cols[1]), cols[2]))
                except ValueError:
                    pass
    if cur:
        yield cur


class Scan:
    """Walks repos and keeps both the chart values and a breakdown report."""

    def __init__(self, start_date):
        self.start = start_date
        self.since = (datetime.strptime(start_date, "%Y-%m-%d")
                      - timedelta(days=30)).strftime("%Y-%m-%d")   # committer-date margin
        self.days = defaultdict(int)                 # chart value per day
        self.rep = defaultdict(Counter)              # month -> counters
        self.seen_meta = set()
        self.seen_diff = set()
        self.authors = Counter()

    def value(self, files):
        v = 0
        for a, d, kind in files:
            if kind in COUNT_KINDS:
                v += a + (d if COUNT_DELETIONS else 0)
        return v

    def add_repo(self, path):
        n_commits = n_lines = 0
        for parents, email, name, ts, subj, files in read_commits(path, self.since):
            day = local_date(ts)
            if day < self.start:
                continue
            month = day[:7]
            R = self.rep[month]
            ak = author_kind(name, email)
            self.authors[(ak, name)] += 1
            if skip_msg(subj):
                R["skipped_msg_commits"] += 1
                continue
            kinded = [(a, d, file_kind(p)) for a, d, p in files]
            raw = sum(a + d for a, d, _ in kinded)
            old_rule = sum(a + d for a, d, p in files
                           if new_path(p).rsplit("/", 1)[-1].lower() not in LOCKFILES)

            meta = (email.lower(), ts, subj)
            if meta in self.seen_meta:               # same commit on another branch
                continue
            self.seen_meta.add(meta)
            if ak == "you":
                R["old_rule"] += old_rule            # what the previous version counted

            if raw >= CONTENT_DEDUP_MIN:
                fp = hashlib.sha1("\n".join(sorted(
                    f"{a}\t{d}\t{new_path(p)}" for a, d, p in files)).encode()).hexdigest()
                if fp in self.seen_diff:             # copy with a new author date
                    R[f"{ak}:copies"] += raw
                    continue
                self.seen_diff.add(fp)

            if parents == 0 and SKIP_ROOT_COMMITS:   # repo import
                R[f"{ak}:root_import"] += raw
                continue

            R[f"{ak}:commits"] += 1
            for a, d, k in kinded:
                R[f"{ak}:{k}:add"] += a
                R[f"{ak}:{k}:del"] += d
            if raw >= 10000:
                R[f"{ak}:huge_commits"] += 1
                R[f"{ak}:huge_lines"] += raw

            if ak in COUNT_AUTHORS:
                v = self.value(kinded)
                if v > MAX_COMMIT_LINES:
                    R["bulk_skipped_commits"] += 1
                    R["bulk_skipped_lines"] += v
                    continue
                if v:
                    self.days[day] += v
                    n_lines += v
                n_commits += 1
        return n_commits, n_lines


def collect(repos, start_date):
    scan = Scan(start_date)
    tmp = tempfile.mkdtemp(prefix="dl_")
    try:
        for i, repo in enumerate(repos, 1):
            label = repo["full_name"] if not repo.get("private") else f"private repo #{i}"
            dest = os.path.join(tmp, f"r{i}.git")
            t0 = time.time()
            clone(repo["full_name"], dest)
            t1 = time.time()
            c, l = scan.add_repo(dest)
            if c or time.time() - t0 > 20:
                print(f"→ {label}: clone {t1 - t0:.0f}s, log {time.time() - t1:.0f}s, "
                      f"{c} commits, {l:,} lines", flush=True)
            shutil.rmtree(dest, ignore_errors=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("Commits by author kind (names only):")
    for (ak, name), n in scan.authors.most_common(15):
        print(f"   {n:6d}  {ak:6s}  {name}")
    return scan


def k(n):
    return f"{n / 1000:,.0f}k" if n >= 10000 else f"{n:,}"


def print_report(scan):
    print("\n=== BREAKDOWN BY MONTH (lines; a = added, d = deleted) ===")
    hdr = ("month    old_rule | you: code a/d      docs a/d        data a/d        other a/d"
           "      | generated  copies  imports huge(n) | claude code a/d")
    print(hdr)
    tot = Counter()
    for m in sorted(scan.rep):
        R = scan.rep[m]
        tot.update(R)
        def ad(who, kind):
            return f"{k(R[f'{who}:{kind}:add'])}/{k(R[f'{who}:{kind}:del'])}"
        gen = R["you:generated:add"] + R["you:generated:del"]
        print(f"{m}  {k(R['old_rule']):>8} | {ad('you','code'):>14}  {ad('you','docs'):>14}  "
              f"{ad('you','data'):>14}  {ad('you','other'):>14} | {k(gen):>9} "
              f"{k(R['you:copies']):>7} {k(R['you:root_import']):>8} "
              f"{R['you:huge_commits']:>4} | {ad('claude','code'):>14}")
    print("\n=== YEAR TOTALS (you) ===")
    for kind in ("code", "docs", "data", "other", "generated"):
        print(f"   {kind:9s} +{tot[f'you:{kind}:add']:>11,}  -{tot[f'you:{kind}:del']:>11,}")
    print(f"   copies (counted once elsewhere): {tot['you:copies']:,}")
    print(f"   root imports: {tot['you:root_import']:,}")
    print(f"   commits >= 10k lines: {tot['you:huge_commits']} ({tot['you:huge_lines']:,} lines)")
    print(f"   commits counted: {tot['you:commits']:,}")
    print(f"   previous rule total: {tot['old_rule']:,}")
    print("=== YEAR TOTALS (claude) ===")
    for kind in ("code", "docs", "data", "other", "generated"):
        print(f"   {kind:9s} +{tot[f'claude:{kind}:add']:>11,}  -{tot[f'claude:{kind}:del']:>11,}")
    print(f"   commits: {tot['claude:commits']:,}")

    print("\n=== CANDIDATE CHART RULES, per month (you) ===")
    rules = {
        "all a+d":   ({"code", "docs", "data", "other"}, True),
        "code a+d":  ({"code"}, True),
        "code a":    ({"code"}, False),
        "code+docs a": ({"code", "docs"}, False),
    }
    print("month    " + "  ".join(f"{r:>12}" for r in rules))
    for m in sorted(scan.rep):
        R = scan.rep[m]
        row = []
        for kinds, dels in rules.values():
            v = sum(R[f"you:{x}:add"] + (R[f"you:{x}:del"] if dels else 0) for x in kinds)
            row.append(f"{k(v):>12}")
        print(f"{m}  " + "  ".join(row))


# ───────────────────────────── SVG / README ─────────────────────────────

CALENDAR_QUERY = """
query Calendar($login: String!, $from: DateTime!, $to: DateTime!, $prs: String!) {
  search(query: $prs, type: ISSUE, first: 1) { issueCount }
  user(login: $login) {
    contributionsCollection(from: $from, to: $to) {
      totalCommitContributions
      contributionCalendar {
        totalContributions
        weeks { contributionDays { date weekday contributionCount } }
      }
    }
  }
}
"""


def fetch_weeks(login, token, year):
    body = json.dumps({"query": CALENDAR_QUERY, "variables": {
        "prs": f"is:pr author:{login} created:{year}-01-01..{year}-12-31",
        "login": login, "from": f"{year}-01-01T00:00:00Z", "to": f"{year}-12-31T23:59:59Z"
    }}).encode()
    request = urllib.request.Request("https://api.github.com/graphql", data=body, headers={
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "User-Agent": "github-profile-calendar",
    })
    with urllib.request.urlopen(request, timeout=25) as response:
        result = json.load(response)
    if result.get("errors"):
        raise ValueError("GitHub could not return the full calendar")
    collection = result["data"]["user"]["contributionsCollection"]
    weeks = [w["contributionDays"] for w in collection["contributionCalendar"]["weeks"]]
    cutoff = min(datetime.now(TZ).date(), datetime(year, 12, 31).date())
    start = datetime(year, 1, 1).date()
    weeks = [[d for d in week if start.isoformat() <= d["date"] <= cutoff.isoformat()] for week in weeks]
    weeks = [week for week in weeks if week]
    if not weeks or sum(map(len, weeks)) < (cutoff - start).days:
        raise ValueError("Incomplete contribution calendar")
    return (weeks, collection["totalCommitContributions"],
            collection["contributionCalendar"]["totalContributions"], result["data"]["search"]["issueCount"])


# Reuse the same beveled cap and trim the moving columns at their fixed bases.
CALENDAR_DEFS = """<style>
.p{clip-path:url(#floor)}
@media (prefers-reduced-motion:no-preference){
  .p>use{animation:rise .83s cubic-bezier(.22,.74,.23,1) var(--t) backwards,
                   flash .56s ease-in-out calc(var(--t) + .47s)}
  @keyframes rise{from{transform:translateY(var(--lift))}}
  @keyframes flash{42%{color:#d7ffac}}
}
</style>
<defs>
<clipPath id="floor">
  <path d="M-12-150H16V4.8Q16 5.3 13.4 6.5L6 11.5Q4 12.8 1 11.9L-10 8.6Q-12 8-12 7Z"/>
</clipPath>
<linearGradient id="side">
  <stop stop-color="#062716" stop-opacity=".65"/>
  <stop offset=".08" stop-color="#052813" stop-opacity=".38"/>
  <stop offset=".47" stop-color="#021d14" stop-opacity=".33"/>
  <stop offset=".56" stop-color="#092510" stop-opacity=".15"/>
  <stop offset=".63" stop-color="#193a11" stop-opacity=".06"/>
  <stop offset=".91" stop-color="#1c4111" stop-opacity=".14"/>
  <stop offset="1" stop-color="#032915" stop-opacity=".36"/>
</linearGradient>
<linearGradient id="shade" x2="0" y2="1">
  <stop stop-color="#012719" stop-opacity="0"/>
  <stop offset=".6" stop-color="#06291b" stop-opacity=".27"/>
  <stop offset="1" stop-color="#00150f" stop-opacity=".69"/>
</linearGradient>
<linearGradient id="shine" x2=".3" y2="1">
  <stop stop-color="#fff" stop-opacity=".23"/>
  <stop offset=".55" stop-color="#efffd9" stop-opacity=".035"/>
  <stop offset="1" stop-color="#efffd9" stop-opacity=".14"/>
</linearGradient>
<path id="top" d="M-10.3 6L-2 1Q-.3 0 2.2.7L13.5 4.1Q16.2 5 13.6 6.5L5.9 11.2Q4.1 12.4 1.5 11.6L-10 8.1Q-12.8 7.3-10.3 6Z"/>
<g id="cap">
  <use xlink:href="#top" fill="currentColor"/>
  <use xlink:href="#top" fill="url(#shine)" stroke="#eaffd6" stroke-opacity=".34" stroke-width=".55"/>
</g>"""


def calendar_column(h):
    body = (f'M-11.4 7L0 2 14.9 5.2V{h+5.2}Q14.9 {h+5.8} 13.6 {h+6.5}'
            f'L5.9 {h+11.2}q-1.8 1.2-4.4.4L-10 {h+8.1}q-1.4-.4-1.4-1Z')
    return (
        f'<path id="b{h}" d="{body}"/><g id="c{h}">'
        f'<use xlink:href="#b{h}" fill="currentColor"/>'
        f'<use xlink:href="#b{h}" fill="url(#side)"/>'
        f'<use xlink:href="#b{h}" fill="url(#shade)"/>'
        '<use xlink:href="#cap"/></g>'
    )


# Rounded monoline glyphs, independent of the fonts installed on the viewer's system.
DIGITS = {
    "0": "M17 0Q32 0 32 17V31Q32 48 17 48Q2 48 2 31V17Q2 0 17 0Z",
    "1": "M6 12L18 1Q21-1 21 3V48",
    "2": "M2 12C4-5 33-4 32 12C32 23 15 28 6 38Q1 43 2 48H32",
    "3": "M3 6Q8 0 18 0C35 0 38 22 17 23C40 22 37 48 17 48Q7 48 1 40",
    "4": "M19 0L2 27Q-1 33 5 33H34M26 17V48",
    "5": "M31 1H6L4 21C13 15 32 16 32 32C32 49 12 53 2 42",
    "6": "M29 3C10-7 0 11 2 33C4 54 33 52 33 33C33 15 9 14 2 28",
    "7": "M2 1H29Q35 1 31 8L10 48",
    "8": "M17 23C-2 23-2 0 17 0C36 0 36 23 17 23C-5 23-5 48 17 48C39 48 39 23 17 23Z",
    "9": "M5 45C24 55 34 37 32 15C30-6 1-4 1 15C1 33 25 34 32 20",
}


def year_title(year, right, top):
    digits = "".join(f'<path transform="translate({48*i} 0)" d="{DIGITS[d]}"/>'
                     for i, d in enumerate(str(year)))
    depth = "".join(f'<use xlink:href="#date" x="{-i*.55:.2f}" y="{i}" stroke="#{c}"/>'
                    for i, c in zip(range(6, 0, -1), ("15422b", "1b552f", "276334", "327337", "468c45", "569f4c")))
    return (
        '<defs><linearGradient id="mint" gradientUnits="userSpaceOnUse" x1="0" x2="0" y1="-6" y2="54">'
        '<stop stop-color="#d3ffaf"/><stop offset=".5" stop-color="#94e575"/>'
        '<stop offset="1" stop-color="#63bf55"/></linearGradient>'
        f'<g id="date" fill="none" stroke-width="11" stroke-linejoin="round" stroke-linecap="round">{digits}</g></defs>'
        f'<g transform="translate({right - 195} {top + 34}) scale(.83)">'
        f'{depth}<use xlink:href="#date" stroke="url(#mint)"/></g>'
    )


def render_calendar(weeks, year, commits, contributions, pulls):
    peak = max(1, max(day["contributionCount"] for week in weeks for day in week))
    tiles = []
    shapes = {}
    for week, days in enumerate(weeks):
        for day in days:
            weekday = day["weekday"]
            # Compress large spikes without losing the shape of quieter weeks.
            h = 4 + round(120 * sqrt(day["contributionCount"] / peak))
            if h not in shapes:
                shapes[h] = calendar_column(h)
            x, y = 16 * week - 12 * weekday, 5 * week + 8 * weekday
            delay = week * 27 + weekday * 26
            tiles.append((x, y, h, delay))

    left = min(x for x, y, h, delay in tiles) - 23
    right = max(x for x, y, h, delay in tiles) + 26
    top = min(y - h for x, y, h, delay in tiles) - 14
    bottom = max(y for x, y, h, delay in tiles) + 26
    width, height = right - left, bottom - top
    svg = [
        '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
        f'viewBox="{left} {top} {width} {height}" width="{width}" height="{height}" role="img" '
        f'data-year="{year}" data-commits="{commits}" data-contributions="{contributions}" data-pulls="{pulls}">',
        '<title>Daily GitHub contributions</title>',
        CALENDAR_DEFS,
        *shapes.values(),
        '</defs>',
        year_title(year, right, top),
    ]
    # Paint from back to front, keeping every column anchored during the reveal.
    for x, y, h, delay in sorted(tiles, key=lambda tile: tile[1]):
        t = (h - 4) / 120
        rgb = (16 + 178 * t**1.05, 62 + 193 * t**.61, 39 + 77 * t)
        color = "#" + "".join(f"{round(c):02x}" for c in rgb)
        svg.append(f'<g class="p" transform="translate({x} {y})">'
                   f'<use xlink:href="#c{h}" y="-{h}" color="{color}" '
                   f'style="--lift:{h-3}px;--t:{delay}ms"/></g>')
    return "\n".join([*svg, '</svg>', ''])


def generate_svg(stats, today):
    cur_year = today.year

    # monthly (current year)
    monthly = defaultdict(int)
    for date_str, val in stats.items():
        if date_str.startswith(str(cur_year)):
            monthly[date_str[:7]] += val

    # Last seven days ending at the selected date.
    week = []
    for d in range(6, -1, -1):
        dt  = today - timedelta(days=d)
        ds  = dt.strftime("%Y-%m-%d")
        lbl = dt.strftime("%a")
        week.append((lbl, stats.get(ds, 0) if dt.year == cur_year else 0))

    W       = 680
    PAD_L   = 32
    PAD_R   = 16
    usable  = W - PAD_L - PAD_R  # 632

    # monthly section
    N_M     = 12
    COL_GAP = 6
    COL_W   = (usable - (N_M - 1) * COL_GAP) // N_M
    BAR_M   = 70
    LABEL_H = 14
    SEC1_T  = 16
    SEC1_H  = BAR_M + LABEL_H + 4

    SEP_Y   = SEC1_T + SEC1_H + 10

    # weekly section
    N_D     = 7
    DAY_GAP = 8
    DAY_W   = (usable - (N_D - 1) * DAY_GAP) // N_D
    BAR_D   = 48
    SEC2_T  = SEP_Y + 12
    SEC2_H  = BAR_D + LABEL_H + 4

    H = SEC2_T + SEC2_H + 12

    max_m = max(monthly.values(), default=1) or 1
    max_d = max((v for _, v in week), default=1) or 1

    def green(ratio):
        if ratio == 0:  return "#1c2128", "#30363d"
        if ratio > 0.6: return "#3fb950", "#3fb950"
        if ratio > 0.2: return "#238636", "#238636"
        return "#1a7f37", "#6e7681"

    out = []
    out.append(f'<svg xmlns="http://www.w3.org/2000/svg" width="100%" viewBox="0 0 {W} {H}">')

    # monthly columns
    for i, mn in enumerate(range(1, 13)):
        ym    = f"{cur_year}-{mn:02d}"
        val   = monthly.get(ym, 0)
        x     = PAD_L + i * (COL_W + COL_GAP)
        fut   = (mn > today.month)
        ratio = 0 if fut or val == 0 else val / max_m
        bh    = max(2, int(ratio * BAR_M)) if ratio > 0 else 2
        by    = SEC1_T + BAR_M - bh
        fill, nfill = green(ratio)
        op    = "0.2" if fut else "1"

        out.append(
            f'<rect x="{x}" y="{by}" width="{COL_W}" height="{bh}" '
            f'rx="2" fill="{fill}" opacity="{op}"/>'
        )
        if val > 0 and not fut:
            lv = f"{val//1000}k" if val >= 1000 else str(val)
            out.append(
                f'<text x="{x + COL_W//2}" y="{by - 3}" '
                f'font-family="monospace" font-size="8" fill="{nfill}" '
                f'text-anchor="middle">{lv}</text>'
            )
        mlbl = datetime(cur_year, mn, 1).strftime("%b")
        out.append(
            f'<text x="{x + COL_W//2}" y="{SEC1_T + BAR_M + LABEL_H}" '
            f'font-family="monospace" font-size="9" fill="#6e7681" '
            f'text-anchor="middle">{mlbl}</text>'
        )

    # separator
    out.append(
        f'<line x1="{PAD_L}" y1="{SEP_Y}" x2="{W - PAD_R}" y2="{SEP_Y}" '
        f'stroke="#21262d" stroke-width="1" opacity="0.6"/>'
    )

    # weekly bars
    for i, (lbl, val) in enumerate(week):
        x     = PAD_L + i * (DAY_W + DAY_GAP)
        ratio = val / max_d if val > 0 else 0
        bh    = max(2, int(ratio * BAR_D)) if ratio > 0 else 2
        by    = SEC2_T + BAR_D - bh
        fill, nfill = green(ratio)

        out.append(
            f'<rect x="{x}" y="{by}" width="{DAY_W}" height="{bh}" '
            f'rx="2" fill="{fill}"/>'
        )
        if val > 0:
            out.append(
                f'<text x="{x + DAY_W//2}" y="{by - 3}" '
                f'font-family="monospace" font-size="8" fill="{nfill}" '
                f'text-anchor="middle">{val:,}</text>'
            )
        out.append(
            f'<text x="{x + DAY_W//2}" y="{SEC2_T + BAR_D + LABEL_H}" '
            f'font-family="monospace" font-size="9" fill="#6e7681" '
            f'text-anchor="middle">{lbl}</text>'
        )

    out.append("</svg>")
    return "\n".join(out)


# One profile counter, independent of the selected contribution year.
VIEW_URL = ("https://komarev.com/ghpvc/?username=" + USER +
            "&label=Profile+views&color=338644&style=for-the-badge")
HISTORY = Path("img/profile-views.json")
LATEST_VIEW = Path("img/profile-views-latest.json")
GALLERY = Path("img/years")
LAYOUT = "<!-- PROFILE_GALLERY_V8 -->"
START = "<!-- DAILY_LINES_START -->"
END = "<!-- DAILY_LINES_END -->"


def sample_views(now):
    # Read the public badge directly. Never send credentials to the badge service.
    import xml.etree.ElementTree as ET
    samples = json.loads(HISTORY.read_text()) if HISTORY.exists() else {}
    key = now.date().isoformat()
    with urllib.request.urlopen(VIEW_URL, timeout=12) as response:
        badge = ET.fromstring(response.read(65536))
    numbers = [s.strip().replace(",", "") for s in badge.itertext()
               if re.fullmatch(r"[0-9][0-9,]*", s.strip())]
    if not numbers:
        raise ValueError("Badge did not return a counter")
    total = int(numbers[-1])
    previous = json.loads(LATEST_VIEW.read_text())["total"] if LATEST_VIEW.exists() else 0
    if total < max(previous, max(samples.values(), default=0)):
        raise ValueError("Counter decreased")
    LATEST_VIEW.write_text(json.dumps({"date": key, "total": total}) + "\n")
    print(f"Profile views: {total:,} on {key}")
    if key not in samples and now.hour < 6:
        samples[key] = total
        HISTORY.write_text(json.dumps(samples, indent=2, sort_keys=True) + "\n")
    return total


def profile_overlay(calendar, year):
    """Use only confirmed counter samples, including the current partial day."""
    latest = json.loads(LATEST_VIEW.read_text()) if LATEST_VIEW.exists() else {}
    samples = json.loads(HISTORY.read_text()) if HISTORY.exists() else {}
    total = latest.get("total")
    delta = ""
    if total is not None:
        end = datetime.fromisoformat(latest["date"]).date()
        start = (end - timedelta(days=6)).isoformat()
        baseline = min((key for key in samples if start <= key <= latest["date"]), default=None)
        if baseline and samples[baseline] <= total:
            growth = total - samples[baseline]
            delta = f' (week new +{growth:,})'.replace(",", ".")
    count = f"{total:,}".replace(",", ".") if total is not None else "–"
    def metric(name):
        raw = calendar.get(f"data-{name}", "")
        if calendar.get("data-year") != str(year) or not raw.isdigit():
            return "–"
        return f"{int(raw):,}".replace(",", ".")

    return (
        '<g transform="translate(68 322)" font-family="Segoe UI,Helvetica Neue,Arial,sans-serif" '
        'font-size="17" font-weight="500">'
        '<style>.metric{fill:#237534}.caption{fill:#576574}'
        '@media(prefers-color-scheme:dark){.metric{fill:#a0df83}.caption{fill:#a0acba}}</style>'
        '<g fill="none" stroke="#62b54c" stroke-width="2" stroke-linecap="round">'
        '<path d="M4 -58v-5M12 -58v-15M20 -58v-10" stroke-width="4"/>'
        '<g transform="translate(0 -33)"><circle cx="5" cy="-7" r="3"/><circle cx="5" cy="7" r="3"/>'
        '<circle cx="19" cy="7" r="3"/><path d="M5 -4V4M19 4V-3Q19 -7 15 -7H11M14 -10L11 -7L14 -4"/></g>'
        '<path d="M1 0H7M17 0H23"/><circle cx="12" cy="0" r="5"/>'
        '<path d="M1 33Q12 18 23 33Q12 48 1 33Z"/></g>'
        '<circle cx="12" cy="33" r="3.5" fill="#62b54c"/>'
        f'<text x="34" y="-60" class="metric" font-weight="700">{metric("contributions")}'
        f'<tspan class="caption" font-weight="500"> contributions in {year}</tspan></text>'
        f'<text x="34" y="-27" class="metric" font-weight="700">{metric("pulls")}'
        f'<tspan class="caption" font-weight="500"> pull requests in {year}</tspan></text>'
        f'<text x="34" y="6" class="metric" font-weight="700">{metric("commits")}'
        f'<tspan class="caption" font-weight="500"> commits in {year}</tspan></text>'
        f'<text x="34" y="39" class="metric" font-weight="700">{count}'
        f'<tspan class="caption" font-weight="500">{delta}</tspan></text></g>'
    )


def panel_svg(calendar, lines, year, *, profile=False):
    """Combine both charts into a single fixed-aspect frame. No external images."""
    import xml.etree.ElementTree as ET
    ET.register_namespace("", "http://www.w3.org/2000/svg")
    ET.register_namespace("xlink", "http://www.w3.org/1999/xlink")
    root = ET.fromstring(calendar)
    bars = ET.fromstring(lines)
    overlay = ""
    if profile:
        overlay = profile_overlay(root, year)
    if not profile:
        # The horizontal separator marks the end of the monthly chart.
        divider = bars.find("{*}line")
        if divider is None:
            raise ValueError("Missing monthly chart separator")
        for node in list(bars)[list(bars).index(divider):]:
            bars.remove(node)
        bars.set("viewBox", f'0 0 680 {divider.get("y1")}')
    bar_height = round(950 * float(bars.get("viewBox").split()[3]) / 680)
    panel_height = 399 + bar_height - (10 if profile else 7)
    for chart, y, height in ((root, 0, 397), (bars, 399, bar_height)):
        chart.attrib.update(x="23", y=str(y), width="950", height=str(height))
    # Animate from the foot of each bar. Keep labels in their final positions.
    for i, rect in enumerate(bars.findall("{*}rect")):
        delay = 70 + (i % 12) * 36
        rect.set("class", "bar")
        rect.set("style", f"animation-delay:{delay}ms")
    for label in bars.findall("{*}text"):
        if label.get("font-size") == "8":
            label.set("class", "amount")
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="996" height="{panel_height}" viewBox="0 0 996 {panel_height}">'
        f'<title>{year} · Contributions and lines added</title>'
        '<style>@media (prefers-reduced-motion:no-preference){'
        '.bar{transform-box:fill-box;transform-origin:center bottom;animation:grow .65s cubic-bezier(.2,.7,.3,1) backwards}'
        '.amount{animation:appear .6s ease-out .37s backwards}'
        '@keyframes grow{from{transform:scaleY(.04)}}'
        '@keyframes appear{from{opacity:0;transform:translateY(5px)}}}</style>'
        + ET.tostring(root, encoding="unicode") + overlay + ET.tostring(bars, encoding="unicode") + '</svg>\n'
    )


def year_label(year, selected):
    # Transparent text only. Keep the same alignment in both GitHub themes.
    light, dark = ("#247634", "#96e17a") if selected else ("#526174", "#a5b3c2")
    weight = 700 if selected else 500
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" width="116" height="26" viewBox="0 6 116 26">'
        f'<title>{year}</title><style>text{{fill:{light};font-variant-numeric:tabular-nums}}'
        f'@media(prefers-color-scheme:dark){{text{{fill:{dark}}}}}</style>'
        '<text x="58" y="27" text-anchor="middle" font-family="Inter,Segoe UI,Helvetica Neue,Arial,sans-serif" '
        f'font-size="23" font-weight="{weight}" letter-spacing=".65">{year}</text></svg>\n'
    )


def year_chart(years, selected, *, profile=False, counter=""):
    prefix = "img/years/" if profile else ""
    panel = "img/profile-panel.svg" if profile else f"{selected}-panel.svg"
    if profile:
        version = hashlib.sha256(Path(panel).read_text(encoding="utf-8").encode()).hexdigest()[:12]
        panel += f"?v={version}"
    base = f"https://github.com/{USER}/{USER}/blob/main/{GALLERY.as_posix()}/" if profile else ""
    width = min(15, 98 // len(years))
    links = "".join(
        f'<a href="{base}{year}.md{"#activity" if profile else ""}">'
        f'<img src="{prefix}{year}-{"selected" if year == selected else "button"}.svg?v=9" '
        f'width="{width}%" alt="{year}"></a>'
        for year in sorted(years)
    )
    return (
        f'<p align="center"><img src="{panel}" width="100%" '
        f'alt="{selected} contributions and lines added"><br>'
        f'{links}{counter}</p>'
    )


def write_year_pages(years):
    ordered = sorted(years)
    for year in ordered:
        for state in ("button", "selected"):
            (GALLERY / f"{year}-{state}.svg").write_text(
                year_label(year, state == "selected"), encoding="utf-8"
            )
        # Request other images at thumbnail size without stacking full charts.
        preload = "".join(
            f'<img src="{other}-panel.svg" width="1" height="1" alt="">'
            for other in ordered if other != year
        )
        page = (f'<a name="activity"></a>\n\n{year_chart(ordered, year)}\n\n'
                f'[← Back to profile](https://github.com/{USER}){preload}\n')
        (GALLERY / f"{year}.md").write_text(page, encoding="utf-8")


def update_readme(years, today):
    path = Path("README.md")
    content = path.read_text()
    if content.count(START) != 1 or content.count(END) != 1:
        raise ValueError("Missing profile chart markers")
    before, rest = content.split(START)
    after = rest.split(END)[1]
    # Migrate the original two-image layout once.
    before = before.removesuffix('<img src="img/contributions-3d.svg" alt="3D GitHub contribution calendar" width="100%">\n\n')
    after = after.replace(f"![](https://komarev.com/ghpvc/?username={USER})", "").strip()
    write_year_pages(years)
    counter = f"https://komarev.com/ghpvc/?username={USER}&amp;style=pixel"
    pixel = f'<img src="{counter}" width="1" height="1" alt="">'
    chart = year_chart(years, today.year, profile=True, counter=pixel)
    gallery = "\n".join([START, LAYOUT, chart, END])
    path.write_text((before + gallery + "\n\n" + after).rstrip() + "\n")


def refresh_profile(stats, now):
    today = now.date()
    GALLERY.mkdir(exist_ok=True)
    years = sorted({int(day[:4]) for day in stats if day[:4].isdigit() and day <= today.isoformat()}
                   | {today.year}, reverse=True)
    try:
        sample_views(now)
    except Exception as exc:
        # Keep the public log specific without printing request URLs or headers.
        reason = type(exc).__name__
        if isinstance(exc, urllib.error.HTTPError):
            reason = f"HTTP {exc.code}"
        elif isinstance(exc, urllib.error.URLError):
            reason = type(exc.reason).__name__
        print(f"::warning::Profile views unchanged ({reason})")
    rebuild = LAYOUT not in Path("README.md").read_text()
    for year in years:
        current = year == today.year
        anchor = today if current else datetime(year, 12, 31).date()
        lines = Path("img/daily_lines.svg") if current else GALLERY / f"{year}-lines.svg"
        calendar = Path("img/contributions-3d.svg") if current else GALLERY / f"{year}.svg"
        lines.write_text(generate_svg(stats, anchor))
        if current or FULL or rebuild or not calendar.exists():
            try:
                weeks, commits, contributions, pulls = fetch_weeks(USER, TOKEN, year)
                calendar.write_text(render_calendar(weeks, year, commits, contributions, pulls))
            except Exception as exc:
                print(f"::warning::Calendar unavailable for {year} ({type(exc).__name__})")
                if not calendar.exists():
                    raise
        panel = panel_svg(calendar.read_text(), lines.read_text(), year)
        (GALLERY / f"{year}-panel.svg").write_text(panel)
        if current:
            Path("img/profile-panel.svg").write_text(
                panel_svg(calendar.read_text(), lines.read_text(), year, profile=True)
            )
    update_readme(years, today)


# ─────────────────────────────────── main ───────────────────────────────────

def main():
    now = datetime.now(TZ)
    today = now.date()
    full = FULL or REPORT
    mode = "REPORT ONLY" if REPORT else ("FULL REBUILD" if FULL else f"last {DAYS} days")
    print(f"Daily lines for {USER}, now {now.strftime('%Y-%m-%d %H:%M %Z')}, mode: {mode}")
    print(f"Rules: authors={sorted(COUNT_AUTHORS)} kinds={sorted(COUNT_KINDS)} "
          f"deletions={COUNT_DELETIONS} skip_root={SKIP_ROOT_COMMITS}")

    # Use cached totals for the first manual build of a new gallery layout.
    if (os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch" and not full
            and Path(CACHE_PATH).exists() and LAYOUT not in Path("README.md").read_text()):
        refresh_profile(json.loads(Path(CACHE_PATH).read_text()), now)
        return

    if FULL:
        start = "2000-01-01"
    elif REPORT:
        start = f"{today.year}-01-01"
    else:
        start = (today - timedelta(days=DAYS)).strftime("%Y-%m-%d")

    repos = get_repos()
    if not repos:
        sys.exit("No repos found – refusing to overwrite the cache")
    if not full:   # nightly: only repos pushed inside the window
        repos = [r for r in repos if (r.get("pushed_at") or "")[:10] >= start]
    print(f"Repos to scan: {len(repos)}")

    scan = collect(repos, start)

    if REPORT:
        print_report(scan)
        print("Report only – nothing written.")
        return

    fresh = scan.days
    stats = {}
    if os.path.exists(CACHE_PATH):
        with open(CACHE_PATH) as f:
            stats = json.load(f)
    print(f"Cache loaded: {len(stats)} days")

    bulk_n = sum(R["bulk_skipped_commits"] for R in scan.rep.values())
    bulk_l = sum(R["bulk_skipped_lines"] for R in scan.rep.values())
    print(f"Bulk commits not counted (> {MAX_COMMIT_LINES} lines): {bulk_n} ({bulk_l:,} lines)")

    if FULL:
        # replace the whole range exactly
        for key in [key for key in stats if key >= start]:
            del stats[key]
        for key, v in fresh.items():
            stats[key] = v
    else:
        # recent days: take the fresh value, but never lower a stored day
        for key, v in fresh.items():
            stats[key] = max(stats.get(key, 0), v)

    os.makedirs("img", exist_ok=True)
    with open(CACHE_PATH, "w") as f:
        json.dump(dict(sorted(stats.items())), f, indent=2, sort_keys=True)

    print("Last 14 days:")
    for i in range(13, -1, -1):
        d = (today - timedelta(days=i)).strftime("%Y-%m-%d")
        print(f"   {d}  {stats.get(d, 0):>9,}")
    months = defaultdict(int)
    for key, v in stats.items():
        if key.startswith(str(today.year)):
            months[key[:7]] += v
    print("Months:", ", ".join(f"{m}={v:,}" for m, v in sorted(months.items())))
    years = defaultdict(int)
    for key, v in stats.items():
        years[key[:4]] += v
    print("Years:", ", ".join(f"{y}={v:,}" for y, v in sorted(years.items())))

    refresh_profile(stats, now)
    print("Done!")


if __name__ == "__main__":
    main()
