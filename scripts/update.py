#!/usr/bin/env python3
"""Refreshes data/players.json from players.txt, using only rucoyonline.com.

- Character page   -> current name, level, guild, last online, birth date.
- Highscore pages  -> melee / distance / magic / defense.

Highscores only list the top 100, but they can be filtered by "born since"
month. A player born in September 2016 is on the "since 09/2016" list, which
only contains players born from then on, so even a mid-level player can be in
its top 100. We look up exactly that list (and the month before, as a safety
margin) for each player. Players who are not in any top 100 simply get no
stats, and those columns stay empty on the site.

Speed and safety:
- Pages are fetched in parallel (a few at a time, gently rate limited).
- Every request has a timeout and a limited number of retries.
- There is a global time budget. If it runs out, the run still finishes and
  saves what it has, and players it did not reach keep their previous data.
"""
import html
import json
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import requests

ROOT = Path(__file__).resolve().parent.parent
PLAYERS_TXT = ROOT / "players.txt"
OUT = ROOT / "data" / "players.json"

OFFICIAL = "https://www.rucoyonline.com/characters/"
GUILD_BASE = "https://www.rucoyonline.com/guild/"
HIGHSCORE = "https://www.rucoyonline.com/highscores/{skill}/{year}/{month}"

SKILLS = ["melee", "distance", "magic", "defense"]
FIRST_COHORT = (2016, 1)          # earliest "born since" list the site offers
COHORT_OFFSETS = (0, -1)          # birth month, then the month before it
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; EnemyListBot/1.0)"}

WORKERS = 6                       # parallel requests
MIN_INTERVAL = 0.25               # seconds between request starts (about 4 per second)
TIME_BUDGET = 35 * 60             # stop fetching after this many seconds
START = time.time()

_local = threading.local()
_rate_lock = threading.Lock()
_next_slot = [0.0]


def log(*args):
    print(*args, flush=True)


def session():
    if not hasattr(_local, "s"):
        _local.s = requests.Session()
    return _local.s


def throttle():
    with _rate_lock:
        now = time.time()
        wait = max(0.0, _next_slot[0] - now)
        _next_slot[0] = max(now, _next_slot[0]) + MIN_INTERVAL
    if wait:
        time.sleep(wait)


def http_get(url):
    """Returns page text, None for a 404, or 'error' if it could not be fetched."""
    for attempt in range(4):
        if time.time() - START > TIME_BUDGET:
            return "error"
        throttle()
        try:
            r = session().get(url, headers=HEADERS, timeout=(10, 20))
            if r.status_code == 404:
                return None
            if r.status_code == 200:
                return r.text
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(5 * (attempt + 1))
        except requests.RequestException:
            pass
        time.sleep(1.5 * (attempt + 1))
    return "error"


def read_names():
    seen, names = set(), []
    for line in PLAYERS_TXT.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        for part in line.split(","):
            name = re.sub(r"\s+", " ", part).strip()
            if name and name.lower() not in seen:
                seen.add(name.lower())
                names.append(name)
    return names


def strip_tags(s):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s))).strip()


def cell(page, label):
    m = re.search(r"<td>\s*" + label + r"\s*</td>\s*<td>(.*?)</td>", page, re.S)
    return m.group(1) if m else None


def fetch_official(name):
    page = http_get(OFFICIAL + quote(name))
    if page == "error":
        return "error"
    if page is None:
        return None

    name_cell = cell(page, "Name")
    level_cell = cell(page, "Level")
    if not name_cell or not level_cell:
        return None
    level_text = strip_tags(level_cell).replace(",", "")
    if not level_text.isdigit():
        return None

    info = {"name": strip_tags(name_cell), "level": int(level_text)}

    guild_cell = cell(page, "Guild")
    if guild_cell:
        g = re.search(r'href="/guild/([^"]+)"[^>]*>(.*?)</a>', guild_cell, re.S)
        if g:
            info["guild"] = strip_tags(g.group(2))
            info["guild_url"] = GUILD_BASE + g.group(1)

    last = cell(page, "Last online")
    if last:
        info["last_online"] = strip_tags(last)

    born = cell(page, "Born")
    if born:
        try:
            d = datetime.strptime(strip_tags(born), "%B %d, %Y")
            info["born"] = d.strftime("%Y-%m-%d")
        except ValueError:
            pass
    return info


def parse_highscore(page):
    """Returns {lowercase name: value} for one highscore page."""
    result = {}
    for m in re.finditer(
        r"<tr>\s*<td>\s*\d+\s*</td>\s*<td>(.*?)</td>\s*<td>\s*([\d,]+)\s*</td>", page, re.S
    ):
        a = re.search(r"<a [^>]*>(.*?)</a>", m.group(1), re.S)
        if not a:
            continue
        name = strip_tags(a.group(1)).lower()
        result[name] = int(m.group(2).replace(",", ""))
    return result


def fetch_highscore(key):
    skill, year, month = key
    page = http_get(HIGHSCORE.format(skill=skill, year=year, month=month))
    if page in (None, "error"):
        return None
    return parse_highscore(page)


def cohorts_for(born_iso):
    year, month = int(born_iso[:4]), int(born_iso[5:7])
    out = []
    for off in COHORT_OFFSETS:
        m = month + off
        y = year
        if m < 1:
            m, y = 12, y - 1
        if (y, m) >= FIRST_COHORT:
            out.append((y, m))
    if not out:
        out.append(FIRST_COHORT)
    return out


def run_parallel(label, func, items):
    """Runs func over items in parallel and logs progress. Keeps the order."""
    total = len(items)
    done = [0]
    lock = threading.Lock()

    def wrapped(item):
        result = func(item)
        with lock:
            done[0] += 1
            if done[0] % 25 == 0 or done[0] == total:
                log(f"  {label}: {done[0]}/{total}  ({int(time.time() - START)}s)")
        return result

    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        return list(ex.map(wrapped, items))


def main():
    names = read_names()
    log(f"{len(names)} names in players.txt")

    previous = {}
    if OUT.exists():
        try:
            for p in json.loads(OUT.read_text(encoding="utf-8")).get("players", []):
                previous[p["query"].lower()] = p
        except Exception:
            pass

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")

    # 1) Official profile pages
    log("Fetching profiles...")
    infos = run_parallel("profiles", fetch_official, names)

    records = []
    for name, info in zip(names, infos):
        old = previous.get(name.lower(), {})
        rec = {
            "query": name,
            "name": name,
            "found": False,
            "profile_url": OFFICIAL + quote(name),
        }
        if isinstance(info, dict):
            rec.update(info)
            rec["found"] = True
        elif info == "error" and old:
            rec = old  # could not fetch right now: keep what we knew
        records.append(rec)

    # 2) Highscore pages needed for these players (each page fetched once)
    wanted = []
    seen = set()
    for rec in records:
        if not rec.get("found"):
            continue
        for year, month in cohorts_for(rec.get("born", "2016-01-01")):
            for skill in SKILLS:
                key = (skill, year, month)
                if key not in seen:
                    seen.add(key)
                    wanted.append(key)
    log(f"Fetching {len(wanted)} highscore pages...")
    tables = dict(zip(wanted, run_parallel("highscores", fetch_highscore, wanted)))

    # 3) Match players against the highscore tables
    for rec in records:
        if not rec.get("found"):
            continue
        old = previous.get(rec["query"].lower(), {})
        stats = {}
        for year, month in cohorts_for(rec.get("born", "2016-01-01")):
            for skill in SKILLS:
                if skill in stats:
                    continue
                table = tables.get((skill, year, month))
                if table and rec["name"].lower() in table:
                    stats[skill] = table[rec["name"].lower()]
        merged = dict(old.get("stats", {}))   # keep older values for skills not seen now
        merged.update(stats)
        rec.pop("stats_url", None)
        if merged:
            rec["stats"] = merged
            rec["stats_updated"] = now if stats else old.get("stats_updated")
        else:
            rec.pop("stats", None)

    # Same current name reached through two different old names: keep one.
    seen_names, unique = set(), []
    for r in records:
        key = r["name"].lower()
        if key in seen_names:
            continue
        seen_names.add(key)
        unique.append(r)

    unique.sort(key=lambda r: (not r.get("found"), -r.get("level", 0), r["name"].lower()))

    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(
        json.dumps({"updated": now, "count": len(unique), "players": unique}, indent=1, ensure_ascii=False),
        encoding="utf-8",
    )
    with_stats = sum(1 for r in unique if r.get("stats"))
    missing = sum(1 for r in unique if not r.get("found"))
    log(f"Done in {int(time.time() - START)}s: {len(unique)} players, {with_stats} with stats, {missing} not found.")
    if time.time() - START > TIME_BUDGET:
        log("Time budget reached: some players kept their previous data.")


if __name__ == "__main__":
    sys.exit(main())
