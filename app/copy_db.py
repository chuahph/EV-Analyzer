"""Copy everything from another database of this app into this one, once.

    COPY_FROM=postgresql://... DATABASE_URL=sqlite:////app/data/x.db python -m app.copy_db

For moving an install (scripts/setup/move.sh). The other database is only read.
The Tesla sign-in is left behind on purpose: its refresh token works once, so
two installs holding the same one sign each other out. Refuses a target that
already holds anything, and counts every table at the end.
"""
from __future__ import annotations

import os
import sys

from sqlalchemy import create_engine, func, inspect, select

from . import models, state  # noqa: F401  (models: registers the tables)
from .database import Base, engine, init_db

LEFT_BEHIND = (state.TOKEN_KEY, state.REFRESH_KEY)
BATCH = 200


def copy(source_url: str) -> dict[str, int]:
    if source_url.startswith("postgres://"):
        source_url = source_url.replace("postgres://", "postgresql://", 1)
    src = create_engine(source_url, future=True)
    init_db()
    there = inspect(src)
    names = set(there.get_table_names())
    if not {"vehicles", "drives", "settings"} <= names:
        raise SystemExit("that database is not one of this app")
    done: dict[str, int] = {}
    settings = Base.metadata.tables["settings"]
    with src.connect() as a, engine.begin() as b:
        if a.dialect.name == "postgresql":
            a.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        for t in Base.metadata.sorted_tables:
            if b.execute(select(func.count()).select_from(t)).scalar():
                raise SystemExit(f"this install already has {t.name}: nothing copied")
        for t in Base.metadata.sorted_tables:
            if t.name not in names:
                continue
            have = {c["name"] for c in there.get_columns(t.name)}
            cols = [c for c in t.columns if c.name in have]
            q = select(*cols)
            if t is settings:
                q = q.where(t.c.key.not_in(LEFT_BEHIND))
            want = a.execute(select(func.count()).select_from(q.subquery())).scalar() or 0
            rows = a.execution_options(stream_results=True).execute(q)
            while chunk := rows.mappings().fetchmany(BATCH):
                b.execute(t.insert(), [dict(r) for r in chunk])
            got = b.execute(select(func.count()).select_from(t)).scalar() or 0
            if got != want:
                raise SystemExit(f"{t.name}: {got} of {want} arrived, nothing kept")
            done[t.name] = got
    return done


if __name__ == "__main__":
    url = os.environ.get("COPY_FROM", "").strip()
    if not url:
        sys.exit("set COPY_FROM to the other database's address")
    try:
        n = copy(url)
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001  (never the address: it holds the password)
        text = str(getattr(exc, "orig", None) or exc)
        sys.exit("could not copy: " + text.replace(url, "<address>").strip().splitlines()[0][:200])
    print(f"copied {n.get('drives', 0)} trips, {n.get('charges', 0)} charges, "
          f"{n.get('places', 0)} places, {n.get('park_photos', 0)} parking photos")
