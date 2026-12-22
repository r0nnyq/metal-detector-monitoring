import os
import uuid

import pytest

from mdmon.config import load_config
from mdmon.storage import Storage

PG = os.environ.get("MDMON_TEST_PG")  # например postgresql://postgres@127.0.0.1:5433/postgres


@pytest.fixture
def store(tmp_path):
    """SQLite, а при заданном MDMON_TEST_PG — отдельная схема в PostgreSQL."""
    cfg = load_config()
    if not PG:
        yield Storage(tmp_path / "t.db", cfg.keys)
        return
    import psycopg
    schema = "t" + uuid.uuid4().hex
    with psycopg.connect(PG, autocommit=True) as c:
        c.execute(f"CREATE SCHEMA {schema}")
    s = Storage(f"{PG}?options=-csearch_path%3D{schema}", cfg.keys)
    yield s
    s.db.close()
    with psycopg.connect(PG, autocommit=True) as c:
        c.execute(f"DROP SCHEMA {schema} CASCADE")
