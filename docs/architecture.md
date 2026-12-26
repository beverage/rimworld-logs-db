# How it fits together

Logs start as public gists on GitHub. One command-line tool copies them into two stores, and everyone who uses the archive reads from those stores with DuckDB. Nothing runs as a service.

```mermaid
flowchart TB
    players["Players press share in HugsLib or Log Publisher"]
    gists[("GitHub: public gists under HugsLibRecordKeeper")]

    subgraph puller["The maintainer's machine: the rimworld-logs-db command"]
        index["index: list the gists"]
        state[("index.sqlite: progress, patch numbers, removed list")]
        fetch["fetch: download each log once"]
        pack["pack: one week into Parquet"]
        push["push: upload, then delete the local copy"]
        log_index["log-index: one row per log, in one file"]
    end

    subgraph stores["Where the archive lives"]
        r2[("Cloudflare R2 bucket, private, EU: Parquet files for logs, mod lists, patch tables and the log index")]
        supabase[("Supabase: removed_logs table")]
    end

    reader["Anyone with a read-only key: DuckDB on their own machine"]

    players --> gists
    gists -- "list API, one page at a time" --> index
    index --> state
    state --> fetch
    gists -- "raw file host, 6 logs a second" --> fetch
    fetch --> pack
    pack --> push
    push --> log_index
    push --> r2
    log_index --> r2
    supabase -- "removed logs, copied down first" --> index
    r2 -- "SQL over the files" --> reader
```

Removing a log is a separate, short path. It ends in the removed list, which every later listing reads first:

```mermaid
flowchart TB
    request["A player asks for their log to be removed"]
    remove["remove: take one log out"]
    r2[("R2 bucket")]
    supabase[("Supabase: removed_logs")]
    later["Every later index and fetch refuses that log"]

    request --> remove
    remove -- "rewrites that week's files and the log index" --> r2
    remove -- "lists its id and hash" --> supabase
    supabase -- "copied down before listing" --> later
```

## The pieces

**GitHub** is the source. HugsLib and the standalone Log Publisher upload every shared log as a gist under one account, and the puller only ever reads from it.

**The puller** is the Python package in [src/rimworld_logs_db](../src/rimworld_logs_db), which the maintainer runs as the `rimworld-logs-db` command. It works a week at a time: download that week's logs, pack them into Parquet, upload, delete the local copy. Its working state is a single SQLite file. [maintaining.md](maintaining.md) maps each step to its module.

**The R2 bucket** holds the data: per upload week, one log file, one file of mod lists without the text, and four patch-table files, plus the log index and a backup of the puller's SQLite file. The log index is one small file with a row per log: its parsed facts and the name of the file with its text. It is private, and Cloudflare does not charge for reads.

**Supabase** holds one small table for the logs: `removed_logs`, the list of logs taken out on request.

**Readers** run DuckDB on their own machines with a read-only key to the bucket. The ten views in [sql/views.sql](../sql/views.sql) read the Parquet files directly.

## What lives where

| Place | Holds | Who can reach it |
|---|---|---|
| GitHub | the original gists | anyone |
| The maintainer's machine | `index.sqlite`, and one week of logs while it is being processed | the maintainer |
| R2 bucket | every log's text, the patch tables, the log index, a backup of the puller's SQLite file | the maintainer's key to write, read-only keys for collaborators |
| Supabase | the `removed_logs` table | members of the project |
| A reader's machine | a DuckDB file of views, plus any copies they make | that reader |

## Why it is shaped this way

- **Files in a bucket, not a database server.** A log averages about 4,000 Harmony patches, so two years is roughly a billion patch rows. Sorted and delta-encoded in Parquet they take about a fifth of a byte each. In a row-store database the same table would be tens of gigabytes.
- **R2 for the files.** People scan the whole archive, and each full read is several gigabytes. R2 has no charge for data read out of it.
- **One small file for lookups.** The logs are split by week, so finding one by its id means reading a column of every part. The log index holds a row for every log in about 20 MB, sorted by id, so a reader can look up one log or thousands, or keep a copy.
- **A week at a time.** The full set is larger as text than the disk of the machine that builds it, so a week is uploaded and deleted before the next is fetched.
- **The removed list lives in Supabase, not in the puller's own file.** That file can be lost and rebuilt from nothing. A rebuilt index has to refuse removed logs, so it copies the list down before it lists anything.
