#!/usr/bin/env python3
"""
Daily lines chart for the profile README.

How the numbers are counted (exact, no GitHub REST rate limits):
  * every non-fork repo owned by USER is cloned (bare, all branches) and read
    with git log --branches --no-merges --numstat;
  * a commit is counted once, even if it is on many branches; rebased /
    cherry-picked copies (same author, author time and subject) count once;
  * merge commits are NOT counted (their diff is just other commits again);
  * lines = additions + deletions, lockfiles are ignored (see LOCKFILES);
  * the day is the AUTHOR date in America/Vancouver time;
  * only commits written by USER are counted.

Modes:
  default            re-scan the last DAYS days; a stored day is never lowered
  FULL_REBUILD=1     re-scan the whole current year and REPLACE the stored days
                     with the exact result (older years are kept untouched)

Any clone/log failure aborts the run (non-zero exit) instead of silently
writing smaller numbers.
"""

import os
import re
import sys
import json
import time
import base64
import shutil
import tempfile
import subprocess
import urllib.request
import urllib.error
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from collections import defaultdict, Counter

TOKEN = os.environ.get("GH_TOKEN", "")
USER = "GaponovAlexey"
DAYS = 14                      # re-scan window in normal mode
FULL = os.environ.get("FULL_REBUILD", "").lower() in ("1", "true", "yes")
TZ = ZoneInfo("America/Vancouver")

AUTHOR_NAMES = {"gaponovalexey", "alexey", "alexey gaponov", "gaponov alexey", "kekelberi"}
AUTHOR_EMAIL_PARTS = ("gaponovalexey",)      # matches the GitHub noreply address

SKIP_MESSAGES = [
    "update daily lines stats", "update stats", "update readme",
    "auto update", "ci: update", "github actions",
]

# Regenerated files are not "lines written". Set to False to count them.
IGNORE_LOCKFILES = True
LOCKFILES = (
    "cargo.lock", "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lockb",
    "bun.lock", "pubspec.lock", "podfile.lock", "composer.lock", "poetry.lock",
    "gemfile.lock", "flake.lock", "go.sum", "package.resolved", "packages.lock.json",
)

CACHE_PATH = "img/daily_lines_cache.json"
CLONE_TIMEOUT = 1800
LOG_TIMEOUT = 1800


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
    raise RuntimeError(f"GitHub API failed for {url}: {last}")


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


# ───────────────────────────── git scanning ─────────────────────────────

def run_git(args, cwd=None, timeout=600):
    p = subprocess.run(["git"] + args, cwd=cwd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout,
                       env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    if p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:3])} failed: {p.stderr.strip()[:300]}")
    return p.stdout


def clone(full_name, dest):
    url = f"https://github.com/{full_name}.git"
    args = []
    if TOKEN:
        basic = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
        args += ["-c", f"http.extraheader=AUTHORIZATION: basic {basic}"]
    args += ["clone", "--bare", "--no-tags", "--quiet", url, dest]
    run_git(args, timeout=CLONE_TIMEOUT)


def is_mine(name, email):
    if name.strip().lower() in AUTHOR_NAMES:
        return True
    e = email.lower()
    return any(part in e for part in AUTHOR_EMAIL_PARTS)


def skip_msg(msg):
    m = (msg or "").lower()
    return any(s in m for s in SKIP_MESSAGES)


def is_lockfile(path):
    if not IGNORE_LOCKFILES:
        return False
    base = path.rsplit("/", 1)[-1].lower()
    # rename entries look like "dir/{old => new}/file" – judge by the last part
    if "=>" in base:
        base = base.split("=>")[-1].strip(" }")
    return base in LOCKFILES


def local_date(ts):
    return datetime.fromtimestamp(int(ts), TZ).strftime("%Y-%m-%d")


def scan_repo(path, start_date, seen_keys=None):
    """Return (days, info) for one bare repo.

    days:  {YYYY-MM-DD: lines} for commits with local author date >= start_date
    info:  counters and the set of foreign authors that were ignored
    seen_keys is shared across repos so that the same work pushed to two repos
    is counted once.
    """
    if seen_keys is None:
        seen_keys = set()
    since = (datetime.strptime(start_date, "%Y-%m-%d") - timedelta(days=14)).strftime("%Y-%m-%d")
    out = run_git(
        ["log", "--branches", "--no-merges", f"--since={since}",
         "--format=@@%H%x09%ae%x09%an%x09%at%x09%s", "--numstat"],
        cwd=path, timeout=LOG_TIMEOUT,
    )

    days = defaultdict(int)
    info = {"commits": 0, "dups": 0, "skipped_msg": 0, "foreign": Counter(), "lines": 0}

    def flush(cur):
        if cur is None:
            return
        sha, email, name, ts, subj, adds, dels = cur
        d = local_date(ts)
        if d < start_date:
            return
        if not is_mine(name, email):
            info["foreign"][f"{name} <{email}>"] += 1
            return
        if skip_msg(subj):
            info["skipped_msg"] += 1
            return
        key = (email.lower(), ts, subj)
        if key in seen_keys:
            info["dups"] += 1
            return
        seen_keys.add(key)
        info["commits"] += 1
        changed = adds + dels
        info["lines"] += changed
        if changed:
            days[d] += changed

    cur = None
    for line in out.splitlines():
        if line.startswith("@@"):
            flush(cur)
            parts = line[2:].split("\t", 4)
            if len(parts) < 5:
                parts += [""] * (5 - len(parts))
            cur = [parts[0], parts[1], parts[2], parts[3], parts[4], 0, 0]
        elif line.strip() and cur is not None:
            cols = line.split("\t", 2)
            if len(cols) == 3 and cols[0] != "-" and cols[1] != "-":
                if is_lockfile(cols[2]):
                    continue
                try:
                    cur[5] += int(cols[0])
                    cur[6] += int(cols[1])
                except ValueError:
                    pass
    flush(cur)
    return days, info


def collect(repos, start_date):
    total = defaultdict(int)
    seen_keys = set()
    foreign_all = Counter()
    tmp = tempfile.mkdtemp(prefix="dl_")
    try:
        for i, repo in enumerate(repos, 1):
            name = repo["full_name"]
            dest = os.path.join(tmp, f"r{i}.git")
            t0 = time.time()
            clone(name, dest)
            t1 = time.time()
            days, info = scan_repo(dest, start_date, seen_keys)
            foreign_all.update(info["foreign"])
            for d, v in days.items():
                total[d] += v
            print(f"→ {name}: clone {t1 - t0:.0f}s, log {time.time() - t1:.0f}s, "
                  f"{info['commits']} commits, {info['lines']:,} lines, "
                  f"{info['dups']} duplicates, {info['skipped_msg']} skipped by message",
                  flush=True)
            shutil.rmtree(dest, ignore_errors=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if foreign_all:
        print("Ignored authors (not counted):")
        for who, n in foreign_all.most_common(10):
            print(f"   {n:5d}  {who}")
    return total


# ───────────────────────────── SVG / README ─────────────────────────────

def generate_svg(stats):
    today    = datetime.now(TZ).date()
    cur_year = today.year

    # monthly (current year)
    monthly = defaultdict(int)
    for date_str, val in stats.items():
        if date_str.startswith(str(cur_year)):
            monthly[date_str[:7]] += val

    # last 7 days
    week = []
    for d in range(6, -1, -1):
        dt  = today - timedelta(days=d)
        ds  = dt.strftime("%Y-%m-%d")
        lbl = dt.strftime("%a")
        week.append((lbl, stats.get(ds, 0)))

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
            f'font-family="monospace" font-size="9" fill="#484f58" '
            f'text-anchor="middle" opacity="0.5">{mlbl}</text>'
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
            f'font-family="monospace" font-size="9" fill="#484f58" '
            f'text-anchor="middle" opacity="0.5">{lbl}</text>'
        )

    out.append("</svg>")
    return "\n".join(out)


def update_readme():
    path = "README.md"
    if not os.path.exists(path):
        return
    with open(path) as f:
        content = f.read()
    s = "<!-- DAILY_LINES_START -->"
    e = "<!-- DAILY_LINES_END -->"
    img = '<img src="img/daily_lines.svg" alt="Daily Lines Added" width="100%">'
    block = f"{s}\n{img}\n{e}"
    if s in content:
        content = re.sub(f"{re.escape(s)}.*?{re.escape(e)}", block, content, flags=re.DOTALL)
    else:
        content += f"\n\n{block}\n"
    with open(path, "w") as f:
        f.write(content)


# ─────────────────────────────────── main ───────────────────────────────────

def main():
    now = datetime.now(TZ)
    today = now.date()
    print(f"Daily lines for {USER}, now {now.strftime('%Y-%m-%d %H:%M %Z')}, "
          f"mode: {'FULL REBUILD of ' + str(today.year) if FULL else f'last {DAYS} days'}")

    repos = get_repos()
    print(f"Repos: {len(repos)}")
    if not repos:
        sys.exit("No repos found – refusing to overwrite the cache")

    if FULL:
        start = f"{today.year}-01-01"
    else:
        start = (today - timedelta(days=DAYS)).strftime("%Y-%m-%d")

    fresh = collect(repos, start)

    stats = {}
    if os.path.exists(CACHE_PATH):
        with open(CACHE_PATH) as f:
            stats = json.load(f)
    print(f"Cache loaded: {len(stats)} days")

    if FULL:
        old_months = defaultdict(int)
        for k, v in stats.items():
            if k >= start:
                old_months[k[:7]] += v
        print("Before rebuild:", ", ".join(f"{m}={v:,}" for m, v in sorted(old_months.items())))
        # replace the whole range exactly; earlier years stay as they were
        for k in [k for k in stats if k >= start]:
            del stats[k]
        for k, v in fresh.items():
            stats[k] = v
    else:
        # recent days: take the fresh value, but never lower a stored day
        for k, v in fresh.items():
            stats[k] = max(stats.get(k, 0), v)

    os.makedirs("img", exist_ok=True)
    with open(CACHE_PATH, "w") as f:
        json.dump(dict(sorted(stats.items())), f, indent=2, sort_keys=True)

    print("Last 14 days:")
    for i in range(13, -1, -1):
        d = (today - timedelta(days=i)).strftime("%Y-%m-%d")
        print(f"   {d}  {stats.get(d, 0):>9,}")
    months = defaultdict(int)
    for k, v in stats.items():
        if k.startswith(str(today.year)):
            months[k[:7]] += v
    print("Months:", ", ".join(f"{m}={v:,}" for m, v in sorted(months.items())))

    with open("img/daily_lines.svg", "w") as f:
        f.write(generate_svg(stats))
    update_readme()
    print("Done!")


if __name__ == "__main__":
    main()
