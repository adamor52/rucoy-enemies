#!/usr/bin/env python3
"""Refreshes data/players.json from players.txt, using only rucoyonline.com.

- Character page   -> current name, level, guild, last online, birth date.
- Highscore pages  -> melee / distance / magic / defense.

Making it work for EVERY account:
- Renamed players: the profile page of an old name shows the current name. Once
  a player has been resolved, the script asks for them by their CURRENT name
  first on later runs, and links to that name.
- "Not found" is only used when the site really says the character does not
  exist. Network problems, rate limits and unexpected pages are retried
  (several times, slower each round) and are never reported as "not found".
  If a player still can't be loaded, their previous data is kept.
- Pages are tried under a few spellings of the name, and a 404 answer that
  still contains a profile is read like any other page.
- Anything that still fails is written, with the reason, to
  data/debug_failures.json so it can be looked at.

Speed and safety: parallel but gentle requests, timeouts, retries, and a global
time budget so a run always finishes and saves what it has.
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
DEBUG = ROOT / "data" / "debug_failures.json"

OFFICIAL = "https://www.rucoyonline.com/characters/"
GUILD_BASE = "https://www.rucoyonline.com/guild/"
HIGHSCORE = "https://www.rucoyonline.com/highscores/{skill}/{year}/{month}"

SKILLS = ["melee", "distance", "magic", "defense"]
FIRST_COHORT = (2016, 1)          # earliest "born since" list the site offers
COHORT_OFFSETS = (0, -1)          # birth month, then the month before it
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; EnemyListBot/1.0)"}

WORKERS = 6                       # parallel requests in the main pass
SLOW_WORKERS = 2                  # parallel requests when retrying failures
RETRY_ROUNDS = 3                  # extra passes over players that failed
MIN_INTERVAL = 0.25               # seconds between request starts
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


def request_page(url):
    """GET with retries. Returns {"ok": True, "status", "text", "url"} for a
    200 or 404 answer, or {"ok": False, "reason"} if nothing usable came back."""
    reason = "no answer"
    for attempt in range(4):
        if time.time() - START > TIME_BUDGET:
            return {"ok": False, "reason": "time budget reached"}
        throttle()
        try:
            r = session().get(url, headers=HEADERS, timeout=(10, 20))
            if r.status_code in (200, 404):
                return {"ok": True, "status": r.status_code, "text": r.text, "url": r.url}
            reason = f"http {r.status_code}"
            time.sleep(5 * (attempt + 1))
        except requests.RequestException as e:
            reason = type(e).__name__
        time.sleep(1.5 * (attempt + 1))
    return {"ok": False, "reason": reason}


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
    """Value cell next to a label cell, tolerant of attributes, th/td and a colon."""
    m = re.search(
        r"<t[dh][^>]*>\s*" + label + r"\s*:?\s*</t[dh]>\s*<t[dh][^>]*>(.*?)</t[dh]>",
        page, re.S | re.I,
    )
    return m.group(1) if m else None


def parse_profile(page):
    """Returns the profile info dict, or None if this is not a character page."""
    level_cell = cell(page, "Level")
    if not level_cell:
        return None
    level_text = strip_tags(level_cell).replace(",", "")
    if not level_text.isdigit():
        return None

    name = None
    name_cell = cell(page, "Name")
    if name_cell:
        name = strip_tags(name_cell)
    if not name:
        h = re.search(r"<h3[^>]*>\s*([^<]+)", page)   # heading text before any label
        if h:
            name = strip_tags(h.group(1))
    if not name:
        return None

    info = {"name": name, "level": int(level_text)}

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


_RANK = {"ok": 3, "parse": 2, "error": 1, "notfound": 0}


def fetch_profile(candidates):
    """Tries each spelling in turn. Returns {"state": ok|notfound|parse|error, ...}."""
    best = {"state": "error", "reason": "no attempt"}
    for cand in candidates:
        res = request_page(OFFICIAL + quote(cand))
        if not res["ok"]:
            cur = {"state": "error", "reason": res["reason"]}
        else:
            info = parse_profile(res["text"])
            if info:
                return {"state": "ok", "info": info}
            if res["status"] == 404:
                cur = {"state": "notfound", "reason": "http 404", "tried": cand}
            else:
                cur = {
                    "state": "parse",
                    "reason": "page not recognised",
                    "tried": cand,
                    "snippet": strip_tags(res["text"])[:300],
                }
        if _RANK[cur["state"]] > _RANK[best["state"]] or best["reason"] == "no attempt":
            best = cur
    return best


def candidates_for(name, current_name=None):
    """Spellings to try: the name resolved last time, as typed, Title Case."""
    out = []
    for c in (current_name, name, name.title()):
        if c and c not in out:
            out.append(c)
    return out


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
    res = request_page(HIGHSCORE.format(skill=skill, year=year, month=month))
    if not res["ok"] or res["status"] != 200:
        return None
    return parse_highscore(res["text"])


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


def run_parallel(label, func, items, workers=WORKERS):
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

    with ThreadPoolExecutor(max_workers=workers) as ex:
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

    # 1) Official profile pages (current name from last time is tried first)
    def lookup(name):
        old = previous.get(name.lower(), {})
        return fetch_profile(candidates_for(name, old.get("name") if old.get("found") else None))

    log("Fetching profiles...")
    results = run_parallel("profiles", lookup, names)

    # 2) Retry everything that did not come back clean, slower each round
    for round_no in range(1, RETRY_ROUNDS + 1):
        todo = [i for i, r in enumerate(results) if r["state"] != "ok"]
        if not todo or time.time() - START > TIME_BUDGET:
            break
        log(f"Retry round {round_no}: {len(todo)} players")
        time.sleep(10 * round_no)
        retried = run_parallel(f"retry {round_no}", lookup, [names[i] for i in todo], SLOW_WORKERS)
        for i, r in zip(todo, retried):
            results[i] = r

    records, failures = [], []
    for name, res in zip(names, results):
        old = previous.get(name.lower(), {})
        if res["state"] == "ok":
            info = res["info"]
            rec = {"query": name, "found": True, **info,
                   "profile_url": OFFICIAL + quote(info["name"])}
        else:
            failures.append({"query": name, **res})
            if old.get("found"):
                rec = dict(old)          # could not refresh: keep what we knew
            else:
                rec = {"query": name, "name": name, "found": False,
                       "profile_url": OFFICIAL + quote(name)}
                rec["error"] = "not found" if res["state"] == "notfound" else res["reason"]
        rec.pop("stats_url", None)
        records.append(rec)

    # 3) Highscore pages needed for these players (each page fetched once)
    wanted, seen = [], set()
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

    # 4) Match players against the highscore tables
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
    if failures:
        DEBUG.write_text(json.dumps(failures, indent=1, ensure_ascii=False), encoding="utf-8")
    elif DEBUG.exists():
        DEBUG.unlink()

    with_stats = sum(1 for r in unique if r.get("stats"))
    missing = sum(1 for r in unique if not r.get("found"))
    log(f"Done in {int(time.time() - START)}s: {len(unique)} players, {with_stats} with stats, "
        f"{missing} not found, {len(failures)} could not be refreshed.")
    if time.time() - START > TIME_BUDGET:
        log("Time budget reached: some players kept their previous data.")


if __name__ == "__main__":
    sys.exit(main())
