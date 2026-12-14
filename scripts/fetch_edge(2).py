#!/usr/bin/env python3
"""Add NHL EDGE tracking stats (skating speed, bursts, distance, shot speed) to the skater files.

Run after fetch_nst.py. Uses only the standard library and needs no key.

1. Lists the season's skaters and their NHL player IDs from the NHL stats API.
2. Reads /v1/edge/skater-detail/{id}/{season}/{stype} for each one (EDGE has no league-wide table).
3. Joins the results onto every data/skaters_*.json by name + team (+ position as a tie-breaker),
   and writes data/edge_skaters.json and an "edge" block in data/meta.json.

EDGE numbers are full-season, all-situation values. They are the same in every situation/window file.

Environment variables (all optional):
  SEASON        e.g. 20262027; defaults to the current season
  STYPE         2 = regular season (default), 3 = playoffs
  EDGE_WORKERS  parallel requests, default 4
  EDGE_DELAY    seconds each worker waits between requests, default 0.25
"""
import datetime
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

STATS = "https://api.nhle.com/stats/rest/en"
WEB = "https://api-web.nhle.com/v1"
OUT = Path(__file__).resolve().parent.parent / "data"
USER_AGENT = "hockey-stats-app (personal project; scheduled once daily)"

# Column name -> how to read it from the skater-detail response.
EDGE_COLS = {
    "Top Speed (mph)": lambda d: d.get("skatingSpeed", {}).get("speedMax", {}).get("imperial"),
    "Speed Bursts 20+": lambda d: d.get("skatingSpeed", {}).get("burstsOver20", {}).get("value"),
    "Skating Distance (mi)": lambda d: d.get("totalDistanceSkated", {}).get("imperial"),
    "Top Shot Speed (mph)": lambda d: d.get("topShotSpeed", {}).get("imperial"),
}

# NST uses these abbreviations; the NHL uses the three-letter ones.
NST_TEAM = {"L.A": "LAK", "N.J": "NJD", "S.J": "SJS", "T.B": "TBL"}

# Common short/long first names, so "Alex" on one site matches "Alexander" on the other.
NICK = {"alexander": "alex", "mitchell": "mitch", "matthew": "matt", "nicholas": "nick", "nicolas": "nick",
        "joshua": "josh", "zachary": "zach", "christopher": "chris", "michael": "mike", "jacob": "jake",
        "daniel": "dan", "cameron": "cam", "william": "will", "maxim": "max", "maxime": "max",
        "samuel": "sam", "benjamin": "ben", "anthony": "tony", "joseph": "joe", "thomas": "tom",
        "jonathan": "jon", "nathan": "nate", "zachery": "zach", "evgeny": "evgeni"}


def current_season(today=None):
    today = today or datetime.date.today()
    start = today.year if today.month >= 9 else today.year - 1
    return f"{start}{start + 1}"


def get_json(url, retries=2):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None  # no EDGE data for this player/season
            if attempt == retries or e.code not in (429, 500, 502, 503, 504):
                raise
        except urllib.error.URLError:
            if attempt == retries:
                raise
        time.sleep(10 * (attempt + 1))


def norm(name):
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z ]", "", s.lower().replace("-", " ")).split()


def name_keys(name):
    """Full-name key and a nickname-folded key."""
    parts = norm(name)
    if not parts:
        return "", ""
    full = " ".join(parts)
    folded = " ".join([NICK.get(parts[0], parts[0])] + parts[1:])
    return full, folded


def pos_group(p):
    return "D" if str(p).upper().startswith("D") else "F"


def list_skaters(season, stype):
    # The stats API returns at most 100 rows per request, so page through it (sorted by ID so pages don't overlap).
    exp = f"seasonId={season} and gameTypeId={stype}"
    sort = json.dumps([{"property": "playerId", "direction": "ASC"}])
    rows, start, page = [], 0, 100
    while True:
        url = f"{STATS}/skater/summary?" + urllib.parse.urlencode(
            {"start": start, "limit": page, "sort": sort, "cayenneExp": exp})
        data = get_json(url) or {}
        batch = data.get("data", [])
        rows += batch
        total = data.get("total") or 0
        start += len(batch)
        if not batch or start >= total or start > 5000:
            break
        time.sleep(0.5)
    seen, out = set(), []
    for r in rows:
        if r["playerId"] in seen:
            continue
        seen.add(r["playerId"])
        out.append({
            "id": r["playerId"],
            "name": r.get("skaterFullName", ""),
            "teams": {t.strip() for t in str(r.get("teamAbbrevs") or "").split(",") if t.strip()},
            "pos": r.get("positionCode", ""),
        })
    return out


def fetch_edge(players, season, stype, workers, delay):
    def one(p):
        time.sleep(delay)
        try:
            d = get_json(f"{WEB}/edge/skater-detail/{p['id']}/{season}/{stype}")
        except Exception as e:  # one bad player shouldn't sink the run
            return p, None, str(e)
        if not d:
            return p, None, None
        vals = {}
        for col, read in EDGE_COLS.items():
            try:
                v = read(d)
            except AttributeError:
                v = None
            vals[col] = round(v, 2) if isinstance(v, float) else v
        # A player with no shots on goal reports 0 mph; treat it as missing.
        if not vals["Top Shot Speed (mph)"]:
            vals["Top Shot Speed (mph)"] = None
        return p, vals, None

    results, errors = {}, 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for n, (p, vals, err) in enumerate(pool.map(one, players), 1):
            if err:
                errors += 1
                print(f"  WARNING: {p['name']} ({p['id']}): {err}", flush=True)
            if vals:
                results[p["id"]] = vals
            if n % 100 == 0:
                print(f"  {n}/{len(players)}", flush=True)
    return results, errors


class Matcher:
    def __init__(self, players):
        self.by_full, self.by_folded, self.by_last = {}, {}, {}
        for p in players:
            full, folded = name_keys(p["name"])
            self.by_full.setdefault(full, []).append(p)
            self.by_folded.setdefault(folded, []).append(p)
            if full:
                self.by_last.setdefault(full.split()[-1], []).append(p)

    def find(self, name, team, pos):
        teams = {NST_TEAM.get(t.strip(), t.strip()) for t in str(team or "").split(",") if t.strip()}
        full, folded = name_keys(name)

        def pick(cands, need_team=False):
            if not cands:
                return None
            on_team = [c for c in cands if c["teams"] & teams]
            if len(on_team) == 1:
                return on_team[0]
            if need_team:
                return None
            pool = on_team or cands
            same_pos = [c for c in pool if pos_group(c["pos"]) == pos_group(pos)]
            if len(same_pos) == 1:
                return same_pos[0]
            return pool[0] if len(pool) == 1 else None

        hit = pick(self.by_full.get(full)) or pick(self.by_folded.get(folded))
        if hit is None and full:
            # Last resort: same last name, same team, same position group (e.g. "Mitch" vs "Mitchell").
            last = [c for c in self.by_last.get(full.split()[-1], []) if pos_group(c["pos"]) == pos_group(pos)]
            hit = pick(last, need_team=True)
        return hit


def merge_into_files(players, edge):
    m = Matcher(players)
    report = {}
    for path in sorted(OUT.glob("skaters_*.json")):
        d = json.loads(path.read_text())
        cols = [c for c in d["columns"] if c not in EDGE_COLS]  # re-runs replace old EDGE columns
        keep = [d["columns"].index(c) for c in cols]
        ix = {c: i for i, c in enumerate(cols)}
        rows, matched, missing = [], 0, []
        for r in d["rows"]:
            r = [r[i] for i in keep]
            p = m.find(r[ix["Player"]], r[ix.get("Team", -1)] if "Team" in ix else "", r[ix.get("Position", -1)] if "Position" in ix else "")
            vals = edge.get(p["id"]) if p else None
            if p:
                matched += 1
            else:
                missing.append(r[ix["Player"]])
            rows.append(r + [vals.get(c) if vals else None for c in EDGE_COLS])
        d["columns"], d["rows"] = cols + list(EDGE_COLS), rows
        path.write_text(json.dumps(d, separators=(",", ":"), allow_nan=False))
        report[path.name] = {"matched": matched, "unmatched": missing}
    return report


def main():
    season = os.environ.get("SEASON") or current_season()
    stype = os.environ.get("STYPE") or "2"
    workers = int(os.environ.get("EDGE_WORKERS", "4"))
    delay = float(os.environ.get("EDGE_DELAY", "0.25"))

    if not list(OUT.glob("skaters_*.json")):
        sys.exit("No data/skaters_*.json files. Run fetch_nst.py first.")

    print("Listing skaters from the NHL stats API...", flush=True)
    players = list_skaters(season, stype)
    if not players:
        sys.exit("The NHL stats API returned no skaters; leaving the NST files as they are.")
    print(f"{len(players)} skaters. Fetching EDGE detail ({workers} at a time)...", flush=True)
    edge, errors = fetch_edge(players, season, stype, workers, delay)
    print(f"EDGE data for {len(edge)} skaters ({errors} errors).", flush=True)
    if not edge:
        sys.exit("No EDGE data came back; leaving the NST files as they are.")

    report = merge_into_files(players, edge)
    names = {p["id"]: p for p in players}
    (OUT / "edge_skaters.json").write_text(json.dumps({
        "columns": ["Player", "Team", "Position", "NHL ID"] + list(EDGE_COLS),
        "rows": [[names[i]["name"], ",".join(sorted(names[i]["teams"])), names[i]["pos"], i] + [v[c] for c in EDGE_COLS]
                 for i, v in edge.items()],
    }, separators=(",", ":"), allow_nan=False))

    # The season file is the one most worth checking; list who didn't match there.
    season_file = next((k for k in report if k.endswith("_all_season.json")), next(iter(report)))
    unmatched = report[season_file]["unmatched"]
    meta_path = OUT / "meta.json"
    meta = json.loads(meta_path.read_text()) if meta_path.exists() else {}
    meta["edge"] = {
        "updated": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "source": "NHL EDGE (edge.nhl.com)",
        "players": len(edge),
        "matched": report[season_file]["matched"],
        "unmatched": unmatched,
    }
    meta_path.write_text(json.dumps(meta, indent=2))
    print(f"Joined onto {len(report)} skater files. {season_file}: "
          f"{report[season_file]['matched']} matched, {len(unmatched)} unmatched.")
    if unmatched:
        print("Unmatched:", ", ".join(map(str, unmatched[:40])) + (" ..." if len(unmatched) > 40 else ""))


if __name__ == "__main__":
    main()
