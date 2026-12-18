# Slowly Changing Dimension, Type 2, in SQL

Keep the full history of how a customer (or product, or account) changed over time, so reports show where a customer *was* when they bought, not where they live today.

[![CI](https://github.com/RRamrakhya/scd-type2-dimension/actions/workflows/ci.yml/badge.svg)](https://github.com/RRamrakhya/scd-type2-dimension/actions/workflows/ci.yml)

**Author:** Kareena Ramrakhya · [github.com/RRamrakhya](https://github.com/RRamrakhya)

## The production problem

A dimension table such as `dim_customer` holds attributes that change: city, segment, plan. If you overwrite the old value (**SCD Type 1**), history is gone, and last year's revenue by city silently changes every time someone moves. **SCD Type 2** keeps every version as its own row with a validity period:

```
sk   | customer_id | city  | segment        | valid_from | valid_to   | is_current
79   | 1017        | Lille | consumer       | 2026-01-01 | 2026-01-02 | false
2006 | 1017        | Lille | small_business | 2026-01-02 | 2026-01-03 | false
2198 | 1017        | Lille | consumer       | 2026-01-03 | 9999-12-31 | true
```

A fact row is joined to the version that was valid **at the time of the fact**. This repo implements the loader, proves it is correct, and quantifies what goes wrong without it.

## How it works

Each load receives a **full snapshot** of the source table for one date and compares it with the current dimension rows:

1. A hash (`md5`, registered as a SQL function in SQLite; `HASHBYTES` in SQL Server, `MD5` in Snowflake) of the *tracked* columns (`name`, `email`, `city`, `segment` by default) is computed for each incoming row and compared with the stored `row_hash`.
2. **New** key → insert a current row.
3. **Changed** hash → close the current row (`valid_to = snapshot date`, `is_current = false`) and insert a new current row.
4. **Missing** from the snapshot → close the current row (a deleted/churned customer keeps its history).
5. **Unchanged** → do nothing.

Rules that make it safe to run in production:

* **Half-open intervals** `[valid_from, valid_to)`: no overlaps, no gaps, and "as of date D" is simply `valid_from <= D < valid_to`.
* **Open-ended rows use `9999-12-31`**, not `NULL`, so range joins need no special case.
* **Load log table**: loading the same snapshot date twice is a no-op, and an *older* snapshot than one already loaded is rejected (it would corrupt the history).
* **Input validation**: duplicate or NULL business keys in a snapshot are rejected before any write.
* **Atomic**: each load is one `BEGIN … COMMIT`; any error rolls everything back.
* **Integrity check** (`check_integrity`): exactly one current row per key, no overlapping periods, no gaps between versions. It runs after every load in the demo and in the tests.

## Architecture

```mermaid
flowchart LR
  SNAP["Daily full snapshot<br/>of source table"] --> STG[("staging table")]
  STG --> HASH["hash tracked columns<br/>md5(name, email, city, segment)"]
  HASH --> CMP{"compare with<br/>current dimension rows"}
  DIM[("dim_customer<br/>sk, valid_from, valid_to, is_current")] --> CMP
  CMP -->|"new key"| INS["insert current row"]
  CMP -->|"hash changed"| CLOSE["close old row + insert new row"]
  CMP -->|"missing from snapshot"| CLOSE2["close row"]
  INS --> DIM
  CLOSE --> DIM
  CLOSE2 --> DIM
  DIM --> FACT["fact join<br/>order_date between valid_from and valid_to"]
```

The diagram above is Mermaid, which GitHub renders directly. The same diagram is exported as an image at `docs/architecture.png` (source: `docs/architecture.mmd`).

![Architecture diagram](docs/architecture.png)

### How this maps to Azure, Snowflake, Databricks and SQL Server

The loader runs on SQLite so it is runnable anywhere. The same two-step logic is written for the platforms you work with in `sql/`:

| File | Platform | What it shows |
|---|---|---|
| `sql/snowflake_scd2.sql` | Snowflake | UPDATE to close changed rows, then INSERT new versions, inside one transaction; notes on Time Travel for audits and on a Stream + Task to automate it |
| `sql/sqlserver_scd2.sql` | SQL Server / Azure SQL (SSMS) | `usp_load_dim_customer` using `HASHBYTES`, `TRY/CATCH` and `THROW`, ready to be called from an ADF Stored Procedure activity |

Consumers: Power BI relationships to a Type 2 dimension should join on the surrogate key stored in the fact table (or use an as-of view), not on `customer_id`. Both SQL files are reference scripts and are **not executed in CI**.

## Data

Fully **synthetic** (seeded generator in `scd2/generate.py`): 2,000 customers over five daily snapshots in which, each day, about 9% of customers change city or segment, 10 disappear and 20 are new, plus 20,000 synthetic orders to demonstrate the reporting impact. No real people or datasets are involved.

## Real output

Unedited output of `python -m scd2.demo`, also saved in `docs/demo_output.txt`:

```text
== Loading five daily full snapshots of 2,000 customers
  2026-01-01: new=2000 changed=0 deleted=0 unchanged=0   dim rows=2000 (current=2000)
  2026-01-02: new=20 changed=172 deleted=10 unchanged=1818   dim rows=2192 (current=2010)
  2026-01-03: new=20 changed=176 deleted=10 unchanged=1824   dim rows=2388 (current=2020)
  2026-01-04: new=20 changed=178 deleted=10 unchanged=1832   dim rows=2586 (current=2030)
  2026-01-05: new=20 changed=178 deleted=10 unchanged=1842   dim rows=2784 (current=2040)

== Idempotency / ordering guards
  re-load of 2026-01-05 -> 2026-01-05: already loaded, skipped
  out-of-order load rejected: snapshot 2025-12-31 is older than the latest loaded snapshot 2026-01-05
  integrity problems: none

== Version history of one customer that changed more than once
   (79, 'Lille', 'consumer', '2026-01-01', '2026-01-02', 0)
   (2006, 'Lille', 'small_business', '2026-01-02', '2026-01-03', 0)
   (2198, 'Lille', 'consumer', '2026-01-03', '9999-12-31', 1)

== Time travel: the dimension as of 2026-01-02 equals the snapshot received that day
  reconstructed == original snapshot: True

== Why it matters: revenue by city, attributed at order time vs. with today's city
  city           as-of join (SCD2)   current-only join    difference
  Bordeaux                 352,867             337,082       -15,785
  Rennes                   332,689             335,134         2,445
  Lyon                     326,679             327,246           567
  Toulouse                 325,163             314,829       -10,334
  Strasbourg               309,650             321,194        11,544
  orders attributed to a different city by the two joins: 1,883 of 20,000
```

### Reading the output

* The dimension grows from 2,000 rows to 2,784 while current rows stay near the real customer count: history is accumulating instead of being overwritten.
* **Time travel works**: rebuilding "the dimension as of 2026-01-02" reproduces the snapshot received that day exactly (`True`). That equality is the strongest correctness test for any SCD2 implementation.
* **Why it matters**: joining orders to the *current* customer row (the common mistake) attributes **1,883 of 20,000 orders** to a different city than the one the customer had at order time, and shifts revenue per city by thousands (for example Bordeaux 352,867 vs 337,082).

## Design decisions and trade-offs

* **Hash-based change detection** compares one value per row instead of every column, and makes the set of tracked columns an explicit, reviewable list (`Scd2Spec`). Columns you do *not* track (for example a "last login" timestamp) never create versions.
* **Surrogate key** per version: facts can reference a version directly if you prefer to resolve the join at load time instead of query time.
* **Full snapshots vs change feeds**: this loader needs the whole table each time, which is simple and self-healing. For a change feed (CDC), see the sibling repo `cdc-merge-upsert-pipeline`.
* **Daily grain.** Two changes on the same day collapse into one version. If you need intra-day history you need event timestamps, not snapshots.

## Tests

`python -m pytest -q` runs 10 tests: first load, changed/new/deleted/unchanged classification, closing and reopening of versions, idempotent re-load, rejection of out-of-order snapshots and duplicate/NULL keys, atomic rollback, the integrity check catching deliberately corrupted history, and the time-travel property for every historical snapshot.

## Limitations

* The runnable loader uses SQLite so anyone can run it. The Snowflake and SQL Server versions in `sql/` are reference scripts and are **not executed in CI**; check them in your own environment before relying on them.
* Late-arriving *dimension* changes (a change effective in the past, delivered today) are rejected, not back-filled. Supporting them needs a re-build of the affected key's history.

## Further reading (search by title)

* Ralph Kimball, *The Data Warehouse Toolkit*: "Slowly Changing Dimension Techniques", Type 2.

## Run it yourself

Requires Python 3.12 or newer (CI uses 3.12). Everything runs locally and offline; no accounts, keys or downloads are needed.

```bash
git clone https://github.com/RRamrakhya/scd-type2-dimension.git
cd scd-type2-dimension
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m pytest -q                # 10 tests
python -m scd2.demo
```

## Project layout

```text
scd-type2-dimension/
├── .github/
│   └── workflows/
│       └── ci.yml
├── docs/
│   ├── architecture.mmd
│   ├── architecture.png
│   └── demo_output.txt
├── scd2/
│   ├── __init__.py
│   ├── demo.py
│   ├── dimension.py
│   └── generate.py
├── sql/
│   ├── snowflake_scd2.sql
│   └── sqlserver_scd2.sql
├── tests/
│   └── test_scd2.py
├── .gitignore
└── requirements.txt
```

A GitHub Actions workflow (`.github/workflows/ci.yml`) installs the pinned requirements, runs the tests and the demo on every push.

