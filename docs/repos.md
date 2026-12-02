# Mod repositories

`mod_repos` maps the mods in the archive to their source on GitHub. It has one row for each mod and each repository whose `About/About.xml` names that mod's packageId, so most mods have one row, some have several, and a mod with no public repository has none.

## Loading it

Once the table is in the bucket, load its view into the same database file as the others:

```
duckdb rimworld-logs.duckdb
.read sql/mod_repos.sql
```

It is a separate file from [sql/views.sql](../sql/views.sql) because DuckDB will not create a view over a file the bucket does not hold yet.

## Columns

| Column | Type | Meaning |
|---|---|---|
| `package_id` | text | The mod's packageId, in lower case. RimWorld compares packageIds without case, and `logs.mods` keeps the case each log printed, so join on `lower()`. |
| `repo` | text | The repository, as `owner/name`. Its page is `https://github.com/` followed by this. |
| `is_primary` | boolean | True on one row per mod: the repository to use when you want one. |
| `found_by` | text | `steam_link`, `owner_sweep` or `name_search`. See below. |
| `workshop_id` | integer | The mod's Steam Workshop id, when one is known. Null otherwise. |
| `about_path` | text | Where in the repository the About.xml naming the mod is, such as `About/About.xml` or `1.6/About/About.xml`. |
| `fork` | boolean | The repository is a fork on GitHub. |
| `archived` | boolean | The repository is archived on GitHub. |
| `stars` | integer | Its stars when it was checked. |
| `pushed_at` | timestamp | Its last push when it was checked. |
| `checked_at` | timestamp | When its About.xml files were last read. |

## How a row gets in

Every row passes one check: an About.xml in the repository declares the mod's packageId as its own. A packageId that appears only in an About.xml's dependency or load-order lists does not count. Three sources propose repositories for that check:

- **`steam_link`.** The mod's Workshop description links the repository. RimSort's public [Workshop database](https://github.com/RimSort/Steam-Workshop-Database) gives each packageId its Workshop ids, and Steam gives each item's description. A linked repository has every About.xml in it read, so a repository holding several mods maps all of them.
- **`owner_sweep`.** Another of the owner's repositories was linked from a Workshop page, or a description links the owner's GitHub profile. Every repository the owner made, forks left out, has its root About.xml read. This is where most rows come from: one link on the Vanilla Expanded Framework's page reaches the whole Vanilla-Expanded organization.
- **`name_search`.** GitHub's repository search for the mod's Workshop title found it. This runs only when the maintainer asks for it, for the most-used mods still unmatched.

When several repositories name one packageId, `is_primary` goes to the one the mod's Workshop page links, then to one that is not a fork, then not archived, then the most recently pushed.

## What it misses

- **Mods with no public repository.** Many popular mods publish no source.
- **Repositories nobody points to.** A repository is only found through a Workshop link, an owner something else led to, or a name search. An author who links nothing from Steam and has no other linked repository stays unmatched.
- **Source without an About.xml.** A repository holding only code, with the mod's About.xml kept elsewhere, has nothing for the check to read. A swept repository is read at its root only, so one that keeps About.xml in a subfolder is missed unless a Workshop page links it.
- **New Workshop items.** RimSort's database is a snapshot, last updated on 23 October 2026 when this was written. A mod published since its last update has no Workshop id here, and only the owner sweep can find it.
- **Who wrote the mod.** A row says the repository's About.xml names the mod. A copy of a mod committed to another repository, without GitHub's fork button, matches as well as the original. `is_primary` prefers the linked one, but `owner_sweep` rows can include such copies.
- **Mods outside the archive.** Only mods loaded in at least 5 logs are looked up.

## Queries

The repository of one mod:

```sql
SELECT repo, found_by, is_primary
FROM mod_repos
WHERE package_id = lower('OskarPotocki.VanillaFactionsExpanded.Core');
```

The most-used 1.7 mods, with their repository where there is one:

```sql
WITH reach AS (
    SELECT lower(m) AS package_id, count(*) AS logs
    FROM (SELECT unnest(mods) AS m FROM logs WHERE game_version LIKE '1.7.%')
    GROUP BY 1
)
SELECT r.package_id, r.logs, m.repo
FROM reach r
LEFT JOIN mod_repos m ON m.package_id = r.package_id AND m.is_primary
WHERE r.package_id NOT LIKE 'ludeon.%'
ORDER BY r.logs DESC
LIMIT 20;
```

Owners whose mods reach the most 1.7 logs, counting each log once per owner:

```sql
WITH owned AS (
    SELECT DISTINCT package_id, split_part(repo, '/', 1) AS owner
    FROM mod_repos
    WHERE is_primary
)
SELECT o.owner, count(DISTINCT l.hugslib_log_id) AS logs
FROM (SELECT hugslib_log_id, lower(unnest(mods)) AS package_id FROM logs WHERE game_version LIKE '1.7.%') l
JOIN owned o USING (package_id)
GROUP BY o.owner
ORDER BY logs DESC
LIMIT 20;
```

## Building it

The maintainer builds the table with `repos`, on the machine that builds the archive:

```
uv run rimworld-logs-db repos --push
```

| Option | Default | What it does |
|---|---|---|
| `--top N` | all | Only the N most-used mods. |
| `--min-logs N` | 5 | Leave out mods loaded in fewer logs. |
| `--search N` | 0 | Search GitHub by title for the N most-used mods still unmatched. |
| `--max-age DAYS` | 30 | Reuse a cached answer from Steam or GitHub for this long. |
| `--rps N` | 4 | About.xml downloads a second. |
| `--logs DIR` | the bucket | Count mods from a local folder of logs files instead. |
| `--push` | off | Upload the finished table to `repos/mod_repos.parquet` in the bucket. |

It counts each mod's logs from the `mods` column of the bucket's logs files, never the text, then asks Steam and GitHub. Steam takes 100 items a call with no key. GitHub API calls use the same token as `index` and wait for the hourly allowance to reset when it runs low. About.xml files come from GitHub's raw file host, which that allowance does not cover, at a capped rate with the same rule as `fetch`: a refusal pauses everything, and five in a row stop the run with exit code 2.

A first run over the 300 most-used mods (2 December 2026) took 21 minutes and 291 API calls. Counting took 3 minutes, Steam 9 seconds, reading the 101 linked repositories in full 3 minutes, and sweeping 74 owners, 2,257 repositories, the remaining 15. It matched 214 of the 300: 92 through a Workshop link and 122 through the owner sweep. Counting has since been made faster and takes about 30 seconds. The sweep ran at 2.6 repositories a second against a cap of 4; it now keeps 8 requests in flight instead of 4, which should bring it to the cap, though that has not been timed yet. Run again the same day, the step took 35 seconds, made no API calls and wrote the same table.

Every answer is kept in `repos/repos.sqlite` in the data folder, apart from the index. A run that stops can be started again, and a weekly run asks only about what is new or older than `--max-age`. The table is written to `repos/mod_repos.parquet` in the data folder, and `--push` uploads it over the previous one.
