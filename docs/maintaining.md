# Maintaining the archive

The `rimworld-logs-db` command builds the archive. It lists the public gists under `HugsLibRecordKeeper`, downloads each log once, packs a week of logs into Parquet, uploads the files to an R2 bucket, and records one row per log in a Supabase table.

You only need this page to maintain the archive or to work on the code. To query it, the [main README](../README.md) is enough.

## Setting up

The code is a Python package managed with [uv](https://docs.astral.sh/uv/). From a clone of this repo:

```
uv sync
```

That creates `.venv` with the package, its two dependencies (`pyarrow` and `boto3`) and the tools for testing and linting, at the versions pinned in `uv.lock`. It needs Python 3.11 or newer, which uv downloads if the machine has none. Every command on this page goes through `uv run`, which uses that environment.

Building the archive also needs three things outside the repo:

- A GitHub token for listing gists. It is read from `GITHUB_TOKEN` or `GH_TOKEN`, or from the `gh` CLI if you are signed in.
- An R2 bucket and an API token with "Object Read & Write" on it.
- A Supabase project with [sql/supabase-schema.sql](../sql/supabase-schema.sql) applied, and its secret key.

## How the repo is laid out

| Path | Holds |
|---|---|
| `src/rimworld_logs_db/` | the package |
| `tests/` | the test suite, which needs no network and no keys |
| `scripts/` | four checks that run against the real bucket or real packed files, and the one-time modlists backfill |
| `sql/` | `views.sql` for readers, `supabase-schema.sql` for the Supabase project |
| `docs/` | this page, the table and query references, and the architecture diagram |
| `pyproject.toml`, `uv.lock` | the package's metadata, dependencies and tool settings |
| `.github/workflows/tests.yml` | the lint and test run GitHub starts on every push |

The package has one module per step of the pipeline:

| Module | What it does |
|---|---|
| `listing.py` | `index`: lists the gists into the local index |
| `download.py` | `fetch`: downloads each log once |
| `parsing.py` | reads the mod list, game version and Harmony patches off a log |
| `packing.py` | `pack`: writes a finished week as Parquet |
| `bucket.py` | `push`: uploads a week to R2 and drops the local copy |
| `log_index.py` | `log-index`: writes the file with one row per log |
| `supabase.py` | Supabase's REST interface, and the `removed_logs` table |
| `removal.py` | `remove`: takes one log out |
| `pipeline.py` | `run`, which chains the steps week by week, and `status` |
| `repos.py` | `repos`: matches the archive's mods to their GitHub repositories, as the `mod_repos` table |
| `identify.py` | `identify`: reads each mod's Workshop ids and DLLs off the logs in the bucket |
| `reparse.py` | `reparse`: reads packed logs' mod lists again after a fix to the parser |
| `workshop.py` | `workshop`: loads the logs' Workshop ids into Supabase's `mods` schema, with Steam's record of each item; `new-items`: asks about the newest again |
| `co_creators.py` | `co-creators`: asks Steam which accounts co-created each Workshop item |
| `backfill.py` | gives each part uploaded before modlists files existed its modlists file, run once by `scripts/backfill_modlists.py` |

Six smaller modules support those: `links.py` (a copy of rim-sentinel's rules for the links in a description), `index_db.py` (the local SQLite index), `layout.py` (where files live on disk and in the bucket), `settings.py` (names, defaults and the env file), `common.py` (messages, timestamps and errors) and `cli.py` (the command line).

Each module opens with a note on why its step works the way it does, so that is the place to start reading. `parsing.py` imports nothing outside the standard library and is the part most likely to be useful on its own.

## The env file

Keys are read from `~/.config/rimworld-logs-db/env`, or from the path in `RIMWORLD_LOGS_DB_ENV`. One `KEY=value` per line, no quotes:

```
R2_ENDPOINT=https://<account id>.eu.r2.cloudflarestorage.com
R2_BUCKET=hugslib-logs
R2_ACCESS_KEY_ID=
R2_SECRET_ACCESS_KEY=
SUPABASE_URL=https://<project ref>.supabase.co
SUPABASE_SECRET_KEY=
STEAM_ENV=
```

`STEAM_ENV` is optional: the path of an env file that holds `STEAM_API_KEY`, a Steam Web API key. On rimpi it names rim-sentinel's (`~/.config/rim-sentinel/env`), so there is one copy of the key. `STEAM_API_KEY` can be set here instead. The creator names in `workshop` use it, and are skipped without one; `pull` needs it.

A bucket created in R2's EU jurisdiction is served only from the `.eu.` host. Through the default host, `https://<account id>.r2.cloudflarestorage.com`, every call to it returns "access denied".

`uv run python scripts/check_credentials.py` confirms the keys work without printing them.

## Commands

| Command | What it does |
|---|---|
| `uv run rimworld-logs-db index --since 2024-11-18` | Lists uploads back to a date into the local index. |
| `uv run rimworld-logs-db index --new` | Lists only uploads newer than the index already holds. Saves nothing if it is cut short. |
| `uv run rimworld-logs-db run` | For each week, newest first: download, pack, upload, bring the log index up to date. |
| `uv run rimworld-logs-db run --weeks 4` | The same, stopping after four weeks. |
| `uv run rimworld-logs-db run --since 2026-05-19` | The same, leaving weeks older than the one containing that date. A restart keeps the same bound. |
| `uv run rimworld-logs-db remove <gist link>` | Takes one log out of the archive. See below. |
| `uv run rimworld-logs-db status` | Counts by state, and what is waiting to upload. |
| `uv run rimworld-logs-db log-index` | Writes the bucket's log index again if it is out of date. See below. |
| `uv run rimworld-logs-db repos --code-search all --push` | Rebuilds the `mod_repos` table and uploads it. Code search makes a full run take more than a day. See [repos.md](repos.md). |
| `uv run rimworld-logs-db identify` | Reads each mod's Workshop ids and DLLs off the parts not yet read. See below. |
| `uv run rimworld-logs-db reparse` | Reads the mod lists of parts made by an older parser again. See below. |
| `uv run rimworld-logs-db workshop` | Loads the Workshop id pairs into Supabase and asks Steam about their items. See below. |
| `uv run rimworld-logs-db new-items` | Asks Steam again about the items of the last two weeks, the newest most often. See below. |
| `uv run rimworld-logs-db co-creators` | Asks Steam which accounts co-created each item, a seventh of the accounts a day. See below. |

`run` chains four steps that also exist as commands of their own, for redoing one by hand: `fetch`, `pack`, `push` and `log-index`. Every command resumes where an earlier one stopped. The week still in progress is skipped, because uploads are still arriving for it.

`uv run rimworld-logs-db <command> --help` lists a command's options. `uv run python -m rimworld_logs_db` is the same program.

## Pace

**Downloads** go to GitHub's raw file host without a token, at 6 requests a second by default (`--rps`). A 403 or 429 pauses every download for the time the response asks, and five refusals in a row end the run. One week of 2,123 logs took 7 minutes from download to upload.

**Failed downloads** are tried again by later runs, up to five runs in all; `fetch --retry-errors` queues them again after that. When ten downloads fail before the first one works, the cause is the machine, the network or the host, so the run stops, leaves the logs in the queue, prints the commonest error and exits with code 3.

**Listing** is slower than it looks. A list request for this account takes about 10 seconds, and GitHub's secondary rate limit allows about 90 seconds of request time a minute, so pages are read one at a time. Two years is about 2,450 pages. The listing and a `run` can work at the same time: both go newest first, and the listing stays ahead.

**A listing that is cut short** ends with exit code 1 and `RESULT index failed`, `interrupted` or `incomplete`. What to do next depends on the kind:

- `index --new` stops at the first page with nothing new, so a page saved without the ones after it would hide them from every later `--new`. It saves nothing until it gets to that page. Run it again and it starts over. `--max-pages` counts as cutting it short when the limit comes first.
- `index --since` saves each page as it goes. Finish it with the same `--since` and `--start-page` set to the `last_page` it printed, or to 1 if that is 0, before the next `--new`. Uploads that arrive in between only move older ones to later pages, so none are missed. A walk that `--max-pages` ended needs the same, although it ends with `RESULT index ok`.

## What stays on disk

Everything local lives in one data folder, `~/.local/share/rimworld-logs-db` unless `--data` or `RIMWORLD_LOGS_DB_DATA` says otherwise.

- `index.sqlite` is the working state: every gist, how far it has got, and the dictionary that gives each Harmony patch its number. `run` copies it to `state/index.sqlite` in the bucket every eight weeks and when it finishes.
- `staging/`, `shards/`, `modlists/` and `patches/` hold one week while it is being processed. After the upload is checked against the file sizes, they are deleted. `staging/` can be a link to another folder, and on rimpi it links into `/dev/shm`, which is memory and is emptied by a restart. `fetch` creates the folder it links to when that is missing.

A log is compressed as it arrives and is never written to disk as plain text.

The index's tables, and where their values end up in the bucket's views ([tables.md](tables.md)):

```mermaid
erDiagram
  parts ||--o{ gists : "holds"
  gists ||--o| facts : "parsed into"
  gists ||--o| removed : "may be"
  gists {
    text id PK "gist id, logs.id"
    text created_at
    text week
    integer size
    text raw_url
    text uploader
    text state "pending, fetched, packed, too_large, gone, error, removed"
    integer http_status
    integer bytes
    text sha256
    integer attempts
    text fetched_at
    text shard FK
    text error
    integer log_no "logs.hugslib_log_id"
    integer synced "1 when the log index holds it"
  }
  facts {
    text id PK
    text game_version
    integer game_rev
    integer mod_count
    text dlcs
    integer trimmed
    integer line_count
    integer utf8_ok
  }
  parts {
    text shard PK
    integer logs
    text uploaded_at
    integer parser "parsing.PARSER when its mod lists were read; empty means 1"
  }
  removed {
    text id PK
    text removed_at
    text sha256
  }
  patch_ids {
    integer key PK
    integer id "HarmonyPatches.HarmonyPatchId"
  }
  namespace_ids {
    text name PK
    integer id "HarmonyPatchNamespaces.HarmonyPatchNamespaceId"
  }
```

`patch_ids` and `namespace_ids` stand alone in the index: they are the dictionaries that number each patch and namespace, and those numbers are the ids in the bucket's patch tables.

## What it writes to the bucket

```
logs/week=2026-W46/part-000.parquet
modlists/week=2026-W46/part-000.parquet
patches/HugslibLogs/week=2026-W46/part-000.parquet
patches/ActivePatches/week=2026-W46/part-000.parquet
patches/HarmonyPatches/week=2026-W46/part-000.parquet
patches/HarmonyPatchNamespaces/week=2026-W46/part-000.parquet
state/index.sqlite
repos/mod_repos.parquet
identify/workshop_ids/week=2026-W46/part-000.parquet
identify/assemblies/week=2026-W46/part-000.parquet
```

A week normally has one part. A second part appears when logs for that week are fetched later, for example after retrying failed downloads.

`modlists` repeats each log's mod list, DLC, game version and upload time from `logs`, adds the name each mod was printed under, and leaves out the text. `logs` keeps 64 logs to a row group, so a text search can skip to the logs it wants, and that cuts its `mods` column into about 4,000 pieces, each a request of its own. `modlists` keeps up to 2,048 logs to a row group, so reading every mod list takes about 250 requests.

## Reading Workshop ids and DLLs off the logs

`identify` reads every log's text in the bucket and writes the two files behind `mod_workshop_ids` and `mod_assemblies` for each part. It is not part of `run`. Run it again whenever you want the new parts read: a part is skipped when its two files were made from the logs file now in the bucket, by the current rules. They record that logs file's ETag, so a part that `remove` has rewritten is read again. The files hold counts and days, and no log ids.

It never opens `index.sqlite` and changes no other file, so it can run beside the daily job. On a machine with other work, name the systemd user units it should give way to, and it waits between two row groups while one of them runs:

```
uv run rimworld-logs-db identify --yield-to rimworld-logs-db-daily.service
```

## Loading the Workshop ids into Supabase

`workshop` sums the bucket's `identify/workshop_ids` files into one row per packageId, Workshop id and kind of evidence, and loads them into `mods.log_workshop_ids`, in the `mods` schema rim-sentinel made in the same Supabase project. Each load replaces the table: rows go up stamped with the load's time, then rows with an older stamp, pairs no log shows any more, are deleted. A load that reads no pairs at all stops before anything is sent.

It then asks Steam's keyless GetPublishedFileDetails about each of those Workshop ids and each item in rim-sentinel's `mods.items`, some of which are in no log, and about every item already in `mods.workshop_items`, which holds the whole Workshop once `pull` has run, 100 a call and a second apart. It writes what Steam publishes about the item to `mods.workshop_items`: title, creator, dates, the version it serves, size, the banned mark, its Workshop tags, its description and the links in it, the address of its preview picture, and how many accounts subscribe to it now. The description is the author's text in Steam's markup, so whatever shows it must escape it. The picture is not copied: the address is on Steam's servers. An item asked about within `--refresh-after` days (7) is skipped, so a run that stops is started again and goes on where it left off. The rest go in order of need: ids never asked about first, then the longest unchecked, so `--limit` spreads the refresh over days and a mod new to the logs is asked about the day it appears. Rows are refreshed, never removed for age. Steam answers 9 for a deleted, private or friends-only item; that writes the result alone, and a row that had a title keeps it.

Last, it names the items' creators. Steam's record of an item gives only the creator's Steam id, so `creators.py` asks ISteamUser/GetPlayerSummaries for the accounts' names, 100 a call and a second apart, and writes each name to every item of that account (`creator_name`, with `name_checked_at`). That call needs a Steam key (`STEAM_ENV`, above). An account is due when one of its items has no check yet or its last check is over seven days old. An account Steam no longer returns keeps the name it had. `mods.known_items.creator_name` takes the name from rim-sentinel's `mods.creators` when it has one, else from here. The step prints its own `RESULT creators` line, and is left for the next run when the item step stopped early.

`mods.log_workshop_ids` and the views `mods.known_packages` and `mods.known_items` are made by `sql/mods-from-logs.sql`, applied in the SQL editor. `mods.workshop_items` is made by a migration of rim-sentinel's (`20261223230000_one_mods_table.sql`), which writes it too: the database keeps the later of two readings, by `checked_at`, and a null never replaces a value. rim-sentinel's own list, `mods.items`, stays apart on purpose: rim-sentinel reads that table back, queues a scan of any item whose stored version differs from Steam's, and skips an id already there when it looks for items it missed, so a row written from here would start or stop its scans. Nothing here writes it.

Both views cover the whole Workshop, and Supabase stops a statement after about 8 seconds, so how a reader asks matters. Look mods up by `workshop_id`, `package_id` or `creator`. Read a whole view in pages from the last row read, not by `offset`, which reads every earlier row again: `workshop_id=gt.<id>&order=workshop_id&limit=1000` for `known_items`. `known_packages` can have several rows for one item, so a page there starts after the last `workshop_id` and `package_id` together: `workshop_id=gte.<id>&or=(workshop_id.gt.<id>,package_id.gt.<package>)&order=workshop_id,package_id&limit=1000`. A search on part of a title still reads the whole table. The comment above the views in the SQL file says what keeps them fast.

Run `identify` first, so the pairs include the newest parts. It needs no index, so it can run anywhere the env file is; on rimpi, let it give way to the other jobs:

```
uv run rimworld-logs-db workshop --yield-to rim-sentinel.service --yield-to rimworld-logs-db-daily.service
```

`--dry-run` reads the pairs and Supabase's `checked_at` column and says how many items are due, writing nothing.

On rimpi both steps run at the end of the daily job, after `run`: `identify` reads the day's new part, and `workshop --limit 12000` reloads the pairs and asks Steam about at most 12,000 items, 120 calls. At 7 days a full refresh of the Workshop's 71,000 or so items needs about 10,200 a day, so the cap leaves room for new mods and for catching up. `pull` checks every item at once, so they all fall due together a week later and that round takes six days. This refresh does not reach what only `pull` reads: required items, content marks and About.xml. `scripts/rimpi-daily.sh` is the job as installed there.

When the daily job fails while listing, fetching, packing or archiving, `scripts/rimworld-logs-db-daily.service` starts it again 30 minutes later, up to five starts in 12 hours, and shows it as failed only after the last one. When `identify` or `workshop` fails, the job exits with status 10 and is not started again: the logs are archived by then, and the next day's run does what was left. Starts by hand count towards the five; `systemctl --user reset-failed rimworld-logs-db-daily.service` clears the count. Between two tries the service still reads as running, so a command that yields to it waits.

A column added to `workshop_items` fills in as each item is asked again. To fill it at once, run `workshop --refresh-after 0` (with the same `--yield-to`), which asks about every item, about 710 calls; tags were added this way, and so were the description, preview address and subscriber count. The tags carry the game versions authors mark (`1.6`, `1.7`), and `mods.known_items.game_versions` uses them for items whose About.xml rim-sentinel has not read. `mods.known_items.translation` likewise takes rim-sentinel's verdict from the item's files when it has one, else the Translation tag. rim-sentinel's migration must be in place before `sql/mods-from-logs.sql` is run again. A null in `content_descriptors`, Steam's marks for mature content, means not known.

## Asking about new items again

An item's record is first read minutes after its upload, when it has next to no subscribers, and `workshop` comes back to it after a week. Of the items of 24 to 31 December 2026, 43% had at least ten more subscribers than the table said and at least twice as many. `new-items` closes that gap. It asks Steam about the items published in the last three days whenever their last answer is 2.5 hours old, and about those of the last two weeks when it is 20 hours old (`NEW_ITEMS`). After two weeks the weekly refresh is enough.

It goes by `checked_at` alone, so it needs no list of its own, a missed run is made up for by the next, and `workshop` has nothing left to do for an item asked about here. It finds the new items by reading `mods.workshop_items` from the highest Workshop id down until a page of 1,000 is older than two weeks, because Steam hands out ids in order and the table has no index by date. That is five or six pages, about 75 KB packed. It writes the same row as `workshop` and no other table.

On rimpi it is a job of its own, every three hours from 02:40 UTC: `scripts/rimworld-logs-db-new-items.service` and `.timer`, with `new-items.log` beside `run.log`. `--dry-run` says how many items are due and writes nothing.

## Reading co-creators

Steam's record of an item names only the account that owns it. `co-creators` asks for each account's files instead (IPublishedFileService/GetUserFiles, up to 500 ids a call), which include those it co-created, and writes the other accounts of each item to `mods.workshop_items.co_creators`. The Workshop page lists them all, but it refused a trial that read one page a second. It needs the Steam key, and rim-sentinel's migration `20261225200000_co_creators.sql` in place first.

About 19,000 accounts are asked, about a call each. A daily run asks the seventh whose day it is, some 25 minutes; `--all` asks everyone, for the first run, and takes about three hours. The accounts with the most subscribers come first. Only items whose list changed are written. An account that shows no files takes no credit away, because a hidden profile answers like an empty one. A co-creator who has never published anything of their own is not known here, so it is never asked and stays missing.

On rimpi it is a job of its own, at 02:00 UTC so that the nightly numbers do not wait for it: `scripts/rimworld-logs-db-co-creators.service` and `.timer`, with `co-creators.log` beside `run.log`.

## Reading the whole Workshop

`pull` reads every RimWorld item on the Workshop, about 71,000, from Steam. It has two steps, and each takes up where an earlier run stopped.

1. **List.** IPublishedFileService/QueryFiles returns the whole Workshop, 100 items a page, with the same facts `workshop` gets, and each item becomes a row of `mods.workshop_items`. The list also gives the item's required items, the Workshop ids its author picked on the Steam page (`required_items`). It gives Steam's marks for mature content too, by number (`content_descriptors`; the SQL file lists them). Steam leaves that field out of an item with no marks, so an item without it is stored with an empty list. `workshop` gets neither column, so they are as of the last `pull`. They can differ from `dependencies`, which is what About.xml declares. `mods.known_items` shows them for every item, rim-sentinel's included. Items in the table that the list left out (unlisted, hidden or deleted) are then asked about by id. The list has to reach 98% of the total Steam states, or the step stops and says so.
2. **Read.** Each item whose current version was not read yet goes to the Workshop reader, which returns the version's file list and its About/About.xml. What About.xml says goes to the item's row (`package_id`, `about_name`, `supported_versions` and the rest). The file list, with each file's size and SHA-1, goes to the bucket as `workshop_files/<run>-<part>.parquet`, 1,000 items to a file. The file goes up first, so a row that says it was read always has its file list. No other file of a mod is fetched. `dependencies` names every mod it asks for on any game version, and `dependencies_by_version` what it asks for on each, by the game's rule: a version's own list takes the place of the general one.

The creators' names are filled in last, as `workshop` does.

A row of `workshop_items` therefore no longer means that a log named the item; `log_workshop_ids` says that, and `mods.known_items.source` reads `workshop` for an item no log shows.

The reader is a small C# program in `reader/`, built on SteamKit2. It logs in to Steam once, anonymously, and keeps that login for the whole run, because Steam limits logins per address and rim-sentinel needs them. Build it where the .NET SDK is and copy `build/workshop-reader` to the same place on the machine that runs `pull`, which needs only the .NET runtime (9 or later):

```
dotnet publish reader/workshop-reader.csproj -c Release -o build/workshop-reader
```

`DOTNET` and `WORKSHOP_READER` in the env file name another runtime or build.

Try it first with a trial, which lists the Workshop, reads that many items picked at random, and writes to a new folder only, never to Supabase or the bucket:

```
uv run rimworld-logs-db pull --yield-to rim-sentinel.service --sample 2000 --out ~/pull-trial
```

Then the full run, once `sql/mods-from-logs.sql` is applied:

```
uv run rimworld-logs-db pull --yield-to rim-sentinel.service --yield-to rimworld-logs-db-daily.service
```

An item that could not be read is counted as failed and is due again on the next run, except one Steam denies access to or no longer has: its row says `refused` in `about_parse`, and it is due again when its author updates it. When over half of a batch fails, the run stops: that is Steam, not the items. It also stops when the whole database is bigger than 450 MB (`--max-database-mb`), which it looks up about once a minute, because rim-sentinel writes to the same project and Supabase's free plan makes one read-only at 500 MB. A run cut off between a part's file and its rows reads those items again and writes a second file for them, so count files by distinct `workshop_id`, `hcontent` and `path`.

### Reading again what mods need

`dependencies_by_version` came after the first full run, and `dependencies` cannot be split by version afterwards, so it is null on rows read before it. The first `pull` after a mod's next update fills it in; the daily job does not run `pull`. To fill in the rest, run `pull` with `--requirements`, which adds every mod that asks for another and has no such value yet, about 36,000 at first:

```
uv run rimworld-logs-db pull --skip-list --requirements --yield-to rim-sentinel.service --yield-to rimworld-logs-db-daily.service
```

A run that stops is started the same way, and `--limit` splits it over days. It writes those mods' file lists to the bucket a second time, which the count by distinct columns above allows for. rim-sentinel's migration `20261225140000_dependencies_by_version.sql` must be live before this code runs `pull`, with or without the option: without the column it stops at the start.

## The log index

`index/log_index.parquet` in the bucket has one row per log, sorted by gist id: the columns of the `logs` files without the mod list, the text and `utf8_ok`, plus `shard`, the part that holds the text. It is about 20 MB. Readers see it as the `log_index` view.

It is written whole from `index.sqlite`, never edited. `run` checks it after each upload, `remove` and `reparse` when they finish, and `log-index` on its own. Each writes it again only when a log has been added, removed or corrected since, or when the bucket has no such file. `gists.synced` keeps track: it is 1 for the logs the file in the bucket holds, and it changes only after the upload was checked.

## Reading the mod lists again after a parser fix

A log's mod list is read when its week is packed, and kept in the part's `logs` and `modlists` files, the index's `facts` and the bucket's log index. When a change to `parsing.py` makes `parse_log` read lists differently, raise `PARSER` there. `reparse` then reads every part packed by an older parser again and corrects all four.

1. Deploy the new code between runs, so the parts packed from then on are right.
2. `uv run rimworld-logs-db reparse --limit 1`, on the machine that holds the index. It takes `--yield-to` as `identify` does.
3. `uv run rimworld-logs-db reparse`. A run that stops is started the same way, and goes on with the parts it has not done.
4. `uv run rimworld-logs-db identify`. The rewritten logs files have new ETags, so it reads those parts again. Its tables stay right until then.
5. `uv run python scripts/check_bucket.py`.

A rewritten logs file is compared with the old one before it replaces it: every column but `mods`, `mod_count` and `dlcs` must be unchanged, and no list may lose or reorder a mod it had. A part is downloaded whole to the system's temporary folder, up to about 180 MB, and its two new files are written beside it.

It can run beside the daily job, which only adds parts. Never run it at the same time as `remove`: a log removed in the seconds between its last check and its upload would be back in the part.

## Giving old parts a modlists file

Parts packed before modlists files existed have five files. `scripts/backfill_modlists.py` builds each one's from its logs file in the bucket, reading the mods' names from the log text again, and uploads it. It reads about 8.9 GB once and writes nothing larger than one modlists file to disk. Running it again skips the parts that have one.

1. Stop the run and let it exit. Check with `status` that no part is waiting to upload: a part packed by the old code has five files on disk, and `push` refuses a part with a file missing.
2. Deploy the new code.
3. `uv run python scripts/backfill_modlists.py`. It ends with `RESULT backfill ok`, or stops without uploading the part it was on.
4. `uv run python scripts/check_bucket.py`, which checks that every part has its six files and that both files of a part list the same logs with the same mods.

Never run it at the same time as `remove`. A log removed after the backfill read its part and before it uploaded the file would be back in that part's modlists file. A part the backfill has not reached yet has no modlists file to rewrite, and `remove` says so and goes on.

## One machine builds the archive

Log numbers, Harmony patch ids and part names all come from `index.sqlite`. A second index, whether a new one or an old copy, would hand out the same ones again and write its parts over the first one's. Two checks stop that:

- `run`, `push` and `remove` first compare the parts in the bucket with the parts the index knows. If the bucket holds a part the index has no record of, the command stops before it writes anything and names the newest such part.
- `push` never replaces an object in the bucket unless it has the same size as the file it packed. That happens only when an earlier push of the same part was cut short.

To move the work to another machine:

1. Stop the run on the old machine and wait for it to exit.
2. Copy `index.sqlite` from its data folder into the new machine's. If the old machine is gone, download `state/index.sqlite` from the bucket.
3. Copy the env file, and set the old machine's index aside so nothing uses it by mistake.

A backup that is older than the newest part in the bucket is refused by the first check, like any other index that is behind. On a machine that might be lost, run with `--backup-every 1`, so the backup is written after every week.

## Removing a log

When someone asks for their log to be taken out, pass its link or its gist id:

```
uv run rimworld-logs-db remove https://gist.github.com/HugsLibRecordKeeper/<gist id> --dry-run
uv run rimworld-logs-db remove https://gist.github.com/HugsLibRecordKeeper/<gist id>
```

The dry run downloads the week's files, reports how many rows would go, and changes nothing. The real run then does four things:

1. Rewrites four of that week's files without the log: the log file, `modlists`, `HugslibLogs` and `ActivePatches`. Each is uploaded over the old one and its stored size is checked.
2. Adds the gist id and the log's content hash to the `removed_logs` table in Supabase, and to the local index. This works for a log the index has not reached yet.
3. Writes the bucket's log index again without the log. If that is cut short, the next `run` does it, or the same `remove` again.
4. Copies the updated index to the bucket.

It also deletes the part's two `identify` files, whose counts include the log. Run `identify` afterwards to write them again without it; until then that part is missing from `mod_workshop_ids` and `mod_assemblies`.

The Supabase table is the list's home, because the local index can be lost or rebuilt. `index` and `run` copy the table down before they list anything, so a fresh index on any machine still refuses a removed log. `fetch` also discards a download whose hash is on the list, which catches the same log uploaded again under a new id. If `index` cannot read the table it stops; `--no-supabase` overrides that.

The patch dictionary is not rewritten. It lists mods' patch methods, which are not about any player, and its numbers must stay fixed.

A dry run against a real week of 2,123 logs took 16 seconds and would have dropped 1 log row and 31 patch rows.

`--same-content` also removes other uploads of the identical log, found by the `sha256` column. Without it, `remove` reports how many there are.

Run `remove` between runs. If a `run` is working on the same week at that moment, its files are still on disk and the two would be writing the same part.

## Tests

```
uv run pytest
```

The suite is 374 tests and takes about 25 seconds. Three download tests wait out real pauses of two to four seconds each, which is most of that time.

No test touches GitHub, R2 or Supabase. A local HTTP server stands in for GitHub's raw file host, another for Supabase's REST interface, and a folder for the bucket. Those fixtures are in `tests/conftest.py`, along with `archive`, which packs six made-up logs into a part for the packing and removal tests to work on.

| File | Covers |
|---|---|
| `test_parsing.py` | the mod list and the mods' names, the game version and the Harmony patch parsers |
| `test_listing.py` | turning a page of the gist list into index rows, and a listing that is cut short |
| `test_download.py` | one download: success, a short body, refusals, retries, the removed list |
| `test_packing.py` | the six Parquet files of a part, the size of modlists' row groups, and the patch numbering |
| `test_backfill.py` | building an old part's modlists file from its logs file, and what stops it |
| `test_identify.py` | reading Workshop ids and DLLs off logs, and which parts are read again |
| `test_reparse.py` | correcting a part's mod lists in all four places, the checks before an upload, and a run that stops halfway |
| `test_log_index.py` | what the log index holds, when it is written again, and a write that is cut short |
| `test_supabase.py` | merging the removed list both ways, and the errors Supabase answers with |
| `test_workshop.py` | summing the Workshop id pairs, replacing them in Supabase, turning Steam's records into item rows, and which new items are asked about again |
| `test_co_creators.py` | reading co-creators off each account's files, and what takes a credit away |
| `test_links.py` | rim-sentinel's link rules, copied with them |
| `test_removal.py` | removing a log on disk, in the bucket and before it was ever listed |
| `test_pipeline.py` | which week a run takes next, and its date bound |
| `test_bucket.py` | pushing a part, resuming a push, and refusing an index that is behind the bucket or a part with a file missing |
| `test_repos.py` | matching mods to repositories: names from the mod lists, the Workshop search page and the choice of page, links, About.xml, the four sources, the fork and root rules, licenses and the cache, against a fake Steam and GitHub |
| `test_settings.py` | the env file, and where files live |
| `test_cli.py` | arguments, exit codes and `RESULT` lines |

`uv run ruff check` lints the code and `uv run ruff format` formats it. The settings for both, and for pytest, are in `pyproject.toml`.

GitHub Actions runs the lint, the format check and the tests on every push to `main` and on every pull request, on Python 3.11 and 3.13. The workflow is [.github/workflows/tests.yml](../.github/workflows/tests.yml). It uses no keys, so a pull request from a fork runs the same way.

## Checks against the real archive

The scripts in `scripts/` read real data, so they are run by hand and are not part of the test suite. They print counts and outcomes only: no key, no log id and no log text.

| Script | Needs | What it proves |
|---|---|---|
| `uv run python scripts/check_credentials.py` | the env file | The R2 token can list, write, read and delete; the Supabase table answers. |
| `uv run python scripts/check_packed.py` | packed files on disk | Every log's patch set rebuilds exactly from the four patch tables, and its modlists row matches its log. |
| `uv run python scripts/check_bucket.py` | the env file and the index | The bucket holds all six files of every uploaded part, its row counts match the index, each part's two mod lists agree, and the log index says what the logs files say. |
| `uv run python scripts/check_docs.py` | the env file | Every SQL block in the docs runs against the bucket, from a fresh setup. |

`check_packed.py` needs a week's files before they are uploaded: pack with `--keep-staging` and run it before `push`.
