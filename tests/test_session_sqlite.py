"""T2-6:SQLite 会话后端独有装配用例。

通用接口契约(SQLite / Redis / Postgres 共用)已收归 tests/test_session_backends.py;
本文件只保留 SQLite 特有的 yaml 装配路径断言。
"""

from __future__ import annotations

from pathlib import Path

from mainspring.config import build_runner, build_store, load_config
from mainspring_session_sqlite import (
    SQLiteCheckpoint,
    SQLiteSessionStore,
    backend_factory,
    open_sqlite,
)


def _db(tmp_path: Path) -> Path:
    return tmp_path / "nested" / "session.db"


def test_yaml_assembly_resolves_sqlite_backend(tmp_path: Path) -> None:
    config = load_config(
        f"""
model:
  provider: ollama
  model: qwen3:14b
session:
  backend: sqlite
  path: {(_db(tmp_path)).as_posix()}
"""
    )
    store = build_store(config.session, backends={"sqlite": backend_factory})
    assert isinstance(store, SQLiteSessionStore)
    # build_runner 走同一条装配路径(checkpoint 由调用方注入,与 store 同源)
    _, checkpoint = open_sqlite(config.session.path)
    runner = build_runner(config, backends={"sqlite": backend_factory}, checkpoint=checkpoint)
    assert isinstance(runner.checkpoint, SQLiteCheckpoint)
