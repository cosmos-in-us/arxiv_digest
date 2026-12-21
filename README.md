# arxiv_digest

A small command-line tool for keeping up with arXiv:

1. **fetch** a day's arXiv listing and **pre-filter** it with your own weighted keywords,
2. **review** the candidates and decide yourself what to keep,
3. turn the kept papers into a **per-date email digest** and send it.

Single Python file, standard library only (Python 3.11+).

```
10/26/MON

* [[abs](https://arxiv.org/abs/2610.02583v1)][[pdf](https://arxiv.org/pdf/2610.02583v1)] DESI Interacting Dwarfs Survey: ... (Mićić & Kaviraj)
* [[abs](https://arxiv.org/abs/2610.03300v1)][[pdf](https://arxiv.org/pdf/2610.03300v1)] Merger remnant in TXS 1033+026 - I: ... (Aditya et al.)
```

## Setup

```bash
cp config.example.toml config.toml   # then edit categories, keywords and mail settings
```

`config.toml` (your email settings) and `arxiv_data/` (your decisions) are listed in `.gitignore`.

## Daily workflow

```bash
python arxiv_digest.py fetch      # today's listing (rss.arxiv.org) → score → list candidates
python arxiv_digest.py review     # go through candidates: y (keep) / n (drop)
```

- `review -l` : pick from a numbered list in one go, e.g. `1 3 5-7` (**the rest are dropped**)
- `review --all` : also include papers below the threshold (to check you did not miss anything)
- `review --low` : only papers below the threshold, by score
- `review --redo -d 10/26` : include papers you already decided
- `show -d 12/14` : list a date's papers by score, one line each: `✓ title (authors)`, **read-only**
  (divider at the threshold; ✓ kept ✗ dropped · candidate). Long titles are shortened to fit the terminal.
  `--low` below threshold only, `-n 20` top 20, `--min 2` score ≥ 2, `-v` also show score, keywords and abs links
- `show --kept` (`-k`) : only the papers you kept (y). `show -k -d 12/14` for one date,
  `show -k --days 7` for every stored date in the last 7 days (with a total at the end). `· sent` marks papers already emailed.
- Keys in review: `y` keep, `n` drop, `Enter` skip (stays undecided), `a` full abstract, `o` open abs page, `l` list view, `b` back, `q` quit.
  Every decision is saved immediately.
- **List view** (`l` during review): a full-screen list of the queue, one line per paper: `score  title (authors)`.
  Green = kept, red = dropped, `·` = candidate, dimmed = below threshold.

  | Key | Action |
  |---|---|
  | `↑` `↓` / `j` `k`, `PgUp` `PgDn`, `g` `G` | move |
  | `Enter` | open that paper's review page |
  | `y` / `n` | keep / drop the paper (or every selected paper) |
  | `Space` | select / unselect (then `y` / `n` applies to the selection) |
  | `Y` / `N` (press twice) | keep / drop **every undecided paper from the cursor down** |
  | `u` | undo: back to its original state (candidate / below threshold) |
  | `h` | hide / show decided papers |
  | `o` | open abs page |
  | `q` / `Esc` / `l` | back to the paper you were reviewing · `Q` quit review |

  Changes are saved immediately. Papers you decided in the list are skipped when the one-by-one review moves on,
  so e.g. `review --all` → look at the top few → `l` → `N` `N` on the first uninteresting one finishes the date.
- Colours: in titles and abstracts **yellow** = your keywords. Below the title, a **cyan `key phrases:`** line shows automatic key phrases.
  - Key phrases are 1–3 word phrases that are frequent in this abstract but rare across all stored papers (TF-IDF), skipping text your keywords already matched.
  - Number per paper: `[review] auto_keywords = 5` in `config.toml`; just this run: `review --auto 3`; off: `--auto 0`.
  - Display only — they do not affect scoring. If one keeps showing up, add it to `[keywords]`.
  - With few stored papers (the first days) common words can slip in; it improves as papers accumulate.

Add a paper that was not in any listing: `python arxiv_digest.py add 2610.02583 -d 10/26`

### Past dates

Give `-d` and the listing for that date is looked up automatically.

| Date | Source |
|---|---|
| today's announcement | RSS (`rss.arxiv.org`) |
| past week (5 announcement days) | listing page `arxiv.org/list/<category>/pastweek` + abstracts from the arXiv API |
| older | arXiv catchup page `arxiv.org/catchup/<category>/<date>` |

```bash
python arxiv_digest.py fetch -d 12/11          # that day's listing
python arxiv_digest.py fetch --week            # every day of the past week at once
python arxiv_digest.py fetch --week --reset    # the past week, from scratch
```

- Dates without an announcement (weekends/holidays) are reported and nothing is stored.
- The tool waits 3 s between requests to arXiv. A week costs one listing request per category plus about one API request per day.
- If the catchup page does not serve a date that old, use that day's arXiv mailing instead:

```bash
python arxiv_digest.py fetch -f arxiv_mail_1026.eml -d 2026-10-26   # mailing (.eml / .txt)
python arxiv_digest.py fetch -f saved_feed.xml                       # a saved RSS file
```

## Redoing a date

From lightest to heaviest (examples use `-d 12/14`; `yesterday` etc. also work).

| What you want | Command | Existing keep/drop decisions |
|---|---|---|
| just look at the day again, by score | `show -d 12/14` | unchanged |
| pick more from papers below the threshold | `review --low -d 12/14` | unchanged (new picks are added) |
| go through everything you decided again | `review --redo -d 12/14` | re-decided (Enter keeps the old decision) |
| … including papers below the threshold | `review --redo --all -d 12/14` | re-decided |
| rescore the day after changing keywords / threshold | `rescore -d 12/14`, then `review -d 12/14` | unchanged (all scores recomputed; only undecided papers are re-split into candidate / below) |
| clear the decisions and re-split everything by the new scores | `rescore --reset-decisions -d 12/14`, then `review -d 12/14` | **cleared** (sent marks are kept) |
| fetch the listing again and start over | `fetch --reset -d 12/14`, then `review -d 12/14` | **cleared** |
| delete a date that was fetched by mistake | `remove -d 12/14` | **cleared** (kept in `arxiv_data/trash/`) |

- `review --redo -l` (numbered list) keeps only the numbers you type and **overwrites all others as dropped**.
- `fetch --reset` only works when the listing can be fetched again: today via RSS, the past week via the listing page,
  older dates via the catchup page or that day's mailing (`-f`). If it cannot be fetched, the stored data is left untouched.
- Today's listing appears in the RSS at midnight US Eastern (14:00 KST; 13:00 KST during US daylight saving time). Before that you get the previous day's listing.

**If the date was already emailed**

- Sent papers carry a sent mark. Re-deciding does not change the email that went out, and a paper marked kept again
  will not be in the next default `digest` / `send` because of the sent mark.
- To send a date again, give a range: `digest --from 12/14 --to 12/14` (a range includes already-sent papers).
- `fetch --reset` / `remove` also clear the sent marks, so papers you keep afterwards go into the next email.

## Building and sending the email

```bash
python arxiv_digest.py digest     # group unsent kept papers by date, print them and save files
python arxiv_digest.py send       # show the same content and send via SMTP only after you type y
```

- Authors: 1 author = surname, 2 = `A & B`, 3+ = `A et al.`
- `digest` writes `.md` (the text above), `.html` (email body with links) and `.eml` (a draft your mail client can open) to `arxiv_data/out/`.
- Sent papers are marked and left out of the next default `digest` / `send`. If you send from your own mail client, run `digest --mark-sent`.
- `send --test` : send the same email only to yourself (the `from` address; no `to` or `bcc`), with `[TEST]` in the subject. Papers are not marked as sent. Works with `--week` etc. If everything is already sent, it uses the most recent week.
- One week, Monday to Friday: `send --week` (the most recent stored week) or `send --week 12/16` (the week containing that date). Same for `digest`.
- Date range: `--week`, `--days 7`, `--from 10/26 --to 10/30` (a range also includes already-sent papers; add `--unsent-only` to skip them).
- `status` : per date, total / pending / below / kept / dropped / unsent (total = pending + below + kept + dropped; an `all` row when there are several dates)

### SMTP

```bash
python arxiv_digest.py setup-mail     # once, or again to change an address
```

It asks for your address, the recipients and the password, finds a port that works (465 or 587), tests the login,
and only then saves: the settings to `[mail]` in `config.toml`, the password to the macOS keychain. It sends nothing.
Running it again reuses the saved password as long as the sender stays the same; `--new-password` asks for a new one.

`send` looks for the password in the environment variable `ARXIV_DIGEST_SMTP_PASSWORD`, then in the keychain, and otherwise asks.
On other systems the password is not stored, so use the environment variable or type it. You can also edit `[mail]` by hand.

Gmail needs an **app password** (requires 2-step verification), not your account password.

## Scoring

- A keyword in the abstract adds its weight; in the title it adds `weight × title_weight`.
- Words under `[exclude]` subtract their weight; authors under `[authors]` add theirs.
- Papers with a total ≥ `threshold` become candidates. If there are too many or too few, tune the threshold or weights and rescore:
  - `rescore` : recompute every paper's score. Keep/drop decisions stay; only undecided papers are re-split into candidate / below.
  - `rescore --reset-decisions` : also clear keep/drop decisions and re-split everything (asks first; `-y` to skip).
  - without `-d DATE` it applies to every stored date.

Keyword syntax:

- plain keywords are case-insensitive and match the **start of a word**: `"galax"` matches galaxy, galaxies.
- a space also matches a hyphen: `"dwarf galax"` matches dwarf-galaxy.
- `re:` prefix = regular expression, **case-sensitive** (put `(?i)` at the start to ignore case). In TOML, use single quotes so `\b` stays as is:

```toml
're:\b(IllustrisTNG|Illustris|TNG|Horizon|NewHorizon)(?! Telescope)' = 1.5   # TNG50, TNG500, TNG-Cluster, …
're:\b(RAMSES|ENZO|Enzo|ART|GAMMA|FLASH)\b(?!-(ray|RAY))' = 2             # code names, not "GAMMA-RAY"
're:(?i)(?<!star )(?<!globular )(?<!open )\bclusters?\b' = 3                  # galaxy clusters, not star clusters
```

(`\b` = word boundary, `a|b` = either, `(?!…)` = not followed by, `(?<!…)` = not preceded by.
Do not end a group with `|` — an empty alternative matches every paper.)

## Config record per date

Each time `fetch` / `rescore` / `add` scores papers, the scoring part of the config (`[filter]` `[keywords]` `[exclude]` `[authors]`;
not `[mail]` or `[review]`) is saved as a snapshot in `arxiv_data/configs/<ID>.json`, and the date records which ID it used, with a history.
The ID is a hash of the content, so the same config gives the same ID and snapshots do not pile up.

```bash
python arxiv_digest.py status            # config ID per date, * if it differs from the current config
python arxiv_digest.py config            # snapshots and the dates each was used for
python arxiv_digest.py config -d 10/26   # config used that day, history, and the diff to the current config (+ added, - removed, ~ changed)
python arxiv_digest.py config --show 3395498d > old.toml   # print an old config as TOML (paste into config.toml to go back)
```

To bring an old date in line with new keywords: `rescore -d DATE` (all scores recomputed, decisions kept).
To re-decide as well: `rescore --reset-decisions -d DATE`.

## Fetching automatically (optional)

The RSS switches to the new listing at midnight US Eastern (in Korea: around 14:00 KST Tue–Sat, 13:00 during US daylight saving time).
Fetching earlier gives the previous day's listing, stored under its own date. Put only `fetch` in cron and do review/send by hand:

```cron
30 14 * * 2-6  cd /path/to/arxiv_digest && /usr/bin/python3 arxiv_digest.py fetch >> fetch.log 2>&1
```

(The example is for a machine on Korean time; adjust it to yours.)

If a date was fetched by mistake, `remove -d DATE` deletes it (moved to `arxiv_data/trash/`, so it can be restored).
If most of a new listing is already stored under another nearby date, `fetch` warns you.

## Data

`arxiv_data/days/YYYY-MM-DD.json` holds every paper fetched for that date (title, authors, abstract, score, status).
Status: `candidate` (undecided, at/above threshold) / `low` (undecided, below threshold) / `keep` / `drop`; sent papers carry a `sent` date.
