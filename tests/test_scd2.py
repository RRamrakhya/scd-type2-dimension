import random

import pytest

from scd2 import Scd2Spec, apply_snapshot, check_integrity, connect, create_dimension
from scd2 import generate as g

D = lambda n: f"2026-01-{n:02d}"  # noqa: E731
HIGH = "9999-12-31"


@pytest.fixture()
def env():
    con, spec = connect(), Scd2Spec()
    create_dimension(con, spec, g.COLUMN_TYPES)
    return con, spec


def stage(con, rows):
    con.execute("DROP TABLE IF EXISTS stg")
    con.execute("CREATE TABLE stg (customer_id INTEGER, name TEXT, email TEXT, city TEXT, segment TEXT)")
    con.executemany("INSERT INTO stg VALUES (?,?,?,?,?)", rows)
    return "stg"


A = (1, "Ana Martin", "a@x.com", "Paris", "consumer")
B = (2, "Ben Petit", "b@x.com", "Lyon", "consumer")


def test_first_load_makes_everything_current(env):
    con, spec = env
    s = apply_snapshot(con, spec, stage(con, [A, B]), D(1))
    assert (s.new, s.changed, s.deleted, s.unchanged) == (2, 0, 0, 0)
    assert con.execute("SELECT count(*), count(*) FILTER (WHERE is_current = 1) FROM dim_customer").fetchone() == (2, 2)


def test_unchanged_snapshot_creates_no_versions(env):
    con, spec = env
    apply_snapshot(con, spec, stage(con, [A, B]), D(1))
    s = apply_snapshot(con, spec, stage(con, [A, B]), D(2))
    assert (s.new, s.changed, s.unchanged) == (0, 0, 2)
    assert con.execute("SELECT count(*) FROM dim_customer").fetchone()[0] == 2


def test_change_closes_old_version_and_opens_new_one(env):
    con, spec = env
    apply_snapshot(con, spec, stage(con, [A]), D(1))
    moved = (1, "Ana Martin", "a@x.com", "Lyon", "consumer")
    apply_snapshot(con, spec, stage(con, [moved]), D(3))
    rows = con.execute("SELECT city, valid_from, valid_to, is_current FROM dim_customer ORDER BY valid_from").fetchall()
    assert rows == [("Paris", D(1), D(3), 0), ("Lyon", D(3), HIGH, 1)]


def test_same_snapshot_twice_is_a_noop(env):
    con, spec = env
    apply_snapshot(con, spec, stage(con, [A, B]), D(1))
    again = apply_snapshot(con, spec, "stg", D(1))
    assert again.skipped
    assert con.execute("SELECT count(*) FROM dim_customer").fetchone()[0] == 2


def test_out_of_order_snapshot_rejected(env):
    con, spec = env
    apply_snapshot(con, spec, stage(con, [A]), D(5))
    with pytest.raises(ValueError, match="date order"):
        apply_snapshot(con, spec, "stg", D(4))


def test_duplicate_or_null_keys_rejected_and_nothing_written(env):
    con, spec = env
    with pytest.raises(ValueError, match="duplicate"):
        apply_snapshot(con, spec, stage(con, [A, A]), D(1))
    assert con.execute("SELECT count(*) FROM dim_customer").fetchone()[0] == 0
    with pytest.raises(ValueError, match="duplicate or NULL"):
        apply_snapshot(con, spec, stage(con, [(None, "x", "x", "x", "x")]), D(1))


def test_deleted_key_is_closed_and_reappearance_gets_new_version(env):
    con, spec = env
    apply_snapshot(con, spec, stage(con, [A, B]), D(1))
    s = apply_snapshot(con, spec, stage(con, [A]), D(2))
    assert s.deleted == 1
    assert con.execute("SELECT count(*) FROM dim_customer WHERE customer_id=2 AND is_current = 1").fetchone()[0] == 0
    apply_snapshot(con, spec, stage(con, [A, B]), D(4))
    rows = con.execute("SELECT valid_from, valid_to FROM dim_customer WHERE customer_id=2 ORDER BY valid_from").fetchall()
    assert rows == [(D(1), D(2)), (D(4), HIGH)]
    assert check_integrity(con, spec) == []


def test_surrogate_keys_are_unique_and_never_reused(env):
    con, spec = env
    apply_snapshot(con, spec, stage(con, [A, B]), D(1))
    apply_snapshot(con, spec, stage(con, [(1, "Ana Martin", "a@x.com", "Nice", "consumer"), B]), D(2))
    sks = [r[0] for r in con.execute("SELECT sk FROM dim_customer").fetchall()]
    assert len(sks) == len(set(sks)) == 3


def test_time_travel_reproduces_every_historical_snapshot(env):
    """Strongest property: for every load date, 'dimension as of that date' == the snapshot received that day."""
    con, spec = env
    rng = random.Random(5)
    state, next_id, snaps = g.initial_customers(300, rng), 301, {}
    for d in range(1, 9):
        if d > 1:
            state, next_id = g.next_day(state, rng, next_id)
        snaps[D(d)] = sorted(state.values())
        apply_snapshot(con, spec, g.load_staging(con, state), D(d))
    assert check_integrity(con, spec) == []
    for day, expected in snaps.items():
        got = con.execute(
            "SELECT customer_id, name, email, city, segment FROM dim_customer WHERE ? >= valid_from AND ? < valid_to ORDER BY 1",
            (day, day)).fetchall()
        assert got == expected, day


def test_integrity_check_detects_corruption(env):
    con, spec = env
    apply_snapshot(con, spec, stage(con, [A]), D(1))
    con.execute("INSERT INTO dim_customer (customer_id, name, email, city, segment, row_hash, valid_from, valid_to, is_current) SELECT customer_id, name, email, city, segment, row_hash, valid_from, valid_to, is_current FROM dim_customer")
    problems = {p for p, _ in check_integrity(con, spec)}
    assert {"overlapping_versions", "multiple_current_versions"} <= problems
