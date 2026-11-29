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
"""
import html
import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import requests

ROOT = Path(__file__).resolve().parent.parent
PLAYERS_TXT = ROOT / "players.txt"
OUT = ROOT / "data" / "players.json"

OFFICIAL = "https://www.rucoyonline.com/characters/"
GUILD_BASE = "https://www.rucoyonline.com/guild/"
STATS_PAGE = "https://www.rucoystats.com/player/details/"
HIGHSCORE = "https://www.rucoyonline.com/highscores/{skill}/{year}/{month}"

SKILLS = ["melee", "distance", "magic", "defense"]
FIRST_COHORT = (2016, 1)          # earliest "born since" list the site offers
COHORT_OFFSETS = (0, -1)          # birth month, then the month before it
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; EnemyListBot/1.0)"}
PAUSE = 0.4                       # seconds between requests, be polite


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


def get(session, url):
    """Returns page text, None for a 404, or 'error' after repeated failures."""
    for attempt in range(3):
        try:
            r = session.get(url, headers=HEADERS, timeout=20)
            if r.status_code == 404:
                return None
            if r.status_code == 200:
                return r.text
        except requests.RequestException:
            pass
        time.sleep(2 * (attempt + 1))
    return "error"


def fetch_official(session, name):
    page = get(session, OFFICIAL + quote(name))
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


class Highscores:
    def __init__(self, session):
        self.session = session
        self.cache = {}

    def get(self, skill, year, month):
        key = (skill, year, month)
        if key not in self.cache:
            page = get(self.session, HIGHSCORE.format(skill=skill, year=year, month=month))
            time.sleep(PAUSE)
            self.cache[key] = parse_highscore(page) if page not in (None, "error") else None
        return self.cache[key]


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


def find_stats(hs, name, born_iso):
    stats = {}
    for year, month in cohorts_for(born_iso):
        for skill in SKILLS:
            if skill in stats:
                continue
            table = hs.get(skill, year, month)
            if table and name.lower() in table:
                stats[skill] = table[name.lower()]
    return stats


def main():
    names = read_names()
    previous = {}
    if OUT.exists():
        try:
            for p in json.loads(OUT.read_text(encoding="utf-8")).get("players", []):
                previous[p["query"].lower()] = p
        except Exception:
            pass

    session = requests.Session()
    hs = Highscores(session)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    records = []

    for i, name in enumerate(names, 1):
        info = fetch_official(session, name)
        time.sleep(PAUSE)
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
            rec["stats_url"] = STATS_PAGE + quote(info["name"])

            stats = find_stats(hs, info["name"], info.get("born", "2016-01-01"))
            merged = dict(old.get("stats", {}))   # keep older values for skills not seen now
            merged.update(stats)
            if merged:
                rec["stats"] = merged
                rec["stats_updated"] = now if stats else old.get("stats_updated")
        elif info == "error" and old.get("found"):
            rec = old  # temporary failure: keep what we knew
        print(f"[{i}/{len(names)}] {name}: level {rec.get('level', '?')} stats {rec.get('stats', '-')}")
        records.append(rec)

    # Same current name reached through two different old names: keep one.
    seen, unique = set(), []
    for r in records:
        key = r["name"].lower()
        if key in seen:
            continue
        seen.add(key)
        unique.append(r)

    unique.sort(key=lambda r: (not r.get("found"), -r.get("level", 0), r["name"].lower()))

    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(
        json.dumps({"updated": now, "count": len(unique), "players": unique}, indent=1, ensure_ascii=False),
        encoding="utf-8",
    )
    print(f"Wrote {len(unique)} players to {OUT}")


if __name__ == "__main__":
    main()
