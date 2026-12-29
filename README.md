# leadradar

A local job-lead radar in a single dependency-free Python file. It pulls public
remote-job feeds, scores every posting against your skill profile, tracks
application status like a tiny CRM, drafts tailored proposal pitches through
[Drox](https://github.com/Autshow/drox) (with a deterministic template fallback),
and renders a static HTML dashboard.

Zero install, zero API keys required for fetching, stdlib Python + SQLite only.

## Quick start

```bash
leadradar init                      # writes ~/.config/leadradar/leadradar.json + db
leadradar fetch                     # pull Remote OK, Remotive, We Work Remotely
leadradar list                      # top leads (score >= 15)
leadradar list --min-score 30       # strong matches only
leadradar show 7                    # details for lead #7
leadradar status 7 applied --note "sent proposal"
leadradar pitch 7                   # draft a proposal via Drox (or template fallback)
leadradar report --open             # static HTML dashboard
leadradar stats                     # counts by status / source
```

Or run it straight from the repo without linking it onto `PATH`:

```bash
python3 leadradar.py --help
python3 leadradar.py --config /tmp/leadradar.json --db /tmp/radar.db fetch
```

## Sources

| Source | Endpoint | Notes |
|---|---|---|
| Remote OK | `https://remoteok.com/api` | Public JSON API; attribution + link-back shown in report footer |
| Remotive | `https://remotive.com/api/remote-jobs?limit=100` | Public JSON API |
| We Work Remotely | `https://weworkremotely.com/remote-jobs.rss` | Public RSS feed |

Each source can be toggled in config (`"sources": {"remoteok": true, ...}`), and
`leadradar fetch --source remotive` limits a run to one. Only public feeds are
used — no scraping of sites that forbid it.

## Commands

| Command | What it does |
|---|---|
| `leadradar init [--force]` | Write default config and create the SQLite ledger |
| `leadradar fetch [--source S] [--limit N] [--json]` | Pull feeds, score, dedupe, store |
| `leadradar list [--min-score N] [--status S] [--source S] [--limit N] [--json]` | List leads ranked by score |
| `leadradar show <id> [--full]` | Full details, matched terms, notes, pitch |
| `leadradar status <id> <new\|saved\|applied\|rejected\|ignored> [--note TEXT]` | Update application status |
| `leadradar pitch <id> [--no-llm]` | Draft + save a proposal using Drox, or local template |
| `leadradar report [--out PATH] [--limit N] [--open]` | Render the static HTML dashboard |
| `leadradar stats [--json]` | Totals by status, source, score |

Global flags go before the subcommand: `leadradar --config PATH --db PATH <command>`.
`LEADRADAR_CONFIG` overrides the config path. `DROX_API_KEY` is sent as a Bearer
token when set. `--version` prints `1.0.0`.

## How scoring works

`score_lead()` in `leadradar.py` is a transparent keyword model driven entirely
by the `profile` block in config:

- `weights`: term -> points. A hit in the job **title** counts double, in
  **tags** 1.4x, in the **description** 0.8x.
- `skills`: extra plain keywords worth a smaller bonus if they hit.
- `title_boost`: bonus points when a word appears in the title (engineer,
  automation, python, ...).
- `location_allow` / `location_block`: +3 for "anywhere/worldwide/remote/...",
  -6 for "us only/onsite/...".
- `exclude`: roles containing these phrases are skipped at fetch time
  (e.g. `sales engineer`, `commission only`).
- Final score is clamped to 0–100 and stored with the top matched terms.

Tune the profile once; every run re-scores new postings.

## Pitch drafting

`leadradar pitch <id>` sends the lead summary plus your profile/portfolio to
Drox at `drox_url` using `drox_model` (default `flint`: fast non-reasoning; `auto` can pick a slow reasoner), asking for a 90–140 word
honest proposal. The result is saved on the lead (`pitch`, `pitched_at`).
If Drox is unreachable or returns an error, it falls back to a template built
from the lead and your recent projects — no crash, no lost work. Use `--no-llm`
to skip Drox explicitly.

## Files

| Path | Purpose |
|---|---|
| `leadradar.py` | The whole application (CLI, fetchers, scorer, ledger, report, pitch) |
| `leadradar.example.json` | Default config with the scoring profile |
| `test_leadradar.py` | Offline unittest suite (fixtures + mock Drox) |
| `~/leadradar` repo | Source, tests, docs |
| `~/.config/leadradar/leadradar.json` | Local config (db path, profile, sources) |
| `~/.local/share/leadradar/leadradar.db` | SQLite ledger (leads, statuses, notes, pitches) |
| `~/.local/share/leadradar/report.html` | Static dashboard |

`.gitignore` keeps local config, the SQLite ledger, and `.env` out of git.

## Tests

```bash
cd ~/leadradar && python3 -m unittest test_leadradar
```

16 offline tests cover parsing all three sources, HTML stripping, scoring,
exclusions, location bonuses, dedupe/upsert preserving status, list filters,
template and mock-Drox pitches, fallback when Drox is down, report escaping,
the end-to-end fixture fetch, and the CLI.

## Roadmap / sibling ideas

- **Docdrop** — turn PDFs/scans/screenshots into clean searchable Markdown.
- **Flow Vault** — turn the `~/n8n-workflows` folder into a documented,
  parameterized template catalog with a linter for missing error handling.
- **Follow-up view** — flag `applied` leads with no update after N days.
- **HTML/JSON feed adapters** — HN "Who is hiring" via Algolia API, Himalayas,
  Jobicy, Arbeitnow.
- **Scheduled fetch** — cron/systemd timer + desktop notification on new 40+ leads.
- **Pitch variants** — short DM, email, and Upwork-style versions per lead.

## License

MIT-style: use it, fork it, link back to the sources.
