"""Read internal author aliases without changing the author API contract."""
from collections.abc import Mapping
import pandas as pd

COLUMNS = ['author_id', 'name', 'source', 'updated_at']


def load_author_aliases(conn):
    """Read aliases using the caller's connection; support schema-first rollout.

    A missing table means the migration has not been deployed yet. Other query
    errors propagate rather than silently disabling aliases.
    """
    with conn.cursor() as cursor:
        cursor.execute("SELECT to_regclass('public.api_author_alias') AS alias_table")
        row = cursor.fetchone()
        table = row['alias_table'] if isinstance(row, Mapping) else row[0]
        if table is None:
            return pd.DataFrame(columns=COLUMNS)
        cursor.execute('SELECT author_id,name,source,updated_at FROM public.api_author_alias ORDER BY id')
        return pd.DataFrame(cursor.fetchall(), columns=COLUMNS)


def read_author_aliases(db_url):
    """Read aliases in a separate read-only transaction for API-based pipelines."""
    import psycopg
    if not db_url:
        raise ValueError('HANSARD_DB_URL is required to load author aliases')
    with psycopg.connect(db_url, connect_timeout=10) as conn:
        conn.execute('SET TRANSACTION READ ONLY')
        conn.execute("SET LOCAL statement_timeout='30s'")
        return load_author_aliases(conn)
