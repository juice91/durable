"""`eap_db.testing.delete_tenant_rows` (no Postgres needed)."""

from sqlalchemy import create_engine, text

from eap_db.testing import delete_tenant_rows


def test_only_the_named_tenant_in_the_named_tables_loses_rows():
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        for statement in (
            "CREATE TABLE child (tenant_id TEXT)", 'CREATE TABLE "order" (tenant_id TEXT)', "CREATE TABLE kept (tenant_id TEXT)",
            "INSERT INTO child VALUES ('a'), ('b')", """INSERT INTO "order" VALUES ('a'), ('b')""", "INSERT INTO kept VALUES ('a')",
        ):
            conn.execute(text(statement))
        delete_tenant_rows(conn, "a", "child", "order")  # a reserved word: the name is quoted
        left = {
            "child": conn.execute(text("SELECT tenant_id FROM child")).scalars().all(),
            "order": conn.execute(text('SELECT tenant_id FROM "order"')).scalars().all(),
            "kept": conn.execute(text("SELECT tenant_id FROM kept")).scalars().all(),
        }
    assert left == {"child": ["b"], "order": ["b"], "kept": ["a"]}
