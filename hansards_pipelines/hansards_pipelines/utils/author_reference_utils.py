"""Load sitting matcher reference data directly from the database."""
import pandas as pd
import psycopg

from .author_alias_utils import load_author_aliases


def _read_frame(conn, query):
    with conn.cursor() as cursor:
        cursor.execute(query)
        return pd.DataFrame(cursor.fetchall(), columns=[column.name for column in cursor.description])


def read_author_references(db_url):
    """Return authors, dated history and aliases from one read-only snapshot.

    Parliament term history will be integrated into matching separately.
    """
    if not db_url:
        raise ValueError('HANSARD_DB_URL is required to load author references')
    with psycopg.connect(db_url, connect_timeout=10) as conn:
        conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        conn.execute("SET LOCAL statement_timeout='30s'")
        authors = _read_frame(conn, """
            SELECT new_author_id, name, birth_year FROM public.api_author
            ORDER BY new_author_id
        """)
        history = _read_frame(conn, """
            SELECT h.record_id, h.author_id AS new_author_id,
                   h.start_date, h.end_date, h.exec_posts, h.service_posts,
                   a.name AS area_name
            FROM public.api_author_history h
            LEFT JOIN public.api_area a ON a.id = h.area_id
            ORDER BY h.record_id
        """)
        # Preserve the constituency formatting used by the existing API callers.
        history['area'] = history['area_name'].astype(object).str[5:]
        aliases = load_author_aliases(conn)
    return authors, history, aliases
