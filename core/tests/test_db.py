import sqlite3
import time

from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from freeread.config import DataPaths
from freeread.infra.db import migrate
from freeread.infra.db.base import Base, include_name, new_ulid, utcnow
from freeread.infra.db.engine import make_engine
from freeread.infra.db.models import ItemRow, SettingRow
from freeread.infra.search import fts


def test_data_dir_layout(tmp_path):
    paths = DataPaths(tmp_path / "FreeRead").ensure()
    for d in ("documents", "zotero-snapshots", "models", "logs"):
        assert (tmp_path / "FreeRead" / d).is_dir()
    assert paths.document_dir("d_x") == tmp_path / "FreeRead" / "documents" / "d_x"


def test_fresh_database_upgrades_to_head_without_backup(tmp_path):
    db = tmp_path / "freeread.db"
    engine = make_engine(db)
    assert migrate.upgrade(engine, db) is None
    assert migrate.current_revision(engine) == migrate.head_revision()
    tables = set(inspect(engine).get_table_names())
    assert {"items", "documents", "blocks", "translations", "jobs", "settings"} <= tables
    assert list(tmp_path.glob("*.bak-*")) == []
    # 再次启动不做任何事
    assert migrate.upgrade(engine, db) is None


def test_pragmas(tmp_path):
    engine = make_engine(tmp_path / "freeread.db")
    with engine.connect() as conn:
        assert conn.execute(text("PRAGMA foreign_keys")).scalar() == 1
        assert conn.execute(text("PRAGMA journal_mode")).scalar() == "wal"


def test_migrations_match_models(tmp_path):
    """模型改了却忘记生成迁移时失败。"""
    db = tmp_path / "freeread.db"
    engine = make_engine(db)
    migrate.upgrade(engine, db)
    with engine.connect() as conn:
        mc = MigrationContext.configure(conn, opts={"include_name": include_name})
        diff = compare_metadata(mc, Base.metadata)
    assert diff == []


def test_items_fts_upgrade_and_downgrade(tmp_path):
    path = tmp_path / "old.db"
    engine = make_engine(path)
    config = migrate.alembic_config(engine)
    migrate.command.upgrade(config, "0013")
    with Session(engine) as session, session.begin():
        session.add(ItemRow(id="old", title="已有文献", item_type="article"))
    assert migrate.upgrade(engine, path) == tmp_path / "old.db.bak-0013"
    with engine.begin() as connection:
        assert (
            connection.scalar(text("SELECT title FROM items_fts WHERE items_fts MATCH '已有文献'"))
            == "已有文献"
        )
        connection.execute(text("UPDATE items SET title = 'changed' WHERE id = 'old'"))
        assert not connection.scalar(
            text("SELECT title FROM items_fts WHERE items_fts MATCH '已有文献'")
        )
        assert (
            connection.scalar(text("SELECT title FROM items_fts WHERE items_fts MATCH 'change'"))
            == "changed"
        )
    migrate.command.downgrade(config, "0013")
    with Session(engine) as session:
        assert session.get(ItemRow, "old").title == "changed"
    assert "items_fts" not in inspect(engine).get_table_names()


def test_upgrade_backs_up_existing_database(tmp_path, monkeypatch):
    db = tmp_path / "freeread.db"
    engine = make_engine(db)
    migrate.upgrade(engine, db)
    with engine.begin() as conn:
        conn.execute(SettingRow.__table__.insert().values(key="k", value="v"))
    old = migrate.current_revision(engine)

    upgraded = []
    monkeypatch.setattr(migrate, "head_revision", lambda: "future")
    monkeypatch.setattr(migrate.command, "upgrade", lambda cfg, rev: upgraded.append(rev))
    backup = migrate.upgrade(engine, db)

    assert backup == tmp_path / f"freeread.db.bak-{old}"
    assert upgraded == ["head"]
    with sqlite3.connect(backup) as conn:
        assert conn.execute("SELECT key FROM settings").fetchall() == [("k",)]


def test_ulid_and_timestamps():
    a = new_ulid()
    time.sleep(0.002)
    b = new_ulid()
    assert len(a) == 26 and a < b
    assert utcnow().endswith("Z")


def test_ulid_monotonic_within_millisecond():
    # 同一毫秒内连续生成也必须严格递增，否则按 id 排序的同毫秒行顺序随机
    ids = [new_ulid() for _ in range(2000)]
    assert ids == sorted(ids) and len(set(ids)) == len(ids)


def test_qa_tree_migration_chains_linear_sessions(tmp_path):
    """0011：M2 的线性对话里 parent_id 为空的轮次接到前一轮上，每个对话的第一轮仍是根。"""
    db = tmp_path / "freeread.db"
    engine = make_engine(db)
    migrate.command.upgrade(migrate.alembic_config(engine), "0010")
    with engine.begin() as conn:
        conn.execute(text("PRAGMA foreign_keys=OFF"))
        for sid in ("s1", "s2"):
            conn.execute(
                text(
                    "INSERT INTO qa_sessions (id, doc_id, scope, title, created_at, updated_at)"
                    " VALUES (:id, 'd', 'doc:d', '', 't', 't')"
                ),
                {"id": sid},
            )
        nodes = [
            ("n1", "s1", None, "1"),
            ("n2", "s1", "n1", "2"),
            ("n3", "s1", None, "3"),
            ("m1", "s2", None, "1"),
        ]
        for nid, sid, parent, at in nodes:
            conn.execute(
                text(
                    "INSERT INTO qa_nodes (id, session_id, parent_id, question, answer, citations,"
                    " stats, model, prompt_version, status, created_at)"
                    " VALUES (:id, :sid, :p, 'q', 'a', '[]', '{}', 'm', 'v', 'ok', :at)"
                ),
                {"id": nid, "sid": sid, "p": parent, "at": at},
            )
    migrate.upgrade(engine, db)
    with engine.connect() as conn:
        rows = dict(conn.execute(text("SELECT id, parent_id FROM qa_nodes")).all())
    assert rows == {"n1": None, "n2": "n1", "n3": "n2", "m1": None}


def test_fts_external_content_round_trip(tmp_path):
    db = tmp_path / "freeread.db"
    engine = make_engine(db)
    cfg = migrate.alembic_config(engine)
    migrate.command.upgrade(cfg, "0012")
    legacy = [(12, "search target 中文", "doc_a", "b0"), (17, "search other", "doc_b", "b0")]
    sql = "SELECT rowid, text, doc_id, block_id FROM blocks_fts ORDER BY rowid"
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO blocks_fts(rowid, text, doc_id, block_id) VALUES (?, ?, ?, ?)", legacy
        )
        ranking = conn.exec_driver_sql(
            "SELECT rowid, bm25(blocks_fts) FROM blocks_fts WHERE blocks_fts MATCH 'search' ORDER BY 2"
        ).all()

    migrate.upgrade(engine, db)
    with Session(engine) as s:
        assert s.execute(text(sql)).all() == legacy
        assert (
            s.execute(
                text(
                    "SELECT rowid, bm25(blocks_fts) FROM blocks_fts WHERE blocks_fts MATCH 'search' ORDER BY 2"
                )
            ).all()
            == ranking
        )
        assert [hit.block_id for hit in fts.search(s, "中文", "doc_a")] == ["b0"]
        plan = s.execute(
            text("EXPLAIN QUERY PLAN DELETE FROM blocks_fts_source WHERE doc_id = 'doc_a'")
        ).all()
        assert any("ix_blocks_fts_source_doc_id" in row[-1] for row in plan)
        fts.delete_doc(s, "doc_a")
        assert [hit.doc_id for hit in fts.search(s, "search")] == ["doc_b"]
        s.rollback()

    migrate.command.downgrade(cfg, "0012")
    with engine.connect() as conn:
        assert conn.exec_driver_sql(sql).all() == legacy
        assert (
            conn.exec_driver_sql(
                "SELECT rowid, bm25(blocks_fts) FROM blocks_fts WHERE blocks_fts MATCH 'search' ORDER BY 2"
            ).all()
            == ranking
        )
