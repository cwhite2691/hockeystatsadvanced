#!/usr/bin/env python3
"""Pull season tables from Natural Stat Trick's data subdomain and write JSON for the site.

Uses only the standard library. The access key is read from the NST_KEY environment
variable and sent in the "nst-key" header, so it never appears in URLs, logs or the repo.

Environment variables (all optional except NST_KEY):
  NST_KEY       your Natural Stat Trick access key (required)
  SEASON        e.g. 20262027; defaults to the current season
  STYPE         2 = regular season (default), 3 = playoffs
  SITUATIONS    comma list, default "all,5v5,pp,pk" (NST also has 5v4, 4v5, ...)
  WINDOWS       comma list, default "season,l20,l10,l5" (lN = each team's last N games)
  REQUEST_DELAY seconds between requests, default 5 (be gentle with NST)
"""
import datetime
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

BASE = "https://data.naturalstattrick.com"
OUT = Path(__file__).resolve().parent.parent / "data"
USER_AGENT = "hockey-stats-app (personal project; scheduled once daily)"


def current_season(today=None):
    today = today or datetime.date.today()
    start = today.year if today.month >= 9 else today.year - 1
    return f"{start}{start + 1}"


class TableParser(HTMLParser):
    """Collects every top-level <table> as {head: [...], rows: [[...], ...]}."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables, self.cur, self.row, self.cell = [], None, None, None
        self.depth, self.in_thead, self.row_is_head = 0, False, False

    # NST sometimes leaves out closing </td>/</tr> tags, so cells and rows are also
    # closed implicitly when the next one starts or the section ends.
    def _close_cell(self):
        if self.cell is not None and self.row is not None:
            self.row.append(" ".join("".join(self.cell).split()))
        self.cell = None

    def _close_row(self):
        self._close_cell()
        if self.row is not None and self.cur is not None:
            if self.row_is_head or not self.cur["head"]:
                self.cur["head"] = self.row
            elif any(self.row):
                self.cur["rows"].append(self.row)
        self.row = None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.depth += 1
            if self.depth == 1:
                self.cur = {"head": [], "rows": []}
            return
        if self.cur is None or self.depth != 1:
            return
        if tag == "thead":
            self._close_row()
            self.in_thead = True
        elif tag == "tbody":
            self._close_row()
            self.in_thead = False
        elif tag == "tr":
            self._close_row()
            self.row, self.row_is_head = [], self.in_thead
        elif tag in ("td", "th"):
            self._close_cell()
            if self.row is None:  # a cell with no <tr> before it
                self.row, self.row_is_head = [], self.in_thead
            self.cell = []
        elif tag == "br" and self.cell is not None:
            self.cell.append(" ")

    def handle_endtag(self, tag):
        if tag == "table":
            if self.depth == 1 and self.cur is not None:
                self._close_row()
                self.tables.append(self.cur)
                self.cur = None
                self.in_thead = False
            self.depth = max(0, self.depth - 1)
            return
        if self.cur is None or self.depth != 1:
            return
        if tag in ("thead", "tbody"):
            self._close_row()
            self.in_thead = False
        elif tag in ("td", "th"):
            self._close_cell()
        elif tag == "tr":
            self._close_row()

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)


def to_value(text):
    t = text.replace(",", "").strip()
    if t in ("", "-", "--", "N/A"):
        return None
    try:
        return int(t)
    except ValueError:
        pass
    try:
        v = float(t)
    except ValueError:
        return text.strip()
    # "NaN"/"inf" (e.g. a percentage with a zero denominator) aren't valid JSON.
    return v if math.isfinite(v) else None


def parse_table(html, must_have):
    """Return (columns, rows) for the largest table whose header contains `must_have`."""
    p = TableParser()
    p.feed(html)
    want = must_have.lower()
    candidates = [t for t in p.tables if t["rows"] and any(h.strip().lower() == want for h in t["head"])]
    if not candidates:  # looser match, e.g. "Team Name"
        candidates = [t for t in p.tables if t["rows"] and any(want in h.lower() for h in t["head"])]
    if not candidates:
        title = html.split("<title>", 1)[-1].split("</title>", 1)[0].strip()[:80] if "<title>" in html else "?"
        found = "; ".join(f"[{len(t['rows'])} rows] " + ", ".join(t["head"][:8]) for t in p.tables[:6]) or "no tables"
        raise RuntimeError(f"No table with a '{must_have}' column. Page title: {title!r}; "
                           f"{len(html)} bytes; tables found: {found}")
    # Normalise the matched header name so the site can rely on it.
    for t in candidates:
        t["head"] = [must_have if h.strip().lower() == want else h for h in t["head"]]
    t = max(candidates, key=lambda t: len(t["rows"]))
    head = t["head"]
    # NST's first column is an unlabeled row number; drop any blank-header columns.
    keep = [i for i, h in enumerate(head) if h.strip()]
    cols = [head[i] for i in keep]
    rows = [[to_value(r[i]) if i < len(r) else None for i in keep] for r in t["rows"]]
    for c in ("Player", "Team", "Position"):
        if c in cols:
            j = cols.index(c)
            for r in rows:
                if r[j] is not None:
                    r[j] = str(r[j])
    return cols, rows


def fetch(path, params, key, retries=2):
    url = f"{BASE}/{path}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"nst-key": key, "User-Agent": USER_AGENT})
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=90) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            if attempt == retries or e.code not in (429, 500, 502, 503, 504):
                raise
        except urllib.error.URLError:
            if attempt == retries:
                raise
        wait = 30 * (attempt + 1)
        print(f"  retrying in {wait}s...", flush=True)
        time.sleep(wait)


# Time windows: "season" = full season; "lN" = each team's last N games.
def window_games(window):
    return None if window == "season" else int(window[1:])


def player_params(season, stype, sit, stdoi, window="season"):
    n = window_games(window)
    return {
        "fromseason": season, "thruseason": season, "stype": stype, "sit": sit,
        "score": "all", "stdoi": stdoi, "rate": "n", "team": "ALL", "pos": "S",
        "loc": "B", "toi": "0", "gpfilt": "gpteam" if n else "none", "fd": "", "td": "",
        "tgp": str(n or 410), "lines": "single", "draftteam": "ALL",
    }


def team_params(season, stype, sit, window="season"):
    n = window_games(window)
    p = {
        "fromseason": season, "thruseason": season, "stype": stype, "sit": sit,
        "score": "all", "rate": "n", "team": "all", "loc": "B", "fd": "", "td": "",
    }
    if n:
        p.update({"gpf": "c", "gp": str(n)})
    else:
        p["gpf"] = "410"
    return p


def merge_skaters(std, oi):
    """Join individual (std) and on-ice (oi) tables on Player + Team + Position."""
    s_cols, s_rows = std
    o_cols, o_rows = oi
    keys = ["Player", "Team", "Position"]

    def key(cols, row):
        return tuple(row[cols.index(k)] for k in keys)

    extra = [c for c in o_cols if c not in s_cols]
    extra_idx = [o_cols.index(c) for c in extra]
    lookup = {key(o_cols, r): r for r in o_rows}
    rows = []
    for r in s_rows:
        o = lookup.get(key(s_cols, r))
        rows.append(r + ([o[i] for i in extra_idx] if o else [None] * len(extra)))
    return s_cols + extra, rows


def env_list(name, default):
    return [x.strip().lower() for x in os.environ.get(name, default).split(",") if x.strip()]


def main():
    key = os.environ.get("NST_KEY", "").strip()
    if not key:
        sys.exit("NST_KEY is not set. Add it as a repository secret (see README).")
    season = os.environ.get("SEASON") or current_season()
    stype = os.environ.get("STYPE", "2")
    sits = env_list("SITUATIONS", "all,5v5,pp,pk")
    windows = env_list("WINDOWS", "season,l20,l10,l5")
    if "season" not in windows:
        windows.insert(0, "season")
    delay = float(os.environ.get("REQUEST_DELAY", "5"))

    jobs = []  # (dataset, sit, window, path, params, must_have)
    for win in windows:
        for sit in sits:
            jobs += [
                ("skaters_std", sit, win, "playerteams.php", player_params(season, stype, sit, "std", win), "Player"),
                ("skaters_oi", sit, win, "playerteams.php", player_params(season, stype, sit, "oi", win), "Player"),
                ("goalies", sit, win, "playerteams.php", player_params(season, stype, sit, "g", win), "Player"),
                ("teams", sit, win, "teamtable.php", team_params(season, stype, sit, win), "Team"),
            ]
    print(f"{len(jobs)} requests, about {len(jobs) * delay / 60:.0f} min.", flush=True)

    results, failed = {}, []
    for n, (name, sit, win, path, params, must_have) in enumerate(jobs):
        if n:
            time.sleep(delay)
        print(f"[{n + 1}/{len(jobs)}] {name} ({sit}, {win})...", flush=True)
        try:
            results[(name, sit, win)] = parse_table(fetch(path, params, key), must_have)
        except Exception as e:
            # Full-season skater and goalie tables are required; anything else is optional.
            if win == "season" and name != "teams":
                sys.exit(f"Failed on {name} ({sit}, {win}): {e}. Nothing was published.")
            print(f"  WARNING: skipped: {e}", flush=True)
            failed.append(f"{name}_{sit}_{win}")
            continue
        print(f"  {len(results[(name, sit, win)][1])} rows", flush=True)

    OUT.mkdir(exist_ok=True)
    counts = {}
    for win in windows:
        for sit in sits:
            r = lambda k: results.get((k, sit, win))
            tables = {}
            if r("skaters_std") and r("skaters_oi"):
                tables["skaters"] = merge_skaters(r("skaters_std"), r("skaters_oi"))
            if r("goalies"):
                tables["goalies"] = r("goalies")
            if r("teams"):
                tables["teams"] = r("teams")
            for name, (cols, rows) in tables.items():
                fname = f"{name}_{sit}_{win}.json"
                (OUT / fname).write_text(json.dumps({"columns": cols, "rows": rows}, separators=(",", ":"), allow_nan=False))
                counts[fname] = len(rows)

    meta = {
        "season": season,
        "stype": stype,
        "situations": sits,
        "windows": windows,
        "updated": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "source": "Natural Stat Trick (naturalstattrick.com)",
        "files": counts,
        "skipped": failed,
    }
    (OUT / "meta.json").write_text(json.dumps(meta, indent=2))
    print(f"Done: wrote {len(counts)} files.")
    if failed:
        print("Skipped:", ", ".join(failed))


if __name__ == "__main__":
    main()
