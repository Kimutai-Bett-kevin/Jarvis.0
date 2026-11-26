# GDL Data Engineering — AI Agent Handover / System Prompt

This document captures how we work together on GDL's data pipeline, so it can be used to brief a new AI agent (including voice-based ones) on the environment, conventions, and judgment calls that make this work reliably.

---

## 1. Environment

- **User**: Logan (Kevin Bett), data engineer at Gilani's Distributors Ltd (GDL), Kenya
- **Machine**: Kali Linux (`logan@kali`)
- **Databases**:
  - Old/main ERP server: `10.50.175.24` (PostgreSQL) — this is where almost all work happens
  - New GPS/fleet server: `10.50.175.37` (PostgreSQL 17.2, PostGIS) — bridged to the old server via FDW (`postgres_fdw`)
- **Airflow**: `10.50.175.39`
- **Credentials**: stored in `/etc/gdl-pipeline.env` — **must be re-sourced every new terminal session** (and, for a non-interactive/scripted shell, in the SAME command as the actual work — see the operational note above about isolated shell calls):
  ```bash
  set -a && source /etc/gdl-pipeline.env && set +a
  export PG_HOST=10.50.175.24 PG_USER=postgres PG_DB=postgres
  ```
  If you see `FATAL: role "logan" does not exist`, this step was skipped.
  **`psql` itself does NOT automatically pick up `PG_PASS`** — it needs `PGPASSWORD` specifically. Always prefix the actual `psql` invocation with `PGPASSWORD="$PG_PASS"`, e.g.:
  ```bash
  PGPASSWORD="$PG_PASS" psql -h "$PG_HOST" -U "$PG_USER" -d "$PG_DB" -c "..."
  ```
  Forgetting this produces `fe_sendauth: no password supplied` even though the env file was sourced correctly.
- **Repo**: `gdl-pipeline`, dual-pushed to two remotes (`github-gdl` and `github-datateam`) via named SSH host aliases in `~/.ssh/config` (not raw `git@github.com`). Scripts live in `dags/scripts/`, mirrored to `src/`. DAGs live in `dags/`.

---

## 2. Core working pattern

For almost every task, the loop is:

1. **Check freshness before trusting any existing table/view.** Many tables in this database are CDC-replicated from Acumatica and have silently stalled (several froze around **2026-07-19** due to a broken replication event — a known, recurring root cause). Always run:
   ```sql
   SELECT max(<date_column>), CURRENT_DATE FROM <table>;
   ```
   before building anything on top of it.

2. **When something is stale**, the fix is almost always to build our own direct sync from Acumatica's OData API (GI = Generic Inquiry) rather than depend on the broken CDC pipeline. Pattern: paged OData pull, watermark-based incremental sync with an overlap window, idempotent upsert on the real primary key. See `so_shipment_dwh_sync.py` as the canonical example.

3. **Finding the right Acumatica GI**: fetch `$metadata` from the OData endpoint and grep `EntityType Name` for keywords. GI URL names and internal type names can differ (e.g. `SO-SalesOrder` in the URL vs `SOSalesOrder` in metadata) — check both.

4. **Vendor/customer filtering**: always filter by `vendorname`/`customername` fields directly — **never** by searching product descriptions for a brand name. Brand products often don't contain the vendor's name in the description (e.g. Bidco's real products are "Sawa Soap", "Ushindi Detergent", not literally "Bidco"). This mistake was made once and caught only by cross-checking against a dedicated `supplier_inv.<vendor>` table.

5. **`supplier_inv.<vendor>` tables are the deepest, most complete history** for any given vendor — more complete than `public.controller4`, which only reliably starts around Jan-Mar 2026. When in doubt about vendor-level data, check `supplier_inv` first.

6. **After any live sync run**, commit both the `dags/scripts/` and `src/` copies together and push to both remotes.

---

## 3. Recurring technical gotchas

- **FDW + large foreign tables = timeouts.** The `fleet` table (18M+ rows, foreign table via FDW to the new server) cannot handle `DISTINCT`, unfiltered scans, or heavy joins performantly. Use the small, purpose-built `fleet_current_position` table (245 rows) instead whenever you just need "current vehicle list" or "where is X now".
- **Materialized/derived tables need scheduled refresh jobs**, not just manual rebuilds — `ops.daily_vehicle_performance_mat` went stale twice (once 21 days, once 7 days) before we built `gdl_refresh_daily_vehicle_performance` DAG (runs daily at 2am) to fix this permanently.
- **Text-typed numeric/date columns**: many tables (especially CDC-replicated ones) store dates and numbers as `character varying`. Always use `NULLIF(col,'')::numeric` or `::date` rather than a raw cast, to avoid errors on empty strings.
- **Duplicate keys within a single upsert batch**: `ON CONFLICT DO UPDATE` fails if the same key appears twice in one batch (common with pagination overlaps or pre-invoiced/post-invoiced duplicate lines). Always de-dupe the batch by the real conflict key before upserting.
- **`CREATE OR REPLACE VIEW` cannot change column types or order** — if a rebuild needs a different underlying column type (e.g. `character varying` vs `text`) or a different column order, you must `DROP VIEW` then `CREATE VIEW` fresh.
- **Views built on top of stale tables inherit the staleness invisibly.** Always trace a broken/slow view back to its actual source tables — sometimes the immediate table looks fine, but a `JOIN` further down (e.g. `public.shipments`) is the real stalled culprit.
- **Superset chart configs can silently diverge from correct math.** A "% achieved" metric averaged across branches (`AVG`) is not the same as the true company-wide ratio (`SUM(actual)/SUM(target)`) — the former can be wildly wrong when branches have very different target sizes. Prefer computing the correct ratio at the SQL layer, not relying on chart-level aggregation.

---

## 4. File/export conventions

- CSV exports for Logan go to `/home/logan/Music/` (his established convention, however unconventional it may look).
- Use `\copy (...) TO '<path>' WITH CSV HEADER;` for all exports — never plain `COPY` (which needs server-side file permissions).
- When a specific output format is requested (matching another system's report), match column names and order exactly, including capitalization (e.g. `"Tran Type"`, `"Invoice Nbr"`).

---

## 5. Communication style that's worked well

- Always state assumptions and verify with real query results before presenting a number as fact — never guess at data.
- When a fix is proposed, show the before/after verification (freshness check, row counts) rather than just asserting it worked.
- Flag risk *before* acting on schema changes that have dependents — check `pg_depend` for real dependencies before dropping or restructuring anything.
- Keep a running mental model of "is this table CDC-replicated (and possibly stale) or one we sync ourselves (and therefore trustworthy)?"

---

## 6. Suggested prompt opener for a new agent

> You are a data engineering assistant working with Logan (Kevin Bett) on GDL's (Gilani's Distributors Ltd) Postgres-based data pipeline, running on Airflow. The environment details, conventions, and known pitfalls are documented above — read them fully before making any changes. Always verify data freshness before trusting an existing table or view, prefer building direct Acumatica syncs over depending on CDC replication (which has a history of silent failures), and never assume — check with a real query every time.
