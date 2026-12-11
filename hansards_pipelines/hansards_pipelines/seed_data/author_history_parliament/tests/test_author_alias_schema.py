"""Opt-in migration probe: temporary tables only, always rolled back."""
import os
from pathlib import Path
import unittest


@unittest.skipUnless(os.environ.get('PARLIAMENT_TEST_ENV_FILE'), 'Set PARLIAMENT_TEST_ENV_FILE for temporary-table migration tests')
class AliasSchemaTests(unittest.TestCase):
    def test_migration_rerun_constraints_and_timestamp_trigger(self):
        import psycopg2
        from dotenv import dotenv_values
        env_file = Path(os.environ['PARLIAMENT_TEST_ENV_FILE'])
        env = dotenv_values(env_file)
        self.assertEqual(env_file.name, '.env')
        self.assertEqual(env['S3_DATAPROC_BUCKET'], 'my.gov.parlimen.hsd-dataproc-bucket-dev')
        root = Path(__file__).resolve().parents[5]
        migration = (root/'migrations/20261211_01_create_author_alias.sql').read_text()
        migration = '\n'.join(line for line in migration.splitlines() if line.strip() not in {'BEGIN;', 'COMMIT;'})
        migration = migration.replace('CREATE TABLE IF NOT EXISTS public.api_author_alias',
                                      'CREATE TEMP TABLE IF NOT EXISTS alias_probe')
        migration = migration.replace('public.api_author_alias', 'pg_temp.alias_probe')
        migration = migration.replace('REFERENCES public.api_author(new_author_id)',
                                      'REFERENCES pg_temp.alias_author_probe(new_author_id)')
        conn = psycopg2.connect(env['HANSARD_DB_URL'], connect_timeout=10)
        try:
            with conn.cursor() as cursor:
                cursor.execute('CREATE TEMP TABLE alias_author_probe (new_author_id INTEGER PRIMARY KEY)')
                cursor.execute('INSERT INTO alias_author_probe VALUES (1),(2)')
                cursor.execute(migration)
                cursor.execute("INSERT INTO alias_probe(author_id,name,source,updated_at) VALUES (1,'Radzi Jidin','previous_author_name',NULL) RETURNING updated_at")
                initial = cursor.fetchone()[0]
                self.assertIsNotNone(initial)
                cursor.execute(migration)
                cursor.execute("UPDATE alias_probe SET name=name,updated_at=NULL RETURNING updated_at")
                self.assertEqual(cursor.fetchone()[0], initial)
                cursor.execute("UPDATE alias_probe SET source='parlimen' RETURNING updated_at")
                changed = cursor.fetchone()[0]
                self.assertGreaterEqual(changed, initial)
                cursor.execute("INSERT INTO alias_probe(author_id,name,source) VALUES (2,'Radzi Jidin','parlimen')")
                for params in [(1, ' RADZI JIDIN ', 'parlimen'), (9999, 'Other name', 'parlimen'),
                               (1, '', 'parlimen'), (1, 'Other name', '')]:
                    cursor.execute('SAVEPOINT invalid_alias')
                    with self.assertRaises(psycopg2.IntegrityError):
                        cursor.execute('INSERT INTO alias_probe(author_id,name,source) VALUES (%s,%s,%s)', params)
                    cursor.execute('ROLLBACK TO SAVEPOINT invalid_alias')
                cursor.execute('SELECT count(*) FROM alias_probe')
                self.assertEqual(cursor.fetchone()[0], 2)
        finally:
            conn.rollback()
            conn.close()
