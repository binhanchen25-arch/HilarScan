"""Map normalized distribution names to their original SQLite spellings."""
import re


def normalize(name):
    return re.sub(r'[-_.]+', '-', name).lower()


def has_package_names(db):
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'package_names'"
    ).fetchone() is not None


def build_package_names(db, *, temporary=False):
    """Build the lookup in the caller's transaction, preserving distinct spellings."""
    schema = 'temp' if temporary else 'main'
    db.execute(f'''
        CREATE TABLE IF NOT EXISTS {schema}.package_names (
            normalized_name TEXT NOT NULL,
            original_name TEXT NOT NULL,
            PRIMARY KEY (normalized_name, original_name)
        ) WITHOUT ROWID
    ''')
    db.execute(f'DELETE FROM {schema}.package_names')
    db.create_function('normalize_name', 1, normalize)
    db.execute(f'''
        INSERT INTO {schema}.package_names (normalized_name, original_name)
        SELECT normalize_name(name), name
        FROM (SELECT DISTINCT name FROM packages WHERE name IS NOT NULL AND name != '')
    ''')
