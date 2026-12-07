"""按 doc_id 索引全文检索内容表。"""

from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # SQLite 的旧式事务模式不会为 DDL 启动事务。先执行 DML，让换表和版本号一起提交。
    op.execute("UPDATE alembic_version SET version_num = version_num WHERE 0")
    op.execute(
        "CREATE TABLE blocks_fts_source ("
        "rowid INTEGER PRIMARY KEY, text TEXT, doc_id TEXT, block_id TEXT)"
    )
    op.execute(
        "INSERT INTO blocks_fts_source(rowid, text, doc_id, block_id) "
        "SELECT rowid, text, doc_id, block_id FROM blocks_fts"
    )
    op.execute("CREATE INDEX ix_blocks_fts_source_doc_id ON blocks_fts_source(doc_id)")
    op.execute("DROP TABLE blocks_fts")
    op.execute(
        "CREATE VIRTUAL TABLE blocks_fts USING fts5("
        "text, doc_id UNINDEXED, block_id UNINDEXED, tokenize='trigram', "
        "content='blocks_fts_source', content_rowid='rowid')"
    )
    op.execute("INSERT INTO blocks_fts(blocks_fts) VALUES ('rebuild')")
    op.execute("""
        CREATE TRIGGER blocks_fts_source_insert AFTER INSERT ON blocks_fts_source BEGIN
            INSERT INTO blocks_fts(rowid, text, doc_id, block_id)
            VALUES (new.rowid, new.text, new.doc_id, new.block_id);
        END
    """)
    op.execute("""
        CREATE TRIGGER blocks_fts_source_delete AFTER DELETE ON blocks_fts_source BEGIN
            INSERT INTO blocks_fts(blocks_fts, rowid, text, doc_id, block_id)
            VALUES ('delete', old.rowid, old.text, old.doc_id, old.block_id);
        END
    """)


def downgrade() -> None:
    op.execute("UPDATE alembic_version SET version_num = version_num WHERE 0")
    op.execute("DROP TABLE blocks_fts")
    op.execute(
        "CREATE VIRTUAL TABLE blocks_fts USING fts5("
        "text, doc_id UNINDEXED, block_id UNINDEXED, tokenize='trigram')"
    )
    op.execute(
        "INSERT INTO blocks_fts(rowid, text, doc_id, block_id) "
        "SELECT rowid, text, doc_id, block_id FROM blocks_fts_source"
    )
    op.execute("DROP TABLE blocks_fts_source")
