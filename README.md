# Hockey Advanced Stats Explorer

A filterable web app for Natural Stat Trick (NST) season data. Every morning a GitHub Actions job
pulls fresh tables from `data.naturalstattrick.com` with your access key and commits them to `data/`.
GitHub Pages then serves the static filter site (`index.html`) on top of that data.

Nothing to install and no server to run. Free on a public repo.

## What it pulls (current regular season by default)

| File | Source page | Notes |
|---|---|---|
| `data/skaters_<sit>.json` | `playerteams.php` `stdoi=std` + `stdoi=oi` | Individual and on-ice stats merged into one row per player |
| `data/goalies_<sit>.json` | `playerteams.php` `stdoi=g` | |
| `data/teams_<sit>.json` | `teamtable.php` | |
| `data/meta.json` | — | Season, situations, last update time |
| `data/edge_skaters.json` | NHL EDGE `skater-detail` | Top speed, 20+ mph bursts, distance, top shot speed. Also joined onto every `skaters_*` file |

`<sit>` is `all` and `5v5` by default. The site always pulls **counts**. The "Per 60" toggle
converts count columns to rates in the browser, so a single download covers both views.

That is 8 requests per run, spaced 6 seconds apart. If any request fails, the job stops and
yesterday's data stays in place.

## NHL EDGE tracking stats

`scripts/fetch_edge.py` runs after the NST fetch. It lists the season's skaters (with NHL player IDs)
from the NHL stats API, reads `api-web.nhle.com/v1/edge/skater-detail/{id}/{season}/{stype}` for each
one, and adds four columns to every skater file: **Top Speed (mph)**, **Speed Bursts 20+**,
**Skating Distance (mi)** and **Top Shot Speed (mph)**. No key is needed.

- EDGE has no league-wide table, so this is about 850 small requests (4 at a time), a few minutes.
- These are **full-season, all-situation** numbers. They show the same value in every situation and
  "Last N" view, and the Per 60 toggle leaves them alone.
- Players are matched by name + team (position breaks ties). `meta.json` → `edge.unmatched` lists
  anyone who didn't match. If EDGE fails, the site still publishes with NST data only.

## Setup (about 10 minutes)

1. **Create a GitHub repo** (public, so Pages is free) and upload everything in this folder,
   including the hidden `.github` folder.
2. **Add your key as a secret:** repo → Settings → Secrets and variables → Actions →
   New repository secret. Name it `NST_KEY` and paste your NST access key as the value.
   Don't put the key anywhere else.
3. **Allow the bot to commit:** Settings → Actions → General → Workflow permissions →
   "Read and write permissions" → Save.
4. **Run it once:** Actions tab → "Update NST data" → Run workflow. It takes about a minute.
5. **Turn on Pages:** Settings → Pages → Source "Deploy from a branch" → Branch `main`, folder `/ (root)`.
   Your site will be at `https://<username>.github.io/<repo>/`.

After that, it updates itself daily at about 5:17 a.m. Toronto time.

## Customizing

- **More situations** (e.g. `pp`, `pk`): add `SITUATIONS: all,5v5,pp,pk` under `env:` in
  `.github/workflows/update-data.yml`. Each situation adds 4 requests.
- **A past season or the playoffs:** Actions → Run workflow lets you enter a season (`20252026`)
  and stype (`3` = playoffs). Note that a manual run replaces the current files.
- **Default columns:** edit `DEFAULT_COLS` at the top of the script in `index.html`.
- **Run locally:** `NST_KEY=yourkey python scripts/fetch_nst.py`, then `python -m http.server`
  and open `http://localhost:8000`. Opening the file directly won't work, because browsers block
  `fetch()` from `file://`.

## Troubleshooting

- **"No table with a 'Player' column":** your key may still be awaiting approval, or NST changed
  its page layout. Open the Actions log to see which table failed.
- **Site shows "No data yet":** the workflow hasn't completed a successful run yet.

Data © Natural Stat Trick. Please keep the credit link in the footer, and keep the request
delay at a reasonable level.
