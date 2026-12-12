#!/usr/bin/env python3
"""
Eddlewood FC website - live data updater.

Fetches fixtures, results and the league table from the West of Scotland
Football League website (www.wosfl.co.uk, run on LeagueRepublic) and writes
data/live.json, which the website renders from.

Designed to run unattended (e.g. GitHub Actions cron):
  * results and fixtures are validated separately; if one of those fetches
    fails, the last good copy of that section is kept and a warning is logged;
  * the league table is required. If it cannot be fetched, or it comes back
    empty, the script leaves data/live.json untouched and exits non-zero;
  * the file is written atomically, and never replaced with something worse.

The division page (/fg/1_<id>.html) is fetched first: it is the live table
and answers a normal browser request. standingsForDate is only a fallback,
because that URL often returns an AWS WAF challenge. Plain HTTP is retried
with a browser User-Agent; if the challenge page comes back, headless Chrome
is used (Chrome is preinstalled on GitHub's ubuntu runners).

Season roll-over is automatic: the season ID and Eddlewood's team ID are
re-discovered from the WoSFL home page, and the division is found by looking
for Eddlewood in each division's table (so promotion is handled too).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

BASE = "https://www.wosfl.co.uk"
TEAM_NAME = "Eddlewood"
HOME_VENUE = "Eddlewood Park"
UK = ZoneInfo("Europe/London")
ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "live.json"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# Known IDs for 2026-27 (used first; re-discovered automatically if they stop working)
DEFAULTS = {"season_id": "236635540", "team_id": "56981581", "division_id": "262552944"}

warnings: list[str] = []
_chrome_profile = tempfile.mkdtemp(prefix="wosfl-chrome-")


def log(msg: str) -> None:
    print(f"[update] {msg}", flush=True)


def warn(msg: str) -> None:
    warnings.append(msg)
    log("WARNING: " + msg)


# --------------------------------------------------------------------------- fetch
def _is_challenge(html: str) -> bool:
    return ("awswaf" in html or "challenge-container" in html
            or "verify that you're not a robot" in html or len(html) < 5000)


def _chrome_bin() -> str | None:
    for name in (os.environ.get("CHROME_PATH"), "google-chrome", "google-chrome-stable",
                 "chromium", "chromium-browser"):
        if name and shutil.which(name):
            return shutil.which(name)
    return None


def _browser_headers() -> dict[str, str]:
    return {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-GB,en;q=0.9",
        "Cache-Control": "no-cache",
        "Upgrade-Insecure-Requests": "1",
    }


def fetch(path: str) -> str:
    url = path if path.startswith("http") else BASE + path
    # 1) plain HTTP, retried. A WAF challenge will not clear by repeating the
    # same request, so that falls through to Chrome immediately.
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers=_browser_headers())
            with urllib.request.urlopen(req, timeout=30) as r:
                html = r.read().decode("utf-8", "replace")
            if not _is_challenge(html):
                return html
            log(f"plain fetch blocked by WAF for {url}")
            break
        except urllib.error.HTTPError as e:
            log(f"plain fetch HTTP {e.code} for {url} (attempt {attempt + 1})")
            if e.code not in (403, 429, 500, 502, 503, 504):
                break
        except Exception as e:  # noqa: BLE001
            log(f"plain fetch failed for {url}: {e} (attempt {attempt + 1})")
        time.sleep(2 * (attempt + 1))
    # 2) headless Chrome (solves the WAF JavaScript check)
    chrome = _chrome_bin()
    if not chrome:
        raise RuntimeError("blocked by WAF and no Chrome available")
    for attempt in range(3):
        profile = tempfile.mkdtemp(dir=_chrome_profile)
        out_path = os.path.join(profile, "dom.html")
        try:
            with open(out_path, "w") as out:
                proc = subprocess.Popen(
                    [chrome, "--headless=new", "--no-sandbox", "--disable-gpu",
                     "--disable-dev-shm-usage", "--no-first-run",
                     f"--user-agent={UA}", "--virtual-time-budget=15000", "--dump-dom", url],
                    stdout=out, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                    start_new_session=True)
                try:
                    proc.wait(timeout=90)
                finally:
                    try:
                        os.killpg(proc.pid, 9)
                    except Exception:  # noqa: BLE001
                        pass
            html = Path(out_path).read_text(errors="replace")
            if html and not _is_challenge(html):
                return html
        except Exception as e:  # noqa: BLE001
            log(f"chrome fetch attempt {attempt + 1} failed for {url}: {e}")
        finally:
            shutil.rmtree(profile, ignore_errors=True)
        time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"could not fetch {url}")


def soup(html: str) -> BeautifulSoup:
    return BeautifulSoup(html, "html.parser")


def clean(s: str) -> str:
    return " ".join(s.split())


# --------------------------------------------------------------------------- discovery
def discover_ids(prev: dict) -> dict:
    ids = dict(DEFAULTS)
    ids.update(prev.get("ids", {}))
    try:
        s = soup(fetch("/"))
        for a in s.find_all("a", href=True):
            m = re.fullmatch(r"/team/(\d+)/(\d+)\.html", a["href"].strip())
            if m and clean(a.get_text()) == TEAM_NAME:
                if (m.group(1), m.group(2)) != (ids["season_id"], ids["team_id"]):
                    log(f"discovered new IDs season={m.group(1)} team={m.group(2)}")
                ids["season_id"], ids["team_id"] = m.group(1), m.group(2)
                break
    except Exception as e:  # noqa: BLE001
        log(f"ID discovery skipped ({e}); using stored IDs")
    return ids


# --------------------------------------------------------------------------- parsing
def parse_dt(date_s: str, time_s: str | None):
    d = dt.datetime.strptime(date_s, "%d/%m/%y").date()
    t = dt.time(15, 0)
    tbc = True
    if time_s and re.fullmatch(r"\d{1,2}:\d{2}", time_s):
        h, m = map(int, time_s.split(":"))
        t, tbc = dt.time(h, m), False
    local = dt.datetime.combine(d, t, tzinfo=UK)
    return d.isoformat(), (None if tbc else t.strftime("%H:%M")), local.isoformat()


def parse_match_hub(html: str, base: str = BASE) -> list[dict]:
    s = soup(html)
    table = s.select_one(".match-list-container table")
    if table is None:
        raise ValueError("match list table not found (page layout changed?)")
    out = []
    for tr in table.select("tr[data-match-href]"):
        tds = tr.find_all("td")
        if len(tds) < 4:
            continue
        when = clean(tds[0].get_text(" "))
        m = re.match(r"(\d{2}/\d{2}/\d{2})\s*(\d{1,2}:\d{2})?", when)
        if not m:  # TBC date
            date_iso = time_s = ko = None
        else:
            date_iso, time_s, ko = parse_dt(m.group(1), m.group(2))
        home, away = clean(tds[1].get_text(" ")), clean(tds[3].get_text(" "))
        mid = clean(tds[2].get_text(" "))
        details = clean(tds[4].get_text(" ")) if len(tds) > 4 else ""
        comp, venue = details, None
        if " @ " in details:
            comp, venue = details.split(" @ ", 1)
        comp = re.sub(r"\s*-\s*", " - ", comp).strip()
        row = {
            "date": date_iso, "time": time_s, "kickoff": ko,
            "home": home, "away": away,
            "competition": comp, "venue": venue,
            "url": base + tr["data-match-href"],
        }
        sm = re.match(r"(\d+)\s*-\s*(\d+)\s*(.*)$", mid)
        if sm:
            row["home_score"], row["away_score"] = int(sm.group(1)), int(sm.group(2))
            note = sm.group(3).strip()
            if note:
                row["note"] = note.strip("()")
        elif mid and mid.upper() != "VS":
            row["status"] = mid  # e.g. postponed / abandoned
        out.append(row)
    return out


def next_page(html: str, current: str) -> str | None:
    for a in soup(html).find_all("a", href=True):
        if clean(a.get_text()) == "Next" and a["href"].strip() != current:
            return a["href"].strip()
    return None


def fetch_hub(ids: dict, played: bool) -> list[dict]:
    path = f"/matchHub/{ids['season_id']}/-1_-1/{ids['team_id']}/-1/-1/-1/{2 if played else 1}/true.html"
    rows, seen = [], set()
    for _ in range(10):  # pagination guard
        html = fetch(path)
        rows += parse_match_hub(html)
        seen.add(path)
        nxt = next_page(html, path)
        if not nxt or nxt in seen:
            break
        path = nxt
        time.sleep(2)
    return rows


def parse_table(html: str) -> list[dict] | None:
    s = soup(html)
    for table in s.find_all("table"):
        heads = [clean(th.get_text()) for th in table.select("thead th")]
        if "PTS" not in heads or "P" not in heads:
            continue
        rows = []
        for tr in table.select("tbody tr"):
            c = [clean(td.get_text(" ")) for td in tr.find_all("td")]
            if len(c) < 10 or not c[0].isdigit():
                continue
            rows.append({"pos": int(c[0]), "team": c[1], "p": int(c[2]), "w": int(c[3]),
                         "d": int(c[4]), "l": int(c[5]), "f": int(c[6]), "a": int(c[7]),
                         "gd": int(c[8]), "pts": int(c[9])})
        return rows
    return None


def division_options(html: str) -> dict[str, str]:
    s = soup(html)
    sel = s.find("select", id=re.compile("divisionSeasonID|filterDivision", re.I))
    opts = {}
    for o in s.find_all("option"):
        t = clean(o.get_text())
        if re.search(r"(Premier|First|Second|Third|Fourth|Fifth) Division", t) and o.get("value", "").isdigit():
            opts[o["value"]] = t
    return opts


def _division_label(html: str, div: str) -> str:
    opts = division_options(html)
    named = opts.get(div)
    if named and re.search(r"Division", named):
        return named
    for tag in soup(html).find_all(["h1", "h2"]):
        t = clean(tag.get_text())
        if re.fullmatch(r"(Premier|First|Second|Third|Fourth|Fifth) Division", t):
            return t
    return named or "League"


def _page_division_ids(html: str) -> dict[str, str]:
    """Division ids linked from a standings or division page (promotion / new season)."""
    found = division_options(html)
    for a in soup(html).find_all("a", href=True):
        href = a["href"]
        m = re.search(r"/fg/1_(\d+)\.html", href) or re.search(r"/standingsForDate/(\d+)/", href)
        if m:
            found.setdefault(m.group(1), clean(a.get_text()))
    return {k: v for k, v in found.items() if str(k).isdigit()}


def fetch_table(ids: dict) -> dict:
    """Live table from the division page, which is not behind the WAF.

    standingsForDate is the fallback. Its "current" view is what the old
    script saved, and some clients only receive the AWS WAF challenge for it.
    """
    tried: set[str] = set()
    order = [str(ids.get("division_id") or DEFAULTS["division_id"])]
    while order:
        div = order.pop(0)
        if not div or div in tried:
            continue
        tried.add(div)
        # /fg is the public division page (fixtures, results and the live table).
        pages = [f"/fg/1_{div}.html", f"/standingsForDate/{div}/1/-1/-1.html"]
        harvested: dict[str, str] = {}
        found: tuple[str, str, list[dict]] | None = None
        for path in pages:
            try:
                html = fetch(path)
            except Exception as e:  # noqa: BLE001
                log(f"table page failed {path}: {e}")
                continue
            harvested.update(_page_division_ids(html))
            rows = parse_table(html) or []
            if rows and any(r["team"] == TEAM_NAME for r in rows):
                found = (path, html, rows)
                break
            if rows and found is None:
                found = (path, html, rows)
            elif not rows:
                log(f"no table rows on {path}")
        if found and any(r["team"] == TEAM_NAME for r in found[2]):
            path, html, rows = found
            ids["division_id"] = div
            return {"division": _division_label(html, div), "rows": rows, "url": BASE + path}
        # not here: queue every division linked from the page (new season / promotion)
        order += [d for d in harvested if d not in tried]
        time.sleep(2)
    raise ValueError("Eddlewood not found in any division table")


def venue_address(match_url: str) -> str | None:
    """Read the venue address block from a WoSFL match page."""
    try:
        t = soup(fetch(match_url)).get_text("\n", strip=True)
        m = re.search(r"\nAddress\n(.+?)\nSocial, News", t, re.S)
        if m:
            lines = [clean(x) for x in m.group(1).split("\n") if clean(x)]
            return ", ".join(lines[:5]) or None
    except Exception as e:  # noqa: BLE001
        log(f"venue lookup failed: {e}")
    return None


# --------------------------------------------------------------------------- venue overrides
OVERRIDES = ROOT / "data" / "venue_overrides.json"


def _norm(x: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (x or "").lower())


def apply_venue_overrides(data: dict) -> None:
    """Apply manual venue changes from data/venue_overrides.json (e.g. a home game
    played at another ground), so the automatic refresh never reverts them."""
    try:
        overrides = json.loads(OVERRIDES.read_text()).get("overrides", [])
    except FileNotFoundError:
        return
    except Exception as e:  # noqa: BLE001
        warn(f"venue overrides not applied: {e}")
        return
    for o in overrides:
        venue = o.get("venue")
        if not venue:
            continue
        addr = o.get("venue_address")
        query = addr or o.get("map_query") or venue
        for section in ("fixtures", "results"):
            for m in data.get(section, []) or []:
                by_url = bool(o.get("url")) and m.get("url") == o["url"]
                opp = m.get("away") if _norm(m.get("home")) == _norm(TEAM_NAME) else m.get("home")
                by_date = (bool(o.get("date")) and m.get("date") == o["date"]
                           and bool(o.get("opponent")) and _norm(opp) == _norm(o["opponent"]))
                if by_url or by_date:
                    m["venue"] = venue
                    m["venue_address"] = addr
                    m["map"] = "https://www.google.com/maps/search/?api=1&query=" + quote_plus(query)
        if addr:
            data.setdefault("venues", {})[venue] = addr


# --------------------------------------------------------------------------- main
def load_prev() -> dict:
    try:
        return json.loads(OUT.read_text())
    except Exception:  # noqa: BLE001
        return {}


def digest(d: dict) -> str:
    keep = {k: d.get(k) for k in ("results", "fixtures", "table", "venues")}
    return hashlib.sha256(json.dumps(keep, sort_keys=True).encode()).hexdigest()


def main() -> int:
    prev = load_prev()
    data = dict(prev)
    ids = discover_ids(prev)
    season_changed = prev.get("ids", {}).get("season_id") not in (None, ids["season_id"])

    # Results
    try:
        res = fetch_hub(ids, played=True)
        res = [r for r in res if "home_score" in r or r.get("status")]
        if not res and prev.get("results") and not season_changed:
            raise ValueError("results list came back empty")
        data["results"] = sorted(res, key=lambda r: r["kickoff"] or "")
    except Exception as e:  # noqa: BLE001
        warn(f"results not updated, keeping last good copy: {e}")
    time.sleep(2)

    # Fixtures
    try:
        fx = fetch_hub(ids, played=False)
        data["fixtures"] = sorted(fx, key=lambda r: r["kickoff"] or "9999")
    except Exception as e:  # noqa: BLE001
        warn(f"fixtures not updated, keeping last good copy: {e}")
    time.sleep(2)

    # League table. A miss here is a failed run: do not rewrite live.json
    # with the previous table and report success.
    try:
        tbl = fetch_table(ids)
        if not tbl.get("rows"):
            raise ValueError("table is empty")
        if len(tbl["rows"]) < 4:
            raise ValueError(f"table only has {len(tbl['rows'])} rows")
        if not any(r["team"] == TEAM_NAME for r in tbl["rows"]):
            raise ValueError("Eddlewood missing from table")
        data["table"] = tbl
    except Exception as e:  # noqa: BLE001
        warn(f"table not updated: {e}")
        log("FAIL: league table fetch failed or the table is empty; data/live.json left unchanged")
        return 1

    # Venue addresses for upcoming away grounds (cached; one lookup per new venue)
    venues = dict(prev.get("venues", {}))
    venues.setdefault(HOME_VENUE, "Eddlewood Park, Queens Drive, Hamilton, ML3 7ST")
    for f in data.get("fixtures", [])[:3]:
        v = f.get("venue")
        if v and v not in venues:
            time.sleep(2)
            addr = venue_address(f["url"])
            if addr:
                venues[v] = addr
    data["venues"] = venues
    for f in data.get("fixtures", []):
        v = f.get("venue")
        if v:
            f["venue_address"] = venues.get(v)
            f["map"] = "https://www.google.com/maps/search/?api=1&query=" + quote_plus(venues.get(v) or f"{v}, {f['home']} FC")

    apply_venue_overrides(data)

    if not data.get("table", {}).get("rows"):
        warn("no table to write")
        return 1

    now = dt.datetime.now(UK).replace(microsecond=0).isoformat()
    data["ids"] = ids
    data["team"] = TEAM_NAME
    data["source"] = {"name": "West of Scotland Football League", "url": f"{BASE}/team/{ids['season_id']}/{ids['team_id']}.html"}
    data["checked_at"] = now
    if digest(data) != digest(prev):
        data["updated_at"] = now
    data["warnings"] = warnings

    OUT.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUT.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False))
    os.replace(tmp, OUT)
    us = next((r for r in data["table"]["rows"] if r.get("team") == TEAM_NAME), None)
    summary = ""
    if us:
        summary = (f" {TEAM_NAME} P{us['p']} W{us['w']} D{us['d']} L{us['l']} "
                   f"F{us['f']} A{us['a']} GD{us['gd']} Pts{us['pts']}")
    log(f"wrote {OUT.relative_to(ROOT)}: {len(data.get('results', []))} results, "
        f"{len(data.get('fixtures', []))} fixtures, table rows {len(data['table']['rows'])}, "
        f"{len(warnings)} warning(s).{summary}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # noqa: BLE001
        log(f"unexpected error, existing data left untouched: {e}")
        sys.exit(1)
    finally:
        shutil.rmtree(_chrome_profile, ignore_errors=True)
