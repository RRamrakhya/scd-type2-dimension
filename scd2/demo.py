"""Run: python -m scd2.demo"""
from __future__ import annotations

import datetime as dt
import random

from . import generate as g
from .dimension import Scd2Spec, apply_snapshot, as_of_view_sql, check_integrity, connect, create_dimension


def main() -> None:
    rng = random.Random(11)
    spec = Scd2Spec()
    con = connect()
    create_dimension(con, spec, g.COLUMN_TYPES)

    state, next_id = g.initial_customers(2_000, rng), 2_001
    days = [f"2026-01-{d:02d}" for d in range(1, 6)]
    snapshots = {}
    print("== Loading five daily full snapshots of 2,000 customers")
    for day in days:
        if day != days[0]:
            state, next_id = g.next_day(state, rng, next_id)
        snapshots[day] = dict(state)
        stats = apply_snapshot(con, spec, g.load_staging(con, state), day)
        rows = con.execute("SELECT count(*), count(*) FILTER (WHERE is_current = 1) FROM dim_customer").fetchone()
        print(f"  {stats}   dim rows={rows[0]} (current={rows[1]})")

    print("\n== Idempotency / ordering guards")
    print("  re-load of 2026-01-05 ->", apply_snapshot(con, spec, "stg_customer", days[-1]))
    try:
        apply_snapshot(con, spec, "stg_customer", "2025-12-31")
    except ValueError as exc:
        print("  out-of-order load rejected:", str(exc).split(";")[0])
    print("  integrity problems:", check_integrity(con, spec) or "none")

    print("\n== Version history of one customer that changed more than once")
    cid = con.execute("SELECT customer_id FROM dim_customer GROUP BY customer_id HAVING count(*) > 2 ORDER BY customer_id LIMIT 1").fetchone()[0]
    for r in con.execute(f"SELECT sk, city, segment, valid_from, valid_to, is_current FROM dim_customer WHERE customer_id={cid} ORDER BY valid_from").fetchall():
        print("  ", r)

    print("\n== Time travel: the dimension as of 2026-01-02 equals the snapshot received that day")
    d = "2026-01-02"
    asof = con.execute("SELECT customer_id, name, email, city, segment FROM dim_customer WHERE ? >= valid_from AND ? < valid_to ORDER BY 1", (d, d)).fetchall()
    print("  reconstructed == original snapshot:", asof == sorted(snapshots[d].values()))

    print("\n== Why it matters: revenue by city, attributed at order time vs. with today's city")
    orders = g.make_orders(20_000, list(snapshots[days[0]]), days[0], 5, rng)
    con.execute("DROP TABLE IF EXISTS fact_orders")
    con.execute("CREATE TABLE fact_orders (order_id INTEGER, customer_id INTEGER, order_date TEXT, amount REAL)")
    con.executemany("INSERT INTO fact_orders VALUES (?,?,?,?)", orders)
    q = f"""
        SELECT d.city, round(sum(f.amount)) AS revenue
        FROM fact_orders f JOIN dim_customer d ON {as_of_view_sql(spec, 'f.order_date')}
        GROUP BY 1"""
    scd2 = dict(con.execute(q).fetchall())
    cur = dict(con.execute("SELECT d.city, round(sum(f.amount)) FROM fact_orders f JOIN dim_customer d ON d.customer_id=f.customer_id AND d.is_current = 1 GROUP BY 1").fetchall())
    print(f"  {'city':<12}{'as-of join (SCD2)':>20}{'current-only join':>20}{'difference':>14}")
    for city in sorted(scd2, key=scd2.get, reverse=True)[:5]:
        print(f"  {city:<12}{scd2[city]:>20,.0f}{cur.get(city, 0):>20,.0f}{cur.get(city, 0) - scd2[city]:>14,.0f}")
    moved = con.execute("SELECT count(DISTINCT f.order_id) FROM fact_orders f JOIN dim_customer a ON a.customer_id=f.customer_id AND f.order_date >= a.valid_from AND f.order_date < a.valid_to JOIN dim_customer c ON c.customer_id=f.customer_id AND c.is_current = 1 WHERE a.city <> c.city").fetchone()[0]
    print(f"  orders attributed to a different city by the two joins: {moved:,} of {len(orders):,}")


if __name__ == "__main__":
    main()
