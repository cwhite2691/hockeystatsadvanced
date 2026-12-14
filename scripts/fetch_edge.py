#!/usr/bin/env python3
"""Add NHL data that NST doesn't have: EDGE tracking stats, ice time by strength, and team PP%/PK%.

Run after fetch_nst.py. Uses only the standard library and needs no key.

1. Lists the season's skaters and their NHL player IDs from the NHL stats API, plus their
   even-strength / power-play / shorthanded ice time per game.
2. Reads /v1/edge/skater-detail/{id}/{season}/{stype} for each one (EDGE has no league-wide table).
3. Joins both onto every data/skaters_*.json by name + team (+ position as a tie-breaker).
4. Adds PP%, PK% and faceoff % from the NHL team summary onto every data/teams_*.json.
5. Writes data/edge_skaters.json and an "edge" block in data/meta.json.
6. Works out deployment shares from the NST files themselves (no requests): each skater's share of
   his team's ice time, power-play time and penalty-kill time, per games window.

Steps 1-5 are full-season values, the same in every situation/window file. Step 6 follows the window.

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

# Ice time by strength, from the stats API's skater "timeonice" report (seconds per game -> minutes).
TOI_COLS = {
    "ES TOI/GP": "evTimeOnIcePerGame",
    "PP TOI/GP": "ppTimeOnIcePerGame",
    "SH TOI/GP": "shTimeOnIcePerGame",
}

# Team columns from the stats API's team "summary" report (fractions -> percentages).
TEAM_COLS = {
    "PP%": "powerPlayPct",
    "PK%": "penaltyKillPct",
    "Team FO%": "faceoffWinPct",
}

# NST team names (team tables) -> the abbreviations in its player tables.
NST_ABBR = {
    "Anaheim Ducks": "ANA", "Boston Bruins": "BOS", "Buffalo Sabres": "BUF", "Calgary Flames": "CGY",
    "Carolina Hurricanes": "CAR", "Chicago Blackhawks": "CHI", "Colorado Avalanche": "COL",
    "Columbus Blue Jackets": "CBJ", "Dallas Stars": "DAL", "Detroit Red Wings": "DET", "Edmonton Oilers": "EDM",
    "Florida Panthers": "FLA", "Los Angeles Kings": "L.A", "Minnesota Wild": "MIN", "Montreal Canadiens": "MTL",
    "Nashville Predators": "NSH", "New Jersey Devils": "N.J", "New York Islanders": "NYI",
    "New York Rangers": "NYR", "Ottawa Senators": "OTT", "Philadelphia Flyers": "PHI",
    "Pittsburgh Penguins": "PIT", "San Jose Sharks": "S.J", "Seattle Kraken": "SEA", "St Louis Blues": "STL",
    "St. Louis Blues": "STL", "Tampa Bay Lightning": "T.B", "Toronto Maple Leafs": "TOR", "Utah Mammoth": "UTA",
    "Utah Hockey Club": "UTA", "Vancouver Canucks": "VAN", "Vegas Golden Knights": "VGK",
    "Washington Capitals": "WSH", "Winnipeg Jets": "WPG",
}

# Deployment shares added to every skater file: column -> the situation it is measured in
# (None = the file's own situation).
SHARE_COLS = {"TOI Share %": None, "PP TOI Share %": "pp", "PK TOI Share %": "pk"}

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


def stats_report(path, id_field, season, stype):
    """All rows of a stats API report. It returns at most 100 rows per request, so page through it
    (sorted by ID so pages don't overlap)."""
    exp = f"seasonId={season} and gameTypeId={stype}"
    sort = json.dumps([{"property": id_field, "direction": "ASC"}])
    rows, start, page = [], 0, 100
    while True:
        url = f"{STATS}/{path}?" + urllib.parse.urlencode(
            {"start": start, "limit": page, "sort": sort, "cayenneExp": exp})
        data = get_json(url) or {}
        batch = data.get("data", [])
        rows += batch
        total = data.get("total") or 0
        start += len(batch)
        if not batch or start >= total or start > 5000:
            break
        time.sleep(0.5)
    return rows


def list_skaters(season, stype):
    rows = stats_report("skater/summary", "playerId", season, stype)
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


def skater_toi(season, stype):
    out = {}
    for r in stats_report("skater/timeonice", "playerId", season, stype):
        out[r["playerId"]] = {col: (round(r[k] / 60, 2) if isinstance(r.get(k), (int, float)) else None)
                              for col, k in TOI_COLS.items()}
    return out


def team_name_key(name):
    # "Montréal Canadiens" / "Montreal Canadiens", "St. Louis Blues" / "St Louis Blues"
    return " ".join(norm(str(name).replace(".", "")))


def merge_teams(season, stype):
    rows = stats_report("team/summary", "teamId", season, stype)
    by_name = {}
    for r in rows:
        by_name[team_name_key(r.get("teamFullName", ""))] = {
            col: (round(r[k] * 100, 1) if isinstance(r.get(k), (int, float)) else None) for col, k in TEAM_COLS.items()}
    if not by_name:
        return 0, []
    missing = set()
    for path in sorted(OUT.glob("teams_*.json")):
        d = json.loads(path.read_text())
        cols = [c for c in d["columns"] if c not in TEAM_COLS]
        keep = [d["columns"].index(c) for c in cols]
        t = cols.index("Team")
        out = []
        for r in d["rows"]:
            r = [r[i] for i in keep]
            vals = by_name.get(team_name_key(r[t]))
            if not vals:
                missing.add(r[t])
            out.append(r + [vals.get(c) if vals else None for c in TEAM_COLS])
        d["columns"], d["rows"] = cols + list(TEAM_COLS), out
        path.write_text(json.dumps(d, separators=(",", ":"), allow_nan=False))
    return len(by_name), sorted(missing)


def minutes(v):
    """NST TOI: a number of minutes, or "mm:ss" text in some team tables."""
    if isinstance(v, (int, float)):
        return float(v)
    m = re.match(r"^(\d+):(\d{1,2})$", str(v or "").strip())
    return int(m.group(1)) + int(m.group(2)) / 60 if m else None


def load(name):
    path = OUT / name
    return json.loads(path.read_text()) if path.exists() else None


def team_rates(sit, win):
    """{team abbreviation: team TOI per team game} for one situation and window."""
    d = load(f"teams_{sit}_{win}.json")
    if not d:
        return {}
    c = d["columns"]
    out = {}
    for r in d["rows"]:
        abbr = NST_ABBR.get(str(r[c.index("Team")]).strip())
        toi, gp = minutes(r[c.index("TOI")]), r[c.index("GP")]
        if abbr and toi and gp:
            out[abbr] = toi / gp
    return out


def add_shares():
    """Each skater's share of his team's ice time (in the file's situation), PP time and PK time.
    Share = his TOI / (his games x his team's TOI per game). For a traded player, the team rate is the
    average of his teams'. Added for every games window that has the team files."""
    def key(c, r):
        return (r[c.index("Player")], r[c.index("Team")], r[c.index("Position")])

    files = sorted(OUT.glob("skaters_*_*.json"))
    wins = sorted({f.stem.split("_", 2)[2] for f in files})
    done = 0
    for win in wins:
        # Games played and PP/PK minutes per player, for this window.
        gp = {}
        base = load(f"skaters_all_{win}.json")
        if base:
            c = base["columns"]
            gp = {key(c, r): r[c.index("GP")] for r in base["rows"]}
        sit_toi = {}
        for sit in ("pp", "pk"):
            d = load(f"skaters_{sit}_{win}.json")
            if d:
                c = d["columns"]
                sit_toi[sit] = {key(c, r): minutes(r[c.index("TOI")]) for r in d["rows"]}
        rates = {}

        def share(row_key, team_cell, toi, sit):
            if sit not in rates:
                rates[sit] = team_rates(sit, win)
            teams = [t.strip() for t in str(team_cell or "").split(",") if t.strip()]
            per_game = [rates[sit].get(t) for t in teams]
            per_game = [x for x in per_game if x]
            games = gp.get(row_key)
            if not per_game or not games or toi is None:
                return None
            return round(100 * toi / (games * sum(per_game) / len(per_game)), 1)

        for path in files:
            sit = path.stem.split("_", 2)[1]
            if path.stem.split("_", 2)[2] != win:
                continue
            d = json.loads(path.read_text())
            cols = [c for c in d["columns"] if c not in SHARE_COLS]
            keep = [d["columns"].index(c) for c in cols]
            rows = []
            for r in d["rows"]:
                r = [r[i] for i in keep]
                k, team = key(cols, r), r[cols.index("Team")]
                vals = []
                for col, s in SHARE_COLS.items():
                    s = s or sit
                    toi = minutes(r[cols.index("TOI")]) if s == sit else sit_toi.get(s, {}).get(k, 0.0)
                    vals.append(share(k, team, toi, s))
                rows.append(r + vals)
            d["columns"], d["rows"] = cols + list(SHARE_COLS), rows
            path.write_text(json.dumps(d, separators=(",", ":"), allow_nan=False))
            done += 1
    return done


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


def merge_into_files(players, extra, new_cols):
    """extra: {player id: {column: value}}; new_cols: the columns to add, in order."""
    m = Matcher(players)
    report = {}
    for path in sorted(OUT.glob("skaters_*.json")):
        d = json.loads(path.read_text())
        cols = [c for c in d["columns"] if c not in new_cols]  # re-runs replace the old columns
        keep = [d["columns"].index(c) for c in cols]
        ix = {c: i for i, c in enumerate(cols)}
        rows, matched, missing = [], 0, []
        for r in d["rows"]:
            r = [r[i] for i in keep]
            p = m.find(r[ix["Player"]], r[ix.get("Team", -1)] if "Team" in ix else "", r[ix.get("Position", -1)] if "Position" in ix else "")
            vals = extra.get(p["id"]) if p else None
            if p:
                matched += 1
            else:
                missing.append(r[ix["Player"]])
            rows.append(r + [vals.get(c) if vals else None for c in new_cols])
        d["columns"], d["rows"] = cols + list(new_cols), rows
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

    # Deployment shares need no requests, so do them first.
    try:
        print(f"Deployment shares added to {add_shares()} skater files.", flush=True)
    except Exception as e:
        print(f"WARNING: deployment shares skipped: {e}", flush=True)

    # Team PP% / PK% next: it's 1 request and doesn't depend on anything else.
    try:
        n_teams, team_missing = merge_teams(season, stype)
        print(f"Team PP%/PK% added for {n_teams} teams." +
              (f" Unmatched team names: {', '.join(team_missing)}" if team_missing else ""), flush=True)
    except Exception as e:
        print(f"WARNING: team summary skipped: {e}", flush=True)

    print("Listing skaters from the NHL stats API...", flush=True)
    players = list_skaters(season, stype)
    if not players:
        sys.exit("The NHL stats API returned no skaters; leaving the skater files as they are.")
    try:
        toi = skater_toi(season, stype)
    except Exception as e:
        print(f"WARNING: ice time by strength skipped: {e}", flush=True)
        toi = {}
    print(f"{len(players)} skaters, ice time for {len(toi)}. Fetching EDGE detail ({workers} at a time)...", flush=True)
    edge, errors = fetch_edge(players, season, stype, workers, delay)
    print(f"EDGE data for {len(edge)} skaters ({errors} errors).", flush=True)
    if not edge and not toi:
        sys.exit("No EDGE or ice-time data came back; leaving the skater files as they are.")

    new_cols = list(TOI_COLS) + list(EDGE_COLS)
    extra = {}
    for pid in set(edge) | set(toi):
        extra[pid] = {**toi.get(pid, {}), **edge.get(pid, {})}
    report = merge_into_files(players, extra, new_cols)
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
