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
- Redirects done inside the page (meta refresh / JavaScript) are followed, and
  anything still unresolved is opened in a real headless browser (Chromium),
  which behaves like the browser you click the link in.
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
from urllib.parse import quote, urljoin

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
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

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
                chain = [f"{h.status_code} {h.url}" for h in r.history]
                return {"ok": True, "status": r.status_code, "text": r.text, "url": r.url, "chain": chain}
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


def parse_profile_text(page):
    """Fallback for pages whose layout is not the usual table: reads the page as
    plain text ("Name ... Level ... Guild ... Born ...")."""
    text = strip_tags(page)
    m = re.search(r"\bName\s+(.+?)\s+Level\s+([\d,]+)", text)
    if not m:
        return None
    info = {"name": m.group(1).strip(), "level": int(m.group(2).replace(",", ""))}
    g = re.search(r'href="/guild/([^"]+)"[^>]*>(.*?)</a>', page, re.S)
    if g:
        info["guild"] = strip_tags(g.group(2))
        info["guild_url"] = GUILD_BASE + g.group(1)
    last = re.search(r"Last online\s+(.+?)\s+(?:Born|Recent character kills)", text)
    if last:
        info["last_online"] = last.group(1).strip()
    born = re.search(r"\bBorn\s+([A-Z][a-z]+ \d{1,2}, \d{4})", text)
    if born:
        try:
            info["born"] = datetime.strptime(born.group(1), "%B %d, %Y").strftime("%Y-%m-%d")
        except ValueError:
            pass
    return info


def parse_profile(page):
    """Returns the profile info dict, or None if this is not a character page."""
    level_cell = cell(page, "Level")
    level_text = strip_tags(level_cell).replace(",", "") if level_cell else ""
    if not level_text.isdigit():
        return parse_profile_text(page)

    name = None
    name_cell = cell(page, "Name")
    if name_cell:
        name = strip_tags(name_cell)
    if not name:
        h = re.search(r"<h3[^>]*>\s*([^<]+)", page)   # heading text before any label
        if h:
            name = strip_tags(h.group(1))
    if not name:
        return parse_profile_text(page)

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

REDIRECT_PATTERNS = [
    r"<meta[^>]+http-equiv=[\"']?refresh[\"']?[^>]*content=[\"'][^\"']*?url=\s*([^\"'>\s]+)",
    r"location\.(?:replace|assign)\(\s*[\"']([^\"']+)[\"']\s*\)",
    r"(?:window\.|document\.)?location(?:\.href)?\s*=\s*[\"']([^\"']+)[\"']",
]


def embedded_redirect(res):
    """A redirect target written inside the page (meta refresh or JavaScript)."""
    for pat in REDIRECT_PATTERNS:
        m = re.search(pat, res["text"], re.I)
        if m:
            target = html.unescape(m.group(1)).strip()
            if target and not target.lower().startswith(("javascript:", "#")):
                nxt = urljoin(res["url"], target)
                if nxt != res["url"]:
                    return nxt
    return None


def fetch_profile(candidates):
    """Tries each spelling in turn. Returns {"state": ok|notfound|parse|error, ...}."""
    best = {"state": "error", "reason": "no attempt"}
    for cand in candidates:
        res = request_page(OFFICIAL + quote(cand))
        if not res["ok"]:
            cur = {"state": "error", "reason": res["reason"]}
        else:
            info = parse_profile(res["text"])
            if not info:
                nxt = embedded_redirect(res)
                if nxt:
                    res2 = request_page(nxt)
                    if res2["ok"]:
                        info = parse_profile(res2["text"])
                        if not info:
                            res = res2
            if info:
                return {"state": "ok", "info": info}
            cur = {
                "state": "notfound" if res["status"] == 404 else "parse",
                "reason": "http 404" if res["status"] == 404 else "page not recognised",
                "tried": cand,
                "final_url": res["url"],
                "redirects": res.get("chain", []),
                "snippet": strip_tags(res["text"])[:300],
            }
        if _RANK[cur["state"]] > _RANK[best["state"]] or best["reason"] == "no attempt":
            best = cur
    return best


def browser_lookup(items):
    """Last resort: open the profile in headless Chromium, like a real visitor.
    items: list of (index, [candidate spellings]). Returns {index: result}."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        log("Playwright not installed: skipping browser fallback")
        return {}
    found = {}
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_context(user_agent=BROWSER_UA, locale="en-US").new_page()
        for idx, cands in items:
            if time.time() - START > TIME_BUDGET:
                break
            for cand in cands:
                try:
                    page.goto(OFFICIAL + quote(cand), wait_until="load", timeout=30000)
                    try:
                        page.wait_for_load_state("networkidle", timeout=8000)
                    except Exception:
                        pass
                    page.wait_for_timeout(1000)
                    info = parse_profile(page.content())
                    if info:
                        found[idx] = {"state": "ok", "info": info}
                        break
                except Exception as e:  # noqa: BLE001
                    log(f"  browser error for {cand}: {type(e).__name__}")
        browser.close()
    return found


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

    # 3) Anything still unresolved: open it in a real browser
    todo = [i for i, r in enumerate(results) if r["state"] != "ok"]
    if todo:
        log(f"Browser fallback for {len(todo)} players")
        def cands(i):
            old = previous.get(names[i].lower(), {})
            return candidates_for(names[i], old.get("name") if old.get("found") else None)
        for i, r in browser_lookup([(i, cands(i)) for i in todo]).items():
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

    # 4) Highscore pages needed for these players (each page fetched once)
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
    for round_no in range(1, RETRY_ROUNDS + 1):
        failed = [k for k in wanted if tables[k] is None]
        if not failed or time.time() - START > TIME_BUDGET:
            break
        log(f"Retry round {round_no}: {len(failed)} highscore pages")
        time.sleep(10 * round_no)
        again = run_parallel(f"retry {round_no}", fetch_highscore, failed, SLOW_WORKERS)
        tables.update(zip(failed, again))

    # 5) Match players against the highscore tables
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
        rec.pop("stats_note", None)
        if merged:
            rec["stats"] = merged
            rec["stats_updated"] = now if stats else old.get("stats_updated")
        else:
            rec.pop("stats", None)
        if len(merged) < len(SKILLS):
            cohorts = cohorts_for(rec.get("born", "2016-01-01"))
            loaded = all(tables.get((sk, y, m)) is not None for sk in SKILLS for y, m in cohorts)
            if not loaded:
                rec["stats_note"] = "highscores could not be loaded, will retry next update"
            elif "born" not in rec:
                rec["stats_note"] = "birth date unknown; only checked the overall top 100"
            else:
                y, m = cohorts[0]
                rec["stats_note"] = (f"not in the official top 100 for players born since {m:02d}/{y}"
                                     if not merged else
                                     f"missing skills are not in the official top 100 (born since {m:02d}/{y})")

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
