"""标题与作者的 trigram 候选索引。"""

from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("UPDATE alembic_version SET version_num = version_num WHERE 0")
    op.execute(
        "CREATE VIRTUAL TABLE items_fts USING fts5("
        "title, authors, tokenize='trigram', content='items', content_rowid='rowid')"
    )
    op.execute("INSERT INTO items_fts(items_fts) VALUES ('rebuild')")
    add = "INSERT INTO items_fts(rowid,title,authors) VALUES(new.rowid,new.title,new.authors);"
    remove = (
        "INSERT INTO items_fts(items_fts,rowid,title,authors) "
        "VALUES('delete',old.rowid,old.title,old.authors);"
    )
    for name, event, sql in (
        ("insert", "INSERT", add),
        ("delete", "DELETE", remove),
        ("update", "UPDATE OF title,authors", remove + add),
    ):
        op.execute(f"CREATE TRIGGER items_fts_{name} AFTER {event} ON items BEGIN {sql} END")


def downgrade() -> None:
    op.execute("UPDATE alembic_version SET version_num = version_num WHERE 0")
    for name in ("insert", "delete", "update"):
        op.execute(f"DROP TRIGGER items_fts_{name}")
    op.execute("DROP TABLE items_fts")
