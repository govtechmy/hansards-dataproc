"""Opt-in database tests, isolated to a temporary clone and rolled back."""
import os
from pathlib import Path
import sys
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from load_history import prepare_history,apply_history

@unittest.skipUnless(os.environ.get('PARLIAMENT_TEST_ENV_FILE'),'Set PARLIAMENT_TEST_ENV_FILE for isolated DB integration tests')
class ApplyTests(unittest.TestCase):
    def setUp(self):
        import psycopg2
        from dotenv import dotenv_values
        self.conn=psycopg2.connect(dotenv_values(os.environ['PARLIAMENT_TEST_ENV_FILE'])['HANSARD_DB_URL'],connect_timeout=10)
        with self.conn.cursor() as q:
            q.execute('CREATE TEMP TABLE parliament_apply_probe (LIKE public.api_author_history_parliament INCLUDING ALL) ON COMMIT DROP')
            q.execute('CREATE TRIGGER probe_timestamp BEFORE INSERT OR UPDATE ON parliament_apply_probe FOR EACH ROW EXECUTE FUNCTION public.set_author_data_updated_at()')
        r=dict(author_id=None,name='Probe',birth_date=None,term=14,area_id=None,constituency_name='Test',role=None,
               source_row={'YbName':'Probe','Pru':'14','Kawasan':'Test','jawatan':'\\N','TahunKehaliran':'\\N'},source_rows=[2])
        self.rows=prepare_history([r,dict(r,source_rows=[3])],[])[0]
    def tearDown(self):
        self.conn.rollback();self.conn.close()
    def fetch(self):
        from psycopg2.extras import RealDictCursor
        with self.conn.cursor(cursor_factory=RealDictCursor) as q:
            q.execute('SELECT * FROM parliament_apply_probe ORDER BY id');return [dict(r) for r in q.fetchall()]
    def apply(self,rows,expected):
        return apply_history(self.conn,rows,expected,schema='pg_temp',table='parliament_apply_probe')
    def test_insert_duplicate_occurrences_rerun_and_later_resolution(self):
        first=self.apply(self.rows,[])
        self.assertEqual(first['actions'],{'insert':2});self.assertEqual(first['unresolved_rows'],2)
        before=self.fetch();second=self.apply(self.rows,before)
        self.assertEqual(second['actions'],{'unchanged':2});self.assertEqual(before,self.fetch())
        changed=[dict(r,author_id=1) for r in self.rows]
        third=self.apply(changed,before)
        self.assertEqual(third['actions'],{'update':2});self.assertEqual(third['resolved_rows'],2)
        self.assertEqual([r['id'] for r in before],[r['id'] for r in self.fetch()])
    def test_stale_snapshot_aborts_before_writing(self):
        self.apply(self.rows,[])
        before=self.fetch()
        with self.assertRaisesRegex(ValueError,'changed since preview'):self.apply(self.rows,[])
        self.assertEqual(self.fetch(),before)
