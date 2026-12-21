<p align="center"><img src="assets/icon.svg" alt="" width="128"></p>

<h1 align="center">arxiv_digest</h1>

Read the arXiv papers that matter to you, and skip the rest.

Set your own keywords, and this command-line tool will:

1. **fetch** the daily arXiv listing and score every paper against your keywords,
2. let you **review** the best matches and keep or drop each one,
3. **send** the papers you kept as an email digest.

It is a single Python file with no packages to install (Python 3.11+).

**Contents:** [Quick start](#quick-start) · [Commands](#commands) · [Reviewing](#reviewing-papers) · [Keywords](#keywords-and-scoring) · [Email](#sending-the-email) · [Past dates](#past-dates) · [Redoing a date](#redoing-a-date) · [More](#more)

## Quick start

```bash
git clone https://github.com/cosmos-in-us/arxiv_digest.git
cd arxiv_digest
cp config.example.toml config.toml
```

Open `config.toml` and set your arXiv categories and keywords. A higher number means more interesting:

```toml
[filter]
categories = ["astro-ph.GA", "astro-ph.CO"]
threshold = 4            # papers scoring at least this are shown for review

[keywords]
"dwarf galax" = 3
"tidal" = 1.5
```

Then, every day:

```bash
python3 arxiv_digest.py fetch      # get today's listing
python3 arxiv_digest.py review     # y = keep, n = drop
python3 arxiv_digest.py show -k    # see what you kept
```

To email the papers you kept, see [Sending the email](#sending-the-email).

Your settings (`config.toml`) and decisions (`arxiv_data/`) stay on your computer; git ignores both.

## Commands

| Command | What it does |
|---|---|
| `fetch` | get a listing and score it |
| `review` | keep or drop papers |
| `show` | list a date's papers (changes nothing) |
| `status` | count the papers per date: undecided, kept, dropped, not yet emailed |
| `add 2610.02583` | keep a paper that was not in any listing (`-d 10/26` to choose the date) |
| `digest` | build the email and save it as files, without sending |
| `send` | send the email, after a preview |
| `setup-mail` | set up your email account |
| `rescore` | recompute scores after changing keywords |
| `config` | see which settings each date was scored with |
| `remove` | delete a date fetched by mistake |

Add `-h` to any command to see its options. Dates can be written as `2026-10-26`, `10/26`, `today` or `yesterday`.

## Reviewing papers

`review` shows one paper at a time. Every decision is saved immediately, so you can stop whenever you like.

| Key | Action |
|---|---|
| `y` / `n` | keep / drop |
| `Enter` | skip (stays undecided) |
| `a` | show the full abstract |
| `o` | open the arXiv page |
| `l` | open the list view |
| `b` / `q` | back / quit |

Your keywords are highlighted in **yellow**. The **cyan** line shows key phrases picked out automatically.

| Option | Papers to review |
|---|---|
| `review` | undecided papers at or above the threshold |
| `review --all` | also those below the threshold |
| `review --low` | only those below the threshold |
| `review --redo -d 10/26` | also those you already decided |
| `review -l` | pick by number, e.g. `1 3 5-7` (**all others are dropped**) |

### List view

Press `l` during a review to see all the titles at once and decide many of them quickly.

```
▶ ✓   7.5  A paper you kept (Smith et al.)
  ✗   5.0  A paper you dropped (Lee & Kim)
  ·   4.5  A paper still to decide (Garcia et al.)
      1.0  A paper below the threshold (Chen)
```

| Key | Action |
|---|---|
| `↑` `↓` or `j` `k` | move (`PgUp` `PgDn` by page, `g` `G` to the top / bottom) |
| `Enter` | open that paper's review page |
| `y` / `n` | keep / drop |
| `Space` | select several papers; `y` / `n` then applies to all of them |
| `Y` / `N`, pressed twice | keep / drop **every undecided paper from here down** |
| `u` | undo |
| `h` | hide or show decided papers |
| `o` | open the arXiv page |
| `q`, `Esc` or `l` | back to the review |
| `Q` | quit |

> **Tip:** run `review --all`, look at the top few, press `l`, move to the first paper you don't care about, and press `N` `N`. The whole date is done.

### Looking back

`show` lists papers by score: ✓ kept, ✗ dropped, · undecided.

| Command | Shows |
|---|---|
| `show` | the most recent date |
| `show -d 12/14` | one date |
| `show -k` | only papers you kept |
| `show -k --days 7` | papers you kept in the last 7 days |
| `show -v` | also scores, matched keywords and links |

Narrow it down with `--low` (below the threshold), `-n 20` (top 20) or `--min 2` (score 2 or more). `· sent` marks papers already emailed.

<details>
<summary>About the automatic key phrases</summary>

- They are phrases of 1–3 words that are frequent in this abstract but rare in your other stored papers (TF-IDF). Text your keywords already match is skipped.
- They do not affect the score. If a useful one keeps showing up, add it to `[keywords]`.
- They improve as papers accumulate. In the first few days, common words can slip in.
- Set how many to show with `auto_keywords = 5` under `[review]` in `config.toml`, or for one run with `review --auto 3` (`--auto 0` = off).

</details>

## Keywords and scoring

A paper's score is the sum of:

| Match | Points |
|---|---|
| keyword in the abstract | its weight |
| keyword in the title | its weight × `title_weight` |
| author in `[authors]` | plus their weight |
| word in `[exclude]` | minus its weight |

Papers at or above `threshold` come up in `review`. If you get too many or too few, change the threshold or the weights, then run `rescore`. Your keep/drop decisions are not changed.

**Writing keywords**

- Upper and lower case are the same, and a keyword matches the **start of a word**: `"galax"` finds *galaxy* and *galaxies*.
- A space also matches a hyphen: `"dwarf galax"` finds *dwarf-galaxy*. Listing both spellings would count twice.
- For anything more precise, start with `re:` to use a regular expression.

<details>
<summary>Regular expression keywords</summary>

```toml
're:\b(IllustrisTNG|Illustris|TNG|Horizon|NewHorizon)(?! Telescope)' = 1.5   # TNG50, TNG500, TNG-Cluster, …
're:\b(RAMSES|ENZO|Enzo|ART|GAMMA|FLASH)\b(?!-(ray|RAY))' = 2             # code names, not "GAMMA-RAY"
're:(?i)(?<!star )(?<!globular )(?<!open )\bclusters?\b' = 3                  # galaxy clusters, not star clusters
```

- **Use single quotes.** In double quotes, TOML reads `\b` as a different character and the keyword silently never matches.
- They are case-sensitive. Put `(?i)` at the start to ignore case.
- `\b` = word boundary, `a|b` = either, `(?!…)` = not followed by, `(?<!…)` = not preceded by.
- Do not end a group with `|`: an empty alternative matches every paper.

</details>

## Sending the email

**1. Set up your account** (once, or again to change an address):

```bash
python3 arxiv_digest.py setup-mail
```

It asks for your address, the recipients and your password, and tests the login before saving anything. Gmail needs an [app password](https://myaccount.google.com/apppasswords) (this requires 2-step verification), not your normal password.

**2. Send yourself a test:**

```bash
python3 arxiv_digest.py send --test
```

**3. Send it:**

```bash
python3 arxiv_digest.py send --week
```

You always see the recipients and the full email first, and nothing is sent until you type `y`. The email lists your papers by date:

> **10/26/MON**
>
> * [[abs](https://arxiv.org/abs/2610.02583v1)][[pdf](https://arxiv.org/pdf/2610.02583v1)] DESI Interacting Dwarfs Survey: ... (Mićić & Kaviraj)
> * [[abs](https://arxiv.org/abs/2610.03300v1)][[pdf](https://arxiv.org/pdf/2610.03300v1)] Merger remnant in TXS 1033+026 - I: ... (Aditya et al.)

**Which papers are sent**

| Option | Papers you kept |
|---|---|
| *(none)* | all that were not sent yet |
| `--week` | Monday to Friday of the most recent stored week |
| `--week 12/16` | Monday to Friday of the week containing that date |
| `--days 7` | the last 7 days |
| `--from 10/26 --to 10/30` | a range of dates |

With a week or a range, papers you already sent are included again; add `--unsent-only` to leave them out. `digest` takes the same options.

To add a greeting or a signature, set `intro` and `signature` under `[mail]` in `config.toml`.

<details>
<summary>Using your own mail app, and where the password is kept</summary>

- `digest` saves the email in `arxiv_data/out/` as `.md`, `.html` and `.eml` (a draft your mail app can open). After sending it yourself, run `digest --mark-sent` so those papers are not sent again.
- `send --test` goes only to your own address, has `[TEST]` in the subject and does not mark papers as sent. If everything is already sent, it uses the most recent week.
- `setup-mail` saves the settings under `[mail]` in `config.toml` and the password in the macOS keychain. It picks a port that works (465 or 587).
- Running `setup-mail` again reuses the saved password as long as the sender stays the same. Use `--new-password` to replace it.
- On other systems the password is not saved. `send` asks for it, or reads it from the environment variable `ARXIV_DIGEST_SMTP_PASSWORD` (which comes first on a Mac too).

</details>

## Past dates

```bash
python3 arxiv_digest.py fetch -d 12/11     # one date
python3 arxiv_digest.py fetch --week       # every day of the past week
```

arXiv has no listing on weekends and holidays; the tool tells you and stores nothing.

<details>
<summary>Where the listings come from, and very old dates</summary>

| Date | Source |
|---|---|
| today's announcement | RSS (`rss.arxiv.org`) |
| past week (5 announcement days) | `arxiv.org/list/<category>/pastweek`, with abstracts from the arXiv API |
| older | `arxiv.org/catchup/<category>/<date>` |

The tool waits 3 seconds between requests to arXiv. A week takes one listing request per category plus about one API request per day.

If arXiv no longer serves a date, use that day's arXiv mailing or a saved RSS file:

```bash
python3 arxiv_digest.py fetch -f arxiv_mail_1026.eml -d 2026-10-26   # mailing (.eml / .txt)
python3 arxiv_digest.py fetch -f saved_feed.xml                       # saved RSS file
```

</details>

## Redoing a date

From the lightest change to the heaviest:

| What you want | Command | Your decisions |
|---|---|---|
| look at the day again | `show -d 12/14` | unchanged |
| pick more from below the threshold | `review --low -d 12/14` | new picks are added |
| go through your decisions again | `review --redo -d 12/14` | `Enter` keeps the old one |
| … including below the threshold | `review --redo --all -d 12/14` | `Enter` keeps the old one |
| apply new keywords or threshold | `rescore -d 12/14` | unchanged |
| apply them and decide again | `rescore --reset-decisions -d 12/14` | **cleared** |
| fetch again and start over | `fetch --reset -d 12/14` | **cleared** |
| delete the date | `remove -d 12/14` | **cleared** (can be restored) |

After `rescore` or `fetch --reset`, run `review -d 12/14`.

<details>
<summary>Details, and dates you already emailed</summary>

- `rescore` without `-d` applies to every stored date. Only undecided papers move above or below the threshold.
- `rescore --reset-decisions` asks first (`-y` to skip) and keeps the sent marks.
- `review --redo -l` keeps only the numbers you type and **marks all others as dropped**.
- If `fetch --reset` cannot get the listing again, your stored data is left untouched.
- `remove` moves the file to `arxiv_data/trash/`. Move it back to restore it.

**If the date was already emailed**

- Papers you sent are marked, and a plain `digest` or `send` leaves them out even if you keep them again.
- To send a date again, give a range: `send --from 12/14 --to 12/14`.
- `fetch --reset` and `remove` clear the sent marks, so papers you keep afterwards go into the next email.

</details>

## More

<details>
<summary>Fetch automatically every day</summary>

The new listing appears at midnight US Eastern (14:00 in Korea, 13:00 during US daylight saving time). Before that, `fetch` gets the previous day's listing and stores it under its own date.

Put only `fetch` in cron, and run `review` and `send` yourself. This example is for a computer on Korean time:

```cron
30 14 * * 2-6  cd /path/to/arxiv_digest && /usr/bin/python3 arxiv_digest.py fetch >> fetch.log 2>&1
```

cron may find an older Python than your terminal does; use the full path of a Python 3.11+ (`which python3`).

If most of a new listing is already stored under a nearby date, `fetch` warns you.

</details>

<details>
<summary>Which settings was a date scored with?</summary>

Each time papers are scored, the settings that affect scoring (`[filter]`, `[keywords]`, `[exclude]`, `[authors]`) are saved in `arxiv_data/configs/` under an ID, and the date remembers that ID. The same settings always give the same ID.

```bash
python3 arxiv_digest.py status            # ID per date; * = different from the current settings
python3 arxiv_digest.py config            # all saved settings and the dates that used them
python3 arxiv_digest.py config -d 10/26   # that date's settings, and what changed since (+ added, - removed, ~ changed)
python3 arxiv_digest.py config --show 3395498d > old.toml   # get old settings back as TOML
```

</details>

<details>
<summary>How the data is stored</summary>

`arxiv_data/days/YYYY-MM-DD.json` holds every paper fetched for that date: title, authors, abstract, score and status.

| Status | Meaning |
|---|---|
| `candidate` | undecided, at or above the threshold |
| `low` | undecided, below the threshold |
| `keep` / `drop` | your decision |

Papers you emailed also have a `sent` date.

</details>

## License

[MIT](LICENSE)

This is a personal project. It uses arXiv's public listings and is not affiliated with or endorsed by arXiv.
