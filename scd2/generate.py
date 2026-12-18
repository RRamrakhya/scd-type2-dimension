"""Deterministic synthetic customer snapshots and order facts."""
from __future__ import annotations

import datetime as dt
import random

import sqlite3

from .dimension import Scd2Spec

CITIES = ["Paris", "Lyon", "Marseille", "Toulouse", "Nice", "Nantes", "Strasbourg", "Bordeaux", "Lille", "Rennes"]
SEGMENTS = ["consumer", "small_business", "enterprise"]
COLUMN_TYPES = {"customer_id": "INTEGER", "name": "TEXT", "email": "TEXT", "city": "TEXT", "segment": "TEXT"}
FIRST = ["Ana", "Ben", "Chloe", "Dev", "Elif", "Farid", "Gina", "Hugo", "Iris", "Jon", "Kira", "Leo", "Mina", "Noah"]
LAST = ["Martin", "Bernard", "Dubois", "Thomas", "Robert", "Richard", "Petit", "Durand", "Leroy", "Moreau"]


def initial_customers(n: int, rng: random.Random) -> dict[int, tuple]:
    out = {}
    for cid in range(1, n + 1):
        name = f"{rng.choice(FIRST)} {rng.choice(LAST)}"
        out[cid] = (cid, name, f"user{cid}@example.com", rng.choice(CITIES), rng.choice(SEGMENTS))
    return out


def next_day(state: dict[int, tuple], rng: random.Random, next_id: int) -> tuple[dict[int, tuple], int]:
    """Evolve a customer snapshot by one day: moves, segment upgrades, email changes, new and departed customers."""
    new = dict(state)
    ids = list(new)
    for cid in rng.sample(ids, int(len(ids) * 0.05)):          # 5% move city
        c = new[cid]
        new[cid] = (c[0], c[1], c[2], rng.choice([x for x in CITIES if x != c[3]]), c[4])
    for cid in rng.sample(ids, int(len(ids) * 0.03)):          # 3% change segment
        c = new[cid]
        new[cid] = (c[0], c[1], c[2], c[3], rng.choice([x for x in SEGMENTS if x != c[4]]))
    for cid in rng.sample(ids, int(len(ids) * 0.01)):          # 1% change email
        c = new[cid]
        new[cid] = (c[0], c[1], f"{c[1].split()[0].lower()}.{cid}@example.org", c[3], c[4])
    for cid in rng.sample(ids, max(1, int(len(ids) * 0.005))):  # 0.5% leave
        new.pop(cid, None)
    for _ in range(max(1, int(len(ids) * 0.01))):              # 1% new
        new[next_id] = (next_id, f"{rng.choice(FIRST)} {rng.choice(LAST)}", f"user{next_id}@example.com",
                        rng.choice(CITIES), rng.choice(SEGMENTS))
        next_id += 1
    return new, next_id


def load_staging(con: sqlite3.Connection, state: dict[int, tuple], name: str = "stg_customer") -> str:
    con.execute(f"DROP TABLE IF EXISTS {name}")
    con.execute(f"CREATE TABLE {name} (customer_id INTEGER, name TEXT, email TEXT, city TEXT, segment TEXT)")
    con.executemany(f"INSERT INTO {name} VALUES (?,?,?,?,?)", list(state.values()))
    return name


def make_orders(n: int, customer_ids: list[int], start: str, days: int, rng: random.Random) -> list[tuple]:
    return [(i, rng.choice(customer_ids), (dt.date.fromisoformat(start) + dt.timedelta(days=rng.randrange(days))).isoformat(), round(rng.uniform(10, 300), 2))
            for i in range(1, n + 1)]


def default_spec() -> Scd2Spec:
    return Scd2Spec()
