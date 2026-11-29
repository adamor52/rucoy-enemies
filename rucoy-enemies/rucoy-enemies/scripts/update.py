#!/usr/bin/env python3
"""Refreshes data/players.json from players.txt.

- Level, current name, guild, last online: rucoyonline.com character pages
  (old names still redirect/resolve, and the page shows the CURRENT name).
- Stats (melee / distance / magic / defense): rucoystats.com player page.
  That site renders in JavaScript, so a headless browser (Playwright) is used.
  If stats can't be found for a player, they are simply left out.
"""
import html
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import requests

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # stats are optional
    sync_playwright = None

ROOT = Path(__file__).resolve().parent.parent
PLAYERS_TXT = ROOT / "players.txt"
OUT = ROOT / "data" / "players.json"
DEBUG = ROOT / "data" / "debug_stats.txt"

OFFICIAL = "https://www.rucoyonline.com/characters/"
GUILD_BASE = "https://www.rucoyonline.com/guild/"
STATS = "https://www.rucoystats.com/player/details/"

# Stats are only tried for players at or above this level (rucoystats only
# tracks higher-level players). Lower it if you want it to try more players.
MIN_LEVEL_FOR_STATS = 100

HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; EnemyListBot/1.0)"}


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


def fetch_official(session, name):
    url = OFFICIAL + quote(name)
    page = None
    for attempt in range(3):
        try:
            r = session.get(url, headers=HEADERS, timeout=20)
            if r.status_code == 404:
                return None
            if r.status_code == 200:
                page = r.text
                break
        except requests.RequestException:
            pass
        time.sleep(2 * (attempt + 1))
    if page is None:
        return "error"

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
    return info


def parse_stats(text):
    stats = {}
    labels = {
        "melee": ["Melee"],
        "distance": ["Distance"],
        "magic": ["Magic"],
        "defense": ["Defense", "Defence"],
    }
    for key, names in labels.items():
        for lab in names:
            m = re.search(r"\b" + lab + r"\b[\s:\-]*([0-9][0-9,.]*)", text, re.I)
            if m:
                digits = re.sub(r"[^\d]", "", m.group(1))
                if digits:
                    stats[key] = int(digits)
                    break
    return stats


def fetch_stats(page, name):
    page.goto(STATS + quote(name), wait_until="networkidle", timeout=30000)
    page.wait_for_timeout(1500)
    text = page.inner_text("body")
    return parse_stats(text), text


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
    records = []
    for i, name in enumerate(names, 1):
        info = fetch_official(session, name)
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
            rec["stats_url"] = STATS + quote(info["name"])
        elif info == "error" and old.get("found"):
            rec = old  # temporary failure: keep what we knew
        print(f"[{i}/{len(names)}] {name}: {rec.get('level', 'not found')}")
        records.append(rec)
        time.sleep(0.4)

    # Stats pass
    debug_text = None
    if sync_playwright is not None:
        targets = [r for r in records if r.get("found") and r["level"] >= MIN_LEVEL_FOR_STATS]
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            ctx = browser.new_context(user_agent=HEADERS["User-Agent"])
            page = ctx.new_page()
            for i, rec in enumerate(targets, 1):
                old = previous.get(rec["query"].lower(), {})
                try:
                    stats, text = fetch_stats(page, rec["name"])
                except Exception as e:  # noqa: BLE001
                    print(f"  stats error for {rec['name']}: {e}", file=sys.stderr)
                    stats, text = {}, None
                if stats:
                    rec["stats"] = stats
                    rec["stats_updated"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
                else:
                    if old.get("stats"):  # keep older stats rather than dropping them
                        rec["stats"] = old["stats"]
                        rec["stats_updated"] = old.get("stats_updated")
                    if debug_text is None and text:
                        debug_text = f"--- {rec['name']} ---\n{text[:3000]}"
                print(f"  stats [{i}/{len(targets)}] {rec['name']}: {stats or 'none'}")
                time.sleep(0.5)
            browser.close()
    else:
        print("Playwright not installed: skipping stats.")

    if debug_text:
        DEBUG.write_text(debug_text, encoding="utf-8")
    elif DEBUG.exists():
        DEBUG.unlink()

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
        json.dumps(
            {
                "updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "count": len(unique),
                "players": unique,
            },
            indent=1,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    print(f"Wrote {len(unique)} players to {OUT}")


if __name__ == "__main__":
    main()
