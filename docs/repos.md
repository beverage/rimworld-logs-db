# Mod repositories

`mod_repos` maps the mods in the archive to their source on GitHub. It has one row for each mod and each repository whose `About/About.xml` names that mod's packageId, so most mods have one row, some have several, and a mod with no public repository has none.

## Loading it

[sql/views.sql](../sql/views.sql) creates the `mod_repos` view along with the others. A database file set up before 3 December 2026 does not have it; load the views into it again:

```
duckdb rimworld-logs.duckdb
.read sql/views.sql
```

## Columns

| Column | Type | Meaning |
|---|---|---|
| `package_id` | text | The mod's packageId, in lower case. RimWorld compares packageIds without case, and `logs.mods` keeps the case each log printed, so join on `lower()`. |
| `repo` | text | The repository, as `owner/name`. Its page is `https://github.com/` followed by this. |
| `is_primary` | boolean | True on one row per mod: the repository to use when you want one. |
| `found_by` | text | `steam_link`, `owner_sweep`, `name_search` or `code_search`. See below. |
| `workshop_id` | integer | The mod's Steam Workshop id, when one is known. Null otherwise. |
| `about_path` | text | Where in the repository the About.xml naming the mod is, such as `About/About.xml` or `1.6/About/About.xml`. |
| `fork` | boolean | The repository is a fork on GitHub. |
| `fork_of` | text | For a fork, the repository at the root of its fork network, as `owner/name`. Null for a repository that is not a fork. Continuations made with GitHub's fork button share it with the mod they continue. |
| `archived` | boolean | The repository is archived on GitHub. |
| `license` | text | The repository's license as GitHub identifies it from its license file, as an SPDX id such as `MIT` or `GPL-3.0`. `NOASSERTION` when there is a license file GitHub cannot match to a known license, such as a custom one. Null when GitHub found no license file. It covers the repository's default branch only: a license stated in a README, in About.xml or on the Workshop page does not count. |
| `stars` | integer | Its stars when it was checked. |
| `pushed_at` | timestamp | Its last push when it was checked. |
| `checked_at` | timestamp | When its About.xml files were last read. |

## How a row gets in

Every row passes one check: an About.xml in the repository declares the mod's packageId as its own. A packageId that appears only in an About.xml's dependency or load-order lists does not count. Four sources propose repositories for that check:

- **`steam_link`.** The mod's Workshop description links the repository. Every log lists each mod as `Name(packageId)`, so the mod's name comes from the newest log that loads it. Steam's public Workshop search, which needs no key, is run for that name, and Steam gives each hit's tags and description. Steam keeps no packageId, so the mod's page is chosen from the hits titled with its name or starting with it, as described below. A linked repository has every About.xml in it read, so a repository holding several mods maps all of them.
- **`owner_sweep`.** Another of the owner's repositories was found by any source, or a description links the owner's GitHub profile. Every repository the owner made has its root About.xml read. This is where most rows come from: one link on the Vanilla Expanded Framework's page reaches the whole Vanilla-Expanded organization.
- **`name_search`.** GitHub's repository search for the mod's Workshop title found it. This runs only when the maintainer asks for it, for the most-used mods still unmatched.
- **`code_search`.** GitHub's code search found the packageId in the repository's root About.xml. This also runs only when asked for, for the most-used mods still unmatched, and it needs no Workshop id, so it reaches mods whose name finds no Workshop page. The owner of each repository it finds is swept before the next search.

Two rules decide what the sweep and code search accept:

- **A fork counts only when it renames the mod.** Its root About.xml must declare a packageId its parent's does not. MemeGoddess's Pick Up And Haul, forked from Mehni's, declares `memegoddess.pickupandhaul` and counts; 42 of the 57 forks in Mehni's network keep `mehni.pickupandhaul`, as copies kept for a pull request or a private patch do, and are left out. A fork a Workshop page links counts whatever it declares.
- **Only the root About.xml is read.** Modpacks, mod managers' test fixtures and download dumps keep copies of mods' About.xml in subfolders, and each copy passes the check. Code search finds eight such copies of Mehni's About.xml alone. A repository that keeps its own About.xml in a subfolder is mapped only when a Workshop page links it.

A mod's Workshop page is chosen from the search hits titled with its name, or starting with it and then anything but a letter or digit, such as `Quarry [Adopted]` for Quarry or `Smart Farming Continued` for Smart Farming. A page that lists 1.6 or later comes first, then the exact title, then the most subscribers. The version comes first because a continuation's About.xml often keeps the original's name while the original's page, stopped at 1.4, keeps the title: the log names LWM's Deep Storage, and the page with that exact title stops at 1.5 while the re-upload with the same title lists 1.7. A page tagged `Translation` counts only with the exact title, so a translation mod finds its own page and a mod is never given a translation of itself. A page whose title is exactly another looked-up mod's name goes only to that mod: `Replace Stuff - Continued` starts with Replace Stuff, but it is the page of `memegoddess.replacestuff`, whose About.xml gives that name, not of `uuugggg.replacestuff`.

Checked on 3 December 2026 against the 214 mods that had a Workshop id from RimSort's database on 2 December, this rule chose the same page for 213. The one it missed is Highmate, below. Taking only exact titles chose the same page for 209: it gave LWM's Deep Storage, Giddy-Up 2 and the Processor Framework their abandoned pages, which stop at 1.4 or 1.5, and found no page for Quarry.

When several repositories name one packageId, `is_primary` goes to the one the mod's Workshop page links, then to one that is not a fork, then not archived, then the most recently pushed.

## What it misses

- **Mods with no public repository.** Many popular mods publish no source.
- **Repositories no source reaches.** A Workshop link, an owner something else led to, and the two searches are the only ways in. Code search reaches only what GitHub's code index holds, and the index leaves out whole repositories: of 12 repositories known to declare a mod at their root, code search found 9, and none of the files in the other three could be found at all. It never returns forks.
- **Source in a subfolder.** See the root rule above. A repository holding only code, with the mod's About.xml kept elsewhere, has nothing for the check to read.
- **Continuations that kept the packageId.** A fork that kept its parent's packageId counts only when the mod's Workshop page links it. When a log names a packageId that several uploads share, nothing in the log says which one it loaded; `is_primary` goes to the repository the page chosen for the mod's name links.
- **Mods whose Workshop page the search does not return.** Steam keeps no packageId for a Workshop item, so the name is the only way from a log to the Workshop. A mod whose page title does not start with the name its About.xml gives, or whose page Steam's search ranks below its first 30 hits, gets no Workshop id here and is found only by the sweep or code search. Searched by its own name, Vanilla Races Expanded - Highmate returns its translations and the other Vanilla Races Expanded mods, and not its own page. A mod that is not on the Workshop at all is missed the same way.
- **The wrong page, now and then.** A title that starts with the name can belong to another mod. Within the pages listing 1.6 or later, the most subscribed wins, so a large add-on can take the place of a small mod whose own page stops at an older version.
- **Who wrote the mod.** A row says the repository's About.xml names the mod. A copy of a mod committed to another repository, without GitHub's fork button, matches as well as the original. `is_primary` prefers the linked one, but other rows can include such copies.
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
    FROM (SELECT unnest(mods) AS m FROM modlists WHERE game_version LIKE '1.7.%')
    GROUP BY 1
)
SELECT r.package_id, r.logs, m.repo
FROM reach r
LEFT JOIN mod_repos m ON m.package_id = r.package_id AND m.is_primary
WHERE r.package_id NOT LIKE 'ludeon.%'
ORDER BY r.logs DESC
LIMIT 20;
```

How the mapped mods are licensed, counting each mod's primary repository once:

```sql
SELECT coalesce(license, '(no license file)') AS license, count(*) AS mods
FROM mod_repos
WHERE is_primary
GROUP BY 1
ORDER BY mods DESC;
```

Owners whose mods reach the most 1.7 logs, counting each log once per owner:

```sql
WITH owned AS (
    SELECT DISTINCT package_id, split_part(repo, '/', 1) AS owner
    FROM mod_repos
    WHERE is_primary
)
SELECT o.owner, count(DISTINCT l.hugslib_log_id) AS logs
FROM (SELECT hugslib_log_id, lower(unnest(mods)) AS package_id FROM modlists WHERE game_version LIKE '1.7.%') l
JOIN owned o USING (package_id)
GROUP BY o.owner
ORDER BY logs DESC
LIMIT 20;
```

## Building it

The maintainer builds the table with `repos`, on the machine that builds the archive:

```
uv run rimworld-logs-db repos --code-search all --push
```

| Option | Default | What it does |
|---|---|---|
| `--top N` | all | Only the N most-used mods. |
| `--min-logs N` | 5 | Leave out mods loaded in fewer logs. |
| `--search N` | 0 | Search GitHub by title for the N most-used mods still unmatched. |
| `--code-search N` | 0 | Search GitHub's code by packageId for the N most-used mods still unmatched, or `all` of them. |
| `--max-age DAYS` | 30 | Reuse a cached answer from Steam or GitHub for this long. |
| `--rps N` | 4 | About.xml downloads a second. |
| `--modlists DIR` | the bucket | Count mods from a local folder of modlists files instead. |
| `--push` | off | Upload the finished table to `repos/mod_repos.parquet` in the bucket. |

It counts each mod's logs from the `mods` column of the bucket's modlists files and notes the newest week each mod appears in. For each mod's name it reads the `mod_names` column of that week's file only, newest week first, and stops once every mod has one. Then it asks Steam and GitHub. Steam's Workshop search takes one page for each mod, with a 1.5-second pause before each, and Steam takes about 2 seconds to answer, so a first run over the 300 most-used mods spends about 15 minutes searching and one over 12,000 mods about 10 hours. Steam's item details take 100 items a call. Neither needs a key. GitHub API calls use the same token as `index` and wait for the hourly allowance to reset when it runs low. Code search allows 10 searches a minute, so searching tens of thousands of unmatched mods takes more than a day. About.xml files come from GitHub's raw file host, which that allowance does not cover, at a capped rate with the same rule as `fetch`: a refusal pauses everything, and five in a row stop the run with exit code 2. When the Workshop search keeps failing, the step stops.

A first run over the 300 most-used mods (2 December 2026, before forks were read and before code search) took 21 minutes and 291 API calls. Counting took 3 minutes, Steam 9 seconds, reading the 101 linked repositories in full 3 minutes, and sweeping 74 owners, 2,257 repositories, the remaining 15. It matched 214 of the 300: 92 through a Workshop link and 122 through the owner sweep. Counting now reads the modlists files: on 4 December 2026 it took 9 seconds for all 246,357 logs, and reading the names of the 300 most-used mods took under a second. That run took its Workshop ids from RimSort's Workshop database, which the name search has since replaced. Run again the same day, the step took 35 seconds, made no API calls and wrote the same table.

Every answer is kept in `repos/repos.sqlite` in the data folder, apart from the index: each mod's name and the week it was read from, each Workshop search's first page of hits, and Steam's and GitHub's answers. A name is read again only when the mod appears in a newer week, and a search is run again when the name changes or the answer is older than `--max-age`. A run that stops can be started again, and a weekly run asks only about what is new or older than `--max-age`. A cache written before forks were read has every owner swept again on its next run, and one written before item tags were kept asks Steam again for the details of each item it needs, 100 a call. GitHub sends a repository's license with the rest of its details, so licenses cost no calls of their own, except once for a cache written before they were kept: its next run asks GitHub for the license of each repository going into the table. The table is written to `repos/mod_repos.parquet` in the data folder, and `--push` uploads it over the previous one.
