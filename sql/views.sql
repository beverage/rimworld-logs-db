-- Views over the RimWorld Logs DB bucket.
--
-- Run this once inside a DuckDB database file. The views are saved in that
-- file, and because each one reads the bucket's files when queried, new weeks
-- and a rebuilt mod_repos table show up in them without running this again.

-- One row per uploaded log: the parsed facts, the mod list and the full text.
CREATE OR REPLACE VIEW logs AS
SELECT *
FROM read_parquet('s3://hugslib-logs/logs/*/*.parquet', hive_partitioning = true);

-- One row per uploaded log: the same mod list, DLC, game version and upload
-- time as logs, the name each mod was printed under, and no text. Questions
-- about mods read this: its files hold about 170 row groups to the logs
-- files' 3,900, so reading every mod list takes seconds, not minutes.
CREATE OR REPLACE VIEW modlists AS
SELECT *
FROM read_parquet('s3://hugslib-logs/modlists/*/*.parquet', hive_partitioning = true);

-- One row per uploaded log: the parsed facts and the part that holds its text,
-- with no text and no mod list. One file of about 20 MB, sorted by id: the
-- fast way to look logs up by id, or to count over all of them.
CREATE OR REPLACE VIEW log_index AS
SELECT *
FROM read_parquet('s3://hugslib-logs/index/log_index.parquet');

-- One row per uploaded log, in the shape the patch tables join to.
CREATE OR REPLACE VIEW HugslibLogs AS
SELECT *
FROM read_parquet('s3://hugslib-logs/patches/HugslibLogs/*/*.parquet', hive_partitioning = true);

-- One row per log and Harmony patch active in it.
CREATE OR REPLACE VIEW ActivePatches AS
SELECT *
FROM read_parquet('s3://hugslib-logs/patches/ActivePatches/*/*.parquet', hive_partitioning = true);

-- One row per distinct Harmony patch.
CREATE OR REPLACE VIEW HarmonyPatches AS
SELECT * EXCLUDE (week)
FROM read_parquet('s3://hugslib-logs/patches/HarmonyPatches/*/*.parquet', hive_partitioning = true);

-- One row per namespace a patch method lives in.
CREATE OR REPLACE VIEW HarmonyPatchNamespaces AS
SELECT * EXCLUDE (week)
FROM read_parquet('s3://hugslib-logs/patches/HarmonyPatchNamespaces/*/*.parquet', hive_partitioning = true);

-- One row per mod in the archive and GitHub repository whose About.xml
-- declares its packageId. See docs/repos.md.
CREATE OR REPLACE VIEW mod_repos AS
SELECT *
FROM read_parquet('s3://hugslib-logs/repos/mod_repos.parquet');

-- One row per mod, Steam Workshop item, kind of evidence and part of the
-- archive: the items whose folder a log ties to the mod's packageId.
-- See docs/tables.md for how to add the parts up.
CREATE OR REPLACE VIEW mod_workshop_ids AS
SELECT *
FROM read_parquet('s3://hugslib-logs/identify/workshop_ids/*/*.parquet', hive_partitioning = true);

-- One row per mod, DLL it loads and part of the archive.
CREATE OR REPLACE VIEW mod_assemblies AS
SELECT *
FROM read_parquet('s3://hugslib-logs/identify/assemblies/*/*.parquet', hive_partitioning = true);
