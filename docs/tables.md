# Tables

Ten views, created by [sql/views.sql](../sql/views.sql). `logs` holds everything about a log. `modlists` holds the same mod lists without the text, and is the one to query about mods. `log_index` holds a log's other facts in one small file, for looking logs up. Four hold the Harmony patch list in a compact, joinable form. `mod_workshop_ids` and `mod_assemblies` tie each packageId to its Steam Workshop items and its DLLs. `mod_repos` maps mods to their GitHub repositories and is described on [a page of its own](repos.md).

```mermaid
erDiagram
  logs ||--|| HugslibLogs : "same log"
  logs ||--|| modlists : "same log"
  logs ||--|| log_index : "same log"
  HugslibLogs ||--o{ ActivePatches : "has active"
  HarmonyPatches ||--o{ ActivePatches : "active in"
  HarmonyPatchNamespaces ||--o{ HarmonyPatches : "contains"
  logs {
    integer hugslib_log_id PK
    text id "gist id"
    timestamp created_at
    text week
    integer size
    text uploader
    text game_version
    integer game_rev
    integer mod_count
    text_list mods
    text_list dlcs
    boolean trimmed
    integer line_count
    text sha256
    boolean utf8_ok
    text text
  }
  modlists {
    integer hugslib_log_id PK
    timestamp created_at
    text week
    text game_version
    integer mod_count
    text_list dlcs
    text_list mods
    text_list mod_names
  }
  HugslibLogs {
    integer HugslibLogId PK
    text GUID "gist id"
    timestamp UploadTime
    text week
  }
  ActivePatches {
    integer HugslibLogId FK
    integer HarmonyPatchId FK
    text week
  }
  HarmonyPatches {
    integer HarmonyPatchId PK
    text Target
    text Kind
    integer Priority
    text Method
    integer HarmonyPatchNamespaceId FK
  }
  HarmonyPatchNamespaces {
    integer HarmonyPatchNamespaceId PK
    text Namespace
  }
```

The keys show how the views join. Parquet files have no keys, so nothing enforces them.

## logs

One row per uploaded log.

| Column | Type | Meaning |
|---|---|---|
| `hugslib_log_id` | integer | This archive's number for the log. Joins to `HugslibLogId` in the patch tables. Numbers are never reused, so a removed log leaves a gap. |
| `id` | text | The gist id on GitHub. The same value as `GUID` in `HugslibLogs`. |
| `created_at` | timestamp | When the log was uploaded. |
| `week` | text | The ISO week of the upload, such as `2026-W46`. Filtering on it limits which files are read. |
| `size` | integer | Size of the log text in bytes. |
| `uploader` | text | `hugslib` for HugsLib itself, `standalone` for the Log Publisher mod, `other` otherwise. |
| `game_version` | text | For example `1.6.4871`. Null when the log has no version line. |
| `game_rev` | integer | The revision number printed after the version. |
| `mod_count` | integer | Entries under "Loaded mods", Core and DLC included. |
| `mods` | list of text | The packageId of every loaded mod, in the order the log lists them. |
| `dlcs` | list of text | The DLC among them: `Royalty`, `Ideology`, `Biotech`, `Anomaly`, `Odyssey`. |
| `trimmed` | boolean | True when the uploader cut the log at 10,000 lines. |
| `line_count` | integer | Lines in the stored text. |
| `sha256` | text | SHA-256 of the log as downloaded. Two rows with the same value are the same log uploaded twice. |
| `utf8_ok` | boolean | False when the log held bytes that were not valid UTF-8 and were replaced. |
| `text` | text | The whole log, unedited. |

`mods` and `dlcs` are lists. `list_contains(mods, 'some.packageId')` tests membership, and `unnest(mods)` turns one log into one row per mod.

## modlists

One row per uploaded log, with the columns of `logs` that questions about mods use, the name of each mod, and no text.

| Column | Type | Meaning |
|---|---|---|
| `hugslib_log_id` | integer | The log's number, as in `logs`. |
| `created_at` | timestamp | When the log was uploaded. |
| `week` | text | The ISO week of the upload. |
| `game_version` | text | As in `logs`. |
| `mod_count` | integer | As in `logs`. |
| `dlcs` | list of text | As in `logs`. |
| `mods` | list of text | As in `logs`: the same packageIds, in the same order and the same case. |
| `mod_names` | list of text | The name each mod was printed under, in the same order as `mods`, so `mod_names[3]` is the name of `mods[3]`. Empty when the log printed no name. |

It holds nothing `logs` does not, apart from the names, and it reads much faster. `logs` keeps 64 logs to a row group so a text search can skip to the logs it wants, which leaves its `mods` column in about 3,900 pieces across the archive, each between two blocks of text and so a request of its own. `modlists` keeps up to 2,048 logs to a row group, about 170 in all, so a query over every mod list takes seconds where the same query on `logs` takes minutes. Join it to `logs` on `hugslib_log_id` only for the uploader, the size or the text.

A packageId can be printed under more than one name: in one week of 2,123 logs, 828 of 19,883 packageIds were.

## log_index

One row per uploaded log, in one file of about 20 MB sorted by `id`.

| Column | Type | Meaning |
|---|---|---|
| `id`, `hugslib_log_id`, `created_at`, `week`, `size`, `uploader`, `sha256`, `game_version`, `game_rev`, `mod_count`, `dlcs`, `trimmed`, `line_count` | | As in `logs`. |
| `shard` | text | The part that holds the log, such as `week=2026-W46/part-000.parquet`. Its text is in the bucket under `logs/` and that name. |

It holds nothing `logs` does not. `logs` is split by week, so finding a log by its id there reads the `id` column of every file. This view reads one file, and finds a thousand logs about as fast as one. [queries.md](queries.md#looking-logs-up) shows how to go from an id to the text, and how to keep a copy.

## HugslibLogs

One row per uploaded log, for joining.

| Column | Type | Meaning |
|---|---|---|
| `HugslibLogId` | integer | The log's number. Equal to `logs.hugslib_log_id`. |
| `GUID` | text | The gist id. Equal to `logs.id`. |
| `UploadTime` | timestamp | When the log was uploaded. |
| `week` | text | The ISO week of the upload. |

## ActivePatches

One row for each Harmony patch active in each log. This is the large table: a log carries about 4,000 patches on average.

| Column | Type | Meaning |
|---|---|---|
| `HugslibLogId` | integer | The log. |
| `HarmonyPatchId` | integer | The patch. |
| `week` | text | The ISO week of the log's upload. |

## HarmonyPatches

One row per distinct patch. Two patches are the same row when all four of `Target`, `Kind`, `Priority` and `Method` match.

| Column | Type | Meaning |
|---|---|---|
| `HarmonyPatchId` | integer | The patch's number. |
| `Target` | text | The patched method as the log prints it, such as `Pawn.GetGizmos`. |
| `Kind` | text | `prefix`, `postfix` or `transpiler`. `finalizer`, `inner prefix`, `inner postfix` and `inner finalizer` are read too, but no uploader prints them yet: see [What the source logs leave out](#what-the-source-logs-leave-out). A label the parser does not know is kept here as the log prints it. |
| `Priority` | integer | The Harmony priority, or null when the patch leaves it at the default. |
| `Method` | text | The patch method's full name, such as `RimHUD.Access.Patch.Verse_ActiveTip_DrawInner.Prefix`. |
| `HarmonyPatchNamespaceId` | integer | The namespace the patch method lives in. |

## HarmonyPatchNamespaces

| Column | Type | Meaning |
|---|---|---|
| `HarmonyPatchNamespaceId` | integer | The namespace's number. |
| `Namespace` | text | The patch method's name with its last two parts, the class and the method, removed. Empty when the class has no namespace. |

A namespace is the closest thing the log gives to "which mod owns this patch". It is not a packageId. A mod can use several namespaces, and two mods can share one.

## What the source logs leave out

These limits come from how HugsLib prints its patch list. No query can work around them.

- **A target has no namespace and no parameter list.** HugsLib prints `Type.Method`. Overloads of one method share a name, and so do same-named types from different mods.
- **Finalizers and infixes are not listed.** HugsLib and Log Publisher print prefixes, postfixes and transpilers. A mod that only adds a finalizer or an infix to a method does not appear as patching it. A method with no other patches is printed as `(no patches)`, and the tables have no row for it.

  The parser reads four more labels, in case a later Log Publisher prints them:

  | Label in the log | `Kind` |
  |---|---|
  | `FIN` | `finalizer` |
  | `PRE-inner` | `inner prefix` |
  | `post-inner` | `inner postfix` |
  | `FIN-inner` | `inner finalizer` |

  Once a release prints them, its logs will list these kinds and older logs still will not. Compare only logs from that release on: a missing row in any other log says nothing.
- **Execution order is not in the tables.** HugsLib prints the patches on a method in the order they run. The tables keep which patches are present, and the order is still in `logs.text`.
- **Long logs are cut.** Unless the player allows unlimited size, the uploader keeps the first 10,000 lines. The mod list and patch list come before the log body, so they survive the cut. Errors late in a long session do not.
- **A few logs have no version line.** In one week of 2,123 logs, 9 had a null `game_version`.
- **The mod list is what was active at upload.** It says nothing about mods the player removed before sharing.

## mod_workshop_ids

Which Steam Workshop items a packageId belongs to, read off the logs themselves. A Workshop mod's folder is named after its id, so a log line that shows the folder and the mod together ties the two. One row per packageId, item, kind of evidence and part.

| Column | Type | Meaning |
|---|---|---|
| `package_id` | text | The mod's packageId, in lower case. |
| `workshop_id` | integer | The Workshop item: `https://steamcommunity.com/sharedfiles/filedetails/?id=<workshop_id>`. |
| `evidence` | text | `listed`: the game printed the packageId beside its folder, which it does for every installed mod when it rebuilds its mod list with verbose logging on. `dll`: the log shows a path inside the folder to a DLL that exactly one loaded mod has. It is the weaker of the two: when the folder's own DLL failed to load, that mod can be another one with a copy of it. |
| `logs` | integer | How many of the part's logs show it. |
| `first_seen`, `last_seen` | date | The first and last upload day among them, in UTC. |
| `week` | text | The ISO week of the uploads. |

The pairs hold for the time the log was written, so a mod that has changed its name or its packageId since is still tied to its item. Neither side is unique: re-uploads and continuations often keep the original's packageId, and an author can change an item's packageId. A mod is missing when no log shows its folder, which says nothing about whether it is on the Workshop.

Add the parts up before counting or joining:

```sql
SELECT package_id, workshop_id, sum(logs) AS logs, min(first_seen) AS first_seen, max(last_seen) AS last_seen
FROM mod_workshop_ids
GROUP BY package_id, workshop_id
ORDER BY logs DESC
LIMIT 20;
```

## mod_assemblies

The DLLs each mod loads, from the "Loaded mods" block every log opens with. One row per packageId, DLL and part.

| Column | Type | Meaning |
|---|---|---|
| `package_id` | text | The mod's packageId, in lower case. |
| `assembly` | text | The DLL's name without `.dll`, such as `0Harmony`. |
| `logs` | integer | How many of the part's logs list it under this mod. |
| `first_seen`, `last_seen` | date | The first and last upload day among them, in UTC. |
| `week` | text | The ISO week of the uploads. |

Many mods carry a copy of the same library, so a DLL can have several mods. Which mods ship a DLL named in a stack trace:

```sql
SELECT package_id, sum(logs) AS logs
FROM mod_assemblies
WHERE lower(assembly) = lower('SmashTools')
GROUP BY package_id
ORDER BY logs DESC;
```
