r"""
Safe runtime migration script for multilingual NLP columns and TranslationCache table.
Run with: .\.venv\Scripts\python.exe scripts\migrate_language_columns.py
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from sqlalchemy import text
from app import app, db


def ensure_column(conn, table, column, col_def):
    try:
        res = conn.execute(text(f"PRAGMA table_info('{table}')"))
        cols = [
            r._mapping["name"] if hasattr(r, "_mapping") and "name" in r._mapping else r[1]
            for r in res
        ]
    except Exception:
        cols = []

    if column not in cols:
        conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {col_def}"))
        print(f"Added column {table}.{column}")
    else:
        print(f"Column {table}.{column} already exists")


if __name__ == "__main__":
    with app.app_context():
        db.create_all()
        with db.engine.connect() as conn:
            ensure_column(conn, "user", "preferred_language", "VARCHAR(30) DEFAULT 'Auto'")
            ensure_column(conn, "message", "language", "VARCHAR(30)")
            ensure_column(conn, "message", "detected_language", "VARCHAR(30)")
            try:
                conn.commit()
            except Exception:
                pass
    print("Multilingual database migration complete.")
