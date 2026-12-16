"""Run online against the same SQLite path selected by the application."""

from functools import lru_cache

from alembic import context

from app.core.database import get_engine
from app.core.db_models import Base


def sqlite_comparison(conn):
    # SQLite reflection loses ON DELETE on inline REFERENCES. Suppress only
    # pairs that SQLite itself reports as identical to the declared FK.
    @lru_cache(None)
    def inline_keys(table):
        return set(
            conn.exec_driver_sql(
                'SELECT "from", "table", "to", on_delete, on_update FROM pragma_foreign_key_list(?)',
                (table,),
            )
        )

    def include_object(obj, name, type_, reflected, compare_to):
        if type_ != "foreign_key_constraint" or len(obj.elements) != 1:
            return True
        table = obj.table.name
        model = Base.metadata.tables.get(table)
        if model is None:
            return True
        key = obj.elements[0]
        for fk in model.foreign_keys:
            if fk.parent.name != key.parent.name or fk.target_fullname != key.target_fullname:
                continue
            signature = (
                fk.parent.name,
                fk.column.table.name,
                fk.column.name,
                fk.ondelete or "NO ACTION",
                fk.onupdate or "NO ACTION",
            )
            if fk.ondelete and signature in inline_keys(table):
                return False
        return True

    return include_object


def run_migrations():
    if context.is_offline_mode():
        raise RuntimeError("The SQLite baseline requires online schema inspection")
    config = context.config
    engine = config.attributes.get("engine") or get_engine()
    with engine.connect() as conn:
        if conn.exec_driver_sql("PRAGMA journal_mode=WAL").scalar_one().lower() != "wal":
            raise RuntimeError("SQLite WAL mode could not be enabled")
        # This dedicated NullPool connection is closed after migration. FK
        # enforcement on application sessions is never switched off.
        conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            context.configure(
                connection=conn,
                target_metadata=Base.metadata,
                render_as_batch=True,
                transactional_ddl=True,
                compare_server_default=True,
                include_object=sqlite_comparison(conn),
            )
            context.run_migrations()
            if conn.exec_driver_sql("PRAGMA foreign_key_check").first():
                raise RuntimeError("SQLite foreign key check failed during migration")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


run_migrations()
