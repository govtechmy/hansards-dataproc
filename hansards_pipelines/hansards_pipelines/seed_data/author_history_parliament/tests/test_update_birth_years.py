import sys
from pathlib import Path
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from update_birth_years import plan_corrections

class BirthYearTests(unittest.TestCase):
    def data(self,marker=None,birth='1970-01-01',old=1971):
        raw={'YbName':'Ahmad Ali','TahunKehaliran':birth,'Kawasan':'Test','Pru':'14','jawatan':'AHLI DEWAN'}
        db={'authors':[{'new_author_id':1,'name':'AHMAD ALI','birth_year':old}],
            'histories':[{'record_id':10,'author_id':1,'area_id':20,'start_date':'2018-05-09','end_date':'2022-10-10','exec_posts':marker}],
            'areas':[{'id':20,'name':'Test','type':'parlimen'}],
            'cycles':[{'house':0,'term':14,'start_date':'2018-07-16','end_date':'2022-10-07'}],
            'official':[{'id':30,'author_id':1,'name':'Ahmad Ali','birth_date':None,'term':14,'area_id':20,
                         'constituency_name':'Test','role':'AHLI DEWAN','source_row':raw,'source_occurrence':1}]}
        return [(2,raw)],db
    def test_official_value_wins_after_independent_match(self):
        rows,db=self.data();plans,_,_=plan_corrections(rows,db)
        self.assertEqual(len(plans),1);self.assertEqual(plans[0]['old_value'],1971)
        self.assertEqual(plans[0]['new_value'],1970);self.assertEqual(plans[0]['applied'],'No')
    def test_missing_birth_can_be_filled(self):
        rows,db=self.data(old=None);self.assertEqual(len(plan_corrections(rows,db)[0]),1)
    def test_derived_only_identity_cannot_correct_profile(self):
        rows,db=self.data(marker='derived_years_mentioned');plans,issues,_=plan_corrections(rows,db)
        self.assertEqual(plans,[]);self.assertTrue(any('non_derived' in r.get('issue','') for r in issues))
    def test_contradicting_source_dates_are_held(self):
        rows,db=self.data();other=dict(rows[0][1],TahunKehaliran='1972-01-01')
        rows.append((3,other));db['official'].append(dict(db['official'][0],id=31,source_row=other))
        self.assertEqual(plan_corrections(rows,db)[0],[])
    def test_invalid_date_is_held(self):
        rows,db=self.data(birth='2021-08-18');self.assertEqual(plan_corrections(rows,db)[0],[])
    def test_duplicate_canonical_ids_are_held(self):
        rows,db=self.data();db['authors'].append({'new_author_id':2,'name':'AHMAD ALI','birth_year':1971})
        self.assertEqual(plan_corrections(rows,db)[0],[])
    def test_stored_id_must_agree_with_independent_match(self):
        rows,db=self.data();db['official'][0]['author_id']=None
        self.assertEqual(plan_corrections(rows,db)[0],[])
    def test_already_correct_no_change(self):
        rows,db=self.data(old=1970);self.assertEqual(plan_corrections(rows,db)[0],[])

class BirthYearCommandTests(unittest.TestCase):
    def test_apply_uses_canonical_sync_and_keeps_identity_read_only(self):
        import csv
        import hashlib
        import json
        import tempfile
        from contextlib import ExitStack
        from unittest.mock import MagicMock, patch
        import update_birth_years as command

        raw = b'official source'
        source = {'key': 'source/run/official.csv', 'sha256': hashlib.sha256(raw).hexdigest()}
        correction = {'table': 'api_author', 'record_id': 1, 'name': 'AHMAD ALI',
                      'field': 'birth_year', 'old_value': 1971, 'new_value': 1970,
                      'applied': 'No', 'evidence': [{'term': 14}]}
        conn = MagicMock()
        conn.__enter__.return_value = conn
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            replacements = {
                'HERE': Path(tmp),
                'dotenv_values': lambda _: {'S3_DATAPROC_BUCKET': command.DEV_BUCKET, 'HANSARD_DB_URL': 'unused'},
                'read_official_csv': lambda *a: (raw, source),
                'read_members': lambda _: ([], []),
                'read_db': lambda _: {},
                'plan_corrections': lambda *a: ([correction], [{'issue': 'held'}], {}),
            }
            for name, value in replacements.items():
                stack.enter_context(patch.object(command, name, value))
            stack.enter_context(patch('boto3.client'))
            stack.enter_context(patch.object(command.psycopg2, 'connect', return_value=conn))
            verify = stack.enter_context(patch.object(command, 'verify_official_source'))
            sync = stack.enter_context(patch('sync_authors.main', return_value={'mode': 'applied'}))
            command.main(['--source-key', source['key'], '--apply'])
            args = sync.call_args.args[0]
            changes = Path(args[args.index('--changes') + 1])
            self.assertEqual(Path(args[args.index('--output') + 1]), changes.parent)
            self.assertEqual(args[args.index('--source-key') + 1], source['key'])
            self.assertIn('--apply', args)
            with changes.open() as handle:
                self.assertEqual(list(csv.DictReader(handle))[0]['applied'], 'No')
            self.assertEqual(json.loads(changes.with_name('summary.json').read_text())['input_sha256'], source['sha256'])
            self.assertIn('held', changes.with_name('exceptions.csv').read_text())
            self.assertEqual({p.name for p in changes.parent.iterdir()},
                             {'summary.json', 'changes.csv', 'exceptions.csv'})
            self.assertEqual(json.loads(changes.with_name('summary.json').read_text())['evidence']['corrections'][0]['new_value'], 1970)
            verify.assert_called_once()
        conn.set_session.assert_called_once_with(readonly=True, isolation_level='REPEATABLE READ')
