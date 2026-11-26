# GDL Database Schema Reference — learned facts

This file is Jarvis's growing memory of specific tables, columns, and
patterns discovered while working with the GDL database. Unlike the
handover doc (conventions and gotchas), this is the concrete "what's
actually in the database" reference — added to automatically via the
remember_db_fact tool, and seeded manually below from earlier discovery.

## fleet_current_position (foreign table, public schema)

Live vehicle positions. Columns: object_id (bigint), name (text),
timestamp (timestamptz), latitude (double), longitude (double), speed
(double), ignition (text), fuel_level (double), updated_at (timestamptz),
plate (text). Small table (~245 rows) — always prefer this over the raw
18M-row `fleet` foreign table for "where is vehicle X now" type questions.

## Vehicle location classification: "In Market" vs "At Warehouse"

- `public.warehouse_status_geofence` — STALE, do not use for live
  classification (was ~7 weeks out of date as of 2026-09-16).
- `geodata.gdl_warehouses1` — the LIVE warehouse geofence reference,
  polygon geometry (WKB), covers 12 branches. This is the correct table
  to spatially join against `fleet_current_position` to classify each
  vehicle as "At Warehouse" (inside a warehouse polygon) vs "In Market"
  (outside all polygons), live/right now.

## gdl_tonnage (public schema)

Primary tonnage/shipment table. Primary key: shipmentnbr. Columns include:
warehouse_id, to_warehouse, asset_id, type, status, shipped_quantity,
shipped_weight, vehicle_reg_no, last_modified (text — cast with
NULLIF(last_modified,'')::timestamp, never a raw cast), picklistno,
packlistno, account_id, customer_id, branch, order_type, order_nbr,
synced_at (timestamptz, has a default of now()).

Freshness check pattern:
```sql
SELECT max(NULLIF(last_modified,'')::timestamp) AS max_last_modified,
       max(synced_at) AS max_synced_at, CURRENT_TIMESTAMP AS now
FROM gdl_tonnage;
```

Other tonnage-related tables that exist (for reference, not all explored
in depth yet): `branches.<branch>_gdl_tonnage_pivot` (one per branch, 11
branches), `ops.invoiced_tonnage`, `ops.sales_order_tonnage`,
`public.vehicle_tonnage`, `public.branch_tonnage_targets`,
`public.accumulated_tonnage_staging`, `public.gdl_tonnage_pivot`,
`public.acctonnage` / `public.gdl_acctonnage`.
