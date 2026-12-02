-- The mod_repos view: each mod in the archive and the GitHub repositories
-- whose About.xml names its packageId. See docs/repos.md.
--
-- Run this once in the same database file as views.sql. It is separate
-- because DuckDB will not create a view over a file the bucket does not hold
-- yet; once repos/mod_repos.parquet is there, it can move into views.sql.

CREATE OR REPLACE VIEW mod_repos AS
SELECT *
FROM read_parquet('s3://hugslib-logs/repos/mod_repos.parquet');
