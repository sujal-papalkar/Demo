-- Refresh PostgreSQL planner statistics for the schemas the chatbot reads (dwc, rac, public).
-- FOR THE DBA. The chatbot never runs this: its login is read-only.
--
-- What it does: ANALYZE reads a sample of each table and updates pg_statistic (row counts, common
-- values). It does NOT change any data, takes only a light lock (reads and writes continue), and
-- can be run at any time; on large tables it reads a sample, so it is quick.
-- Why the chatbot benefits: the EXPLAIN cost check and the row estimates shown to the model come
-- from these statistics; tables never analyzed look empty (0 rows) to both.
--
-- Run with psql as the table owner or a superuser:
--   psql "<connection>" -f sql/analyze_for_dba.sql

-- 1. Before: tables in these schemas that have never been analyzed (manually or by autovacuum)
SELECT schemaname, relname, n_live_tup, last_analyze, last_autoanalyze
FROM pg_stat_user_tables
WHERE schemaname IN ('dwc', 'rac', 'public')
  AND last_analyze IS NULL AND last_autoanalyze IS NULL
ORDER BY schemaname, relname;

-- 2. Analyze every table in the three schemas (psql \gexec runs each generated statement)
SELECT format('ANALYZE %I.%I;', schemaname, relname)
FROM pg_stat_user_tables
WHERE schemaname IN ('dwc', 'rac', 'public')
ORDER BY schemaname, relname
\gexec

-- 3. After: should return no rows
SELECT schemaname, relname
FROM pg_stat_user_tables
WHERE schemaname IN ('dwc', 'rac', 'public')
  AND last_analyze IS NULL AND last_autoanalyze IS NULL;

-- Afterwards, refresh the chatbot's catalog so it picks up the new row estimates:
--   python -m nl2sql build-catalog      (see backend/README.md)
