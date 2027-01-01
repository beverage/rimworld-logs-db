# Queries

Working examples for the questions the archive was built for. Each runs as written once the views from [sql/views.sql](../sql/views.sql) exist. Column meanings are in [tables.md](tables.md).

Questions about mods, DLC, game versions and upload weeks read `modlists`, which answers them in seconds. `logs` is for the uploader, the size and the text. Its small columns still read in under a minute: the uploader query below took 27 seconds over the whole archive on 4 December 2026. Its `mods` column is the slow one: `logs` keeps 64 logs to a row group, so that column lies in about 3,900 pieces, each between two blocks of text and so a request of its own, and reading it for every log took 24 minutes on 3 December 2026.

## What the archive covers

Logs per upload week:

```sql
SELECT week, count(*) AS logs, min(created_at) AS first_upload, max(created_at) AS last_upload
FROM modlists
GROUP BY week
ORDER BY week DESC;
```

## Game versions

Share of each major version, week by week:

```sql
SELECT week,
       count(*) AS logs,
       round(100.0 * count(*) FILTER (WHERE game_version LIKE '1.7.%') / count(*), 1) AS pct_1_7,
       round(100.0 * count(*) FILTER (WHERE game_version LIKE '1.6.%') / count(*), 1) AS pct_1_6
FROM modlists
GROUP BY week
ORDER BY week;
```

The same day by day, with everything before 1.6 in one column. These are the numbers behind the 1.7 adoption chart, which starts a month before the 1.7 unstable branch opened on 12 October 2026. Version 1.7 was released on 3 December at 21:20 UTC:

```sql
SELECT CAST(created_at AT TIME ZONE 'UTC' AS DATE) AS day,
       count(*) AS logs,
       round(100.0 * count(*) FILTER (WHERE game_version LIKE '1.7.%') / count(*), 1) AS pct_1_7,
       round(100.0 * count(*) FILTER (WHERE game_version LIKE '1.6.%') / count(*), 1) AS pct_1_6,
       round(100.0 * count(*) FILTER (WHERE game_version < '1.6') / count(*), 1) AS pct_older
FROM modlists
WHERE created_at >= TIMESTAMPTZ '2026-09-12 00:00:00+00'
GROUP BY day
ORDER BY day;
```

`AT TIME ZONE 'UTC'` matters: without it DuckDB splits the days at midnight in your computer's time zone. The last row is a day still filling up. A log with no version line counts in `logs` and in none of the shares, so a row can add up to slightly less than 100.

Which uploader players on each version use:

```sql
SELECT left(game_version, 3) AS version, uploader, count(*) AS logs
FROM logs
GROUP BY ALL
ORDER BY version, logs DESC;
```

## Mods

The most widely loaded mods, each with the name most logs print for it. Two `unnest` calls in one `SELECT` walk the two lists side by side, so each packageId stays with its own name:

```sql
SELECT package_id, mode(name) AS name, count(*) AS logs
FROM (SELECT unnest(mods) AS package_id, unnest(mod_names) AS name FROM modlists)
GROUP BY package_id
ORDER BY logs DESC
LIMIT 25;
```

How a mod's share moves between versions. Swap in any packageId:

```sql
SELECT left(game_version, 3) AS version,
       count(*) AS logs,
       count(*) FILTER (WHERE list_contains(mods, 'brrainz.harmony')) AS with_mod
FROM modlists
WHERE game_version IS NOT NULL
GROUP BY version
ORDER BY version;
```

Mods most often loaded alongside one mod:

```sql
SELECT other, count(*) AS logs
FROM (
    SELECT unnest(mods) AS other
    FROM modlists
    WHERE list_contains(mods, 'UnlimitedHugs.HugsLib')
)
WHERE other <> 'UnlimitedHugs.HugsLib'
GROUP BY other
ORDER BY logs DESC
LIMIT 25;
```

How large mod lists are, by DLC count:

```sql
SELECT len(dlcs) AS dlc_count,
       count(*) AS logs,
       median(mod_count) AS median_mods,
       max(mod_count) AS largest
FROM modlists
GROUP BY dlc_count
ORDER BY dlc_count;
```

On 3 December 2026 the query for a mod's share by version took about 5 seconds over the whole archive, 246,357 logs. Leave DuckDB's thread count at its default for these: with `SET threads = 64` the same query took 10 to 13 seconds.

## Harmony patches

The game methods patched in the most logs, with how many different patch methods touch each:

```sql
SELECT p.Target,
       count(DISTINCT a.HugslibLogId) AS logs,
       count(DISTINCT p.Method) AS patch_methods
FROM ActivePatches a
JOIN HarmonyPatches p USING (HarmonyPatchId)
GROUP BY p.Target
ORDER BY logs DESC
LIMIT 25;
```

Everything one namespace patches:

```sql
SELECT p.Target, p.Kind, p.Priority, p.Method
FROM HarmonyPatches p
JOIN HarmonyPatchNamespaces n USING (HarmonyPatchNamespaceId)
WHERE n.Namespace = 'RimHUD.Access.Patch'
ORDER BY p.Target, p.Kind;
```

The split between kinds of patch. Finalizers and infixes are missing from the logs themselves, as [tables.md](tables.md#what-the-source-logs-leave-out) explains:

```sql
SELECT p.Kind, count(*) AS active_rows, count(DISTINCT p.HarmonyPatchId) AS distinct_patches
FROM ActivePatches a
JOIN HarmonyPatches p USING (HarmonyPatchId)
GROUP BY p.Kind
ORDER BY active_rows DESC;
```

Two transpilers on one method both rewrite the same instructions, so a method that collects them from many mods is a place to look when mods conflict. Methods carrying transpilers from the most namespaces:

```sql
SELECT p.Target,
       count(DISTINCT n.Namespace) AS namespaces,
       count(DISTINCT a.HugslibLogId) AS logs
FROM ActivePatches a
JOIN HarmonyPatches p USING (HarmonyPatchId)
JOIN HarmonyPatchNamespaces n USING (HarmonyPatchNamespaceId)
WHERE p.Kind = 'transpiler'
GROUP BY p.Target
HAVING count(DISTINCT n.Namespace) >= 5
ORDER BY namespaces DESC, logs DESC
LIMIT 25;
```

Patches set to run first or last. Harmony's priority runs from 0 to 800, and some mods go outside that range to win:

```sql
SELECT p.Priority, count(DISTINCT p.HarmonyPatchId) AS patches, count(DISTINCT n.Namespace) AS namespaces
FROM HarmonyPatches p
JOIN HarmonyPatchNamespaces n USING (HarmonyPatchNamespaceId)
WHERE p.Priority IS NOT NULL
GROUP BY p.Priority
ORDER BY patches DESC
LIMIT 15;
```

How many patches a log carries, by game version:

```sql
SELECT left(l.game_version, 3) AS version,
       count(*) AS logs,
       median(c.patches) AS median_patches,
       max(c.patches) AS most
FROM (SELECT HugslibLogId, count(*) AS patches FROM ActivePatches GROUP BY HugslibLogId) c
JOIN modlists l ON l.hugslib_log_id = c.HugslibLogId
WHERE l.game_version IS NOT NULL
GROUP BY version
ORDER BY version;
```

## Looking logs up

`log_index` has one row per log in one small file. Look one up by its gist id, the last part of its `gist.github.com` link:

```sql
SELECT created_at, week, game_version, mod_count, line_count, shard
FROM log_index
WHERE id = '<gist id>';
```

Then read its text from `logs` with the week that came back, so that only that week's files are opened:

```sql
SELECT text
FROM logs
WHERE week = '<week>' AND id = '<gist id>';
```

For many lookups, copy the index to your own machine once and query the copy:

```sql
CREATE OR REPLACE TABLE my_log_index AS FROM log_index;
```

The copy stays as it was that day. Run the statement again for newer logs.

## Searching the log text

A search reads the `text` column, which is most of the data. Keep it to one week unless you mean to wait:

```sql
SELECT count(*) AS logs_with_it
FROM logs
WHERE week = '2026-W46'
  AND text LIKE '%NullReferenceException%';
```

The same count split by game version:

```sql
SELECT left(game_version, 3) AS version,
       count(*) AS logs,
       count(*) FILTER (WHERE text LIKE '%NullReferenceException%') AS with_it
FROM logs
WHERE week = '2026-W46'
GROUP BY version
ORDER BY version;
```

`LIKE` is the fast option. `regexp_matches(text, 'pattern')` works too and costs more per log.

A name that contains "Exception" is not always an error. Patch methods and class names appear in every log's patch list, so a search for an exception type also counts logs that only mention a class of that name.

## Taking results elsewhere

Any query can be written to a file:

```sql
COPY (
    SELECT game_version, count(*) AS logs
    FROM modlists
    GROUP BY game_version
) TO 'versions.csv' (HEADER);
```

To browse the patch dictionary in a SQLite tool, copy it into a SQLite file:

```sql
ATTACH 'patches.sqlite' AS out (TYPE sqlite);
CREATE TABLE out.HarmonyPatches AS SELECT * FROM HarmonyPatches;
CREATE TABLE out.HarmonyPatchNamespaces AS SELECT * FROM HarmonyPatchNamespaces;
DETACH out;
```

To work offline, or to run many text searches without downloading the text each time, copy a week into a local Parquet file and query that. With `zstd` compression a week is about 180 MB; without it, about 420 MB.

```sql
COPY (SELECT * FROM logs WHERE week = '2026-W46')
TO 'logs-2026-W46.parquet' (COMPRESSION zstd);
```

```sql
SELECT count(*) FROM 'logs-2026-W46.parquet' WHERE text LIKE '%NullReferenceException%';
```

That file holds full log text. Keep it on your own machine, and see the rules in the [README](../README.md#rules-for-using-the-data).
