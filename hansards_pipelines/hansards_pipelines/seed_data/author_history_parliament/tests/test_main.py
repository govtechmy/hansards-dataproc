"""Offline orchestration tests: no AWS credentials or database required."""
import csv
from copy import deepcopy
from contextlib import ExitStack
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location('parliament_flow', HERE/'main.py')
flow = importlib.util.module_from_spec(spec)
spec.loader.exec_module(flow)


class FlowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.out = Path(self.temp.name)/'report'
        raw = {'YbName': 'Ahmad Ali', 'TahunKehaliran': '1970-01-01',
               'Kawasan': 'Test', 'Pru': '14', 'jawatan': 'AHLI DEWAN'}
        self.indexed = [(2, raw)]
        self.db = {'authors': [{'new_author_id': 1, 'name': 'AHMAD ALI', 'birth_year': 1971}],
                   'histories': [{'record_id': 10, 'author_id': 1, 'area_id': 20,
                                  'start_date': '2018-05-09', 'end_date': '2022-10-10', 'exec_posts': None}],
                   'areas': [{'id': 20, 'name': 'Test', 'type': 'parlimen'}],
                   'cycles': [{'house': 0, 'term': 14, 'start_date': '2018-07-16', 'end_date': '2022-10-07'}],
                   'official': []}
        self.source = {'key': 'source/test/official.csv', 'sha256': 'test-hash'}
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        def mock(name, **kwargs):
            return self.stack.enter_context(patch.object(flow, name, **kwargs))
        mock('dotenv_values', return_value={'S3_DATAPROC_BUCKET': flow.DEV_BUCKET, 'HANSARD_DB_URL': 'unused'})
        self.stack.enter_context(patch.object(flow.boto3, 'client'))
        self.reader = mock('read_official_csv', return_value=(b'official', self.source))
        mock('read_members', return_value=(self.indexed, []))
        self.read_db = mock('read_db', side_effect=lambda _: deepcopy(self.db))
        conn = MagicMock()
        conn.__enter__.return_value = conn
        self.conn = conn
        self.stack.enter_context(patch.object(flow.psycopg2, 'connect', return_value=conn))
        self.plan = mock('plan_author_sync', side_effect=self.author_plan)
        self.apply_authors = mock('apply_author_sync', return_value={'db_verified': True, 'archives': {}})
        self.apply_history = mock('apply_history', return_value={'stored_input_rows': 1})
        self.verify = mock('verify_official_source')
        self.upload = mock('upload_reports', side_effect=lambda client, bucket, run, raw, summary, changes, issues: summary)
        self.stack.enter_context(patch('builtins.print'))

    def author_plan(self, client, env, corrections):
        self.assertEqual(len(corrections), 1)
        self.assertEqual(corrections[0]['new_value'], 1970)
        return {'reports': [dict(table=table, record_id=1, field='birth_year',
                                 old_value=1971, new_value=1970, applied='No')
                            for table in ['canonical/master/author.csv', 'canonical/seed/author.csv', 'api_author']]}

    def run_flow(self, *args):
        return flow.main(['--source-key', self.source['key'], '--output', str(self.out), *args])

    def changes(self):
        with (self.out/'changes.csv').open() as handle:
            return list(csv.DictReader(handle))

    def test_preview_plans_both_tables_before_first_ingestion_without_writes(self):
        result = self.run_flow()
        self.assertEqual(result['mode'], 'preview_only')
        self.assertEqual(result['proposed_authors'], 1)
        self.assertEqual({p.name for p in self.out.iterdir()},
                         {'summary.json', 'changes.csv', 'exceptions.csv'})
        saved = json.loads((self.out/'summary.json').read_text())
        self.assertEqual(saved['evidence']['corrections'][0]['new_value'], 1970)
        self.assertTrue(saved['evidence']['identities'])
        self.assertEqual(len(self.changes()), 4)
        self.assertTrue(all(row['applied'] == 'No' for row in self.changes()))
        self.assertEqual(self.db['official'], [])
        self.reader.assert_called_once()
        self.apply_history.assert_not_called()
        self.apply_authors.assert_not_called()
        self.upload.assert_not_called()
        self.conn.set_session.assert_called_once_with(readonly=True, isolation_level='REPEATABLE READ')

    def test_apply_commits_official_then_syncs_authors_and_uploads_one_combined_report(self):
        events = []
        self.apply_history.side_effect = lambda *a: events.append('official') or {}
        def apply_authors(*args):
            events.append('authors')
            rows = self.changes()
            self.assertEqual(rows[0]['applied'], 'Yes')
            self.assertTrue(all(r['applied'] == 'No' for r in rows[1:]))
            return {'db_verified': True}
        self.apply_authors.side_effect = apply_authors
        self.upload.side_effect = lambda client, bucket, run, raw, summary, changes, issues: events.append('report') or summary
        result = self.run_flow('--apply')
        self.assertEqual(events, ['official', 'authors', 'report'])
        self.assertEqual(result['mode'], 'applied')
        self.assertTrue(all(row['applied'] == 'Yes' for row in self.changes()))
        self.assertEqual(result['no_writes'], ['api_author_history'])
        self.reader.assert_called_once()
        self.upload.assert_called_once()
        self.assertEqual(self.upload.call_args.args[4]['stage'], 'complete')
        self.assertEqual(self.upload.call_args.args[4]['evidence'], result['evidence'])

    def test_failed_author_sync_keeps_committed_official_rows_visible(self):
        self.apply_authors.side_effect = ValueError('simulated failure')
        with self.assertRaisesRegex(ValueError, 'simulated failure'):
            self.run_flow('--apply')
        summary = json.loads((self.out/'summary.json').read_text())
        self.assertEqual(summary['mode'], 'incomplete')
        self.assertEqual(summary['failed_stage'], 'syncing_authors')
        self.assertEqual(self.changes()[0]['applied'], 'Yes')
        self.assertTrue(all(row['applied'] == 'No' for row in self.changes()[1:]))
        self.upload.assert_not_called()

    def test_changed_identity_snapshot_blocks_both_loads(self):
        changed = deepcopy(self.db)
        changed['authors'][0]['birth_year'] = 1980
        self.read_db.side_effect = [deepcopy(self.db), changed]
        with self.assertRaisesRegex(ValueError, 'Identity data changed'):
            self.run_flow('--apply')
        self.apply_history.assert_not_called()
        self.apply_authors.assert_not_called()

    def test_preview_uploads_only_with_explicit_flag(self):
        result = self.run_flow('--upload-reports')
        self.assertEqual(result['mode'], 'preview_only')
        self.upload.assert_called_once()
        self.apply_history.assert_not_called()
        self.apply_authors.assert_not_called()

    def test_production_configuration_is_rejected_before_reading_source(self):
        with self.assertRaises(SystemExit):
            flow.main(['--env-file', '.env.prod'])
        self.reader.assert_not_called()

    def test_changed_official_source_blocks_writes(self):
        self.verify.side_effect = ValueError('source changed')
        with self.assertRaisesRegex(ValueError, 'source changed'):
            self.run_flow('--apply')
        self.apply_history.assert_not_called()
        self.apply_authors.assert_not_called()

    def test_focused_importer_also_produces_only_three_reports(self):
        import import_members as importer
        cursor = self.conn.cursor.return_value.__enter__.return_value
        cursor.fetchall.side_effect = [deepcopy(self.db[key]) for key in
                                      ['authors', 'histories', 'areas', 'cycles', 'official']]
        with ExitStack() as stack:
            stack.enter_context(patch.object(importer, 'dotenv_values', return_value={
                'S3_DATAPROC_BUCKET': flow.DEV_BUCKET, 'HANSARD_DB_URL': 'unused'}))
            stack.enter_context(patch.object(importer, 'read_official_csv', return_value=(b'official', self.source)))
            stack.enter_context(patch.object(importer, 'read_members', return_value=(self.indexed, [])))
            stack.enter_context(patch.object(sys, 'argv', ['import_members.py', '--env-file', '.env',
                '--source-key', self.source['key'], '--output', str(self.out)]))
            self.assertEqual(importer.main(), 0)
        self.assertEqual({p.name for p in self.out.iterdir()},
                         {'summary.json', 'changes.csv', 'exceptions.csv'})
        saved = json.loads((self.out/'summary.json').read_text())
        self.assertEqual(len(saved['evidence']['rows']), 1)
        self.assertTrue(saved['evidence']['identities'])


def test_preview_combines_name_birth_and_alias_plans_without_ingestion():
    case=FlowTests();case.setUp()
    try:
        case.indexed[0][1]['YbName']='YB Dr. Ahmad bin Ali'
        def author_plan(client,env,corrections):
            assert {r['field'] for r in corrections}=={'name','birth_year'}
            return dict(aliases=[(1,'AHMAD ALI','previous_author_name')],reports=[
                dict(table='api_author',record_id=1,field='name',old_value='AHMAD ALI',new_value='AHMAD BIN ALI',applied='No'),
                dict(table='api_author_alias',record_id=1,field='name',old_value=None,new_value='AHMAD ALI',applied='No')])
        case.plan.side_effect=author_plan
        summary=case.run_flow()
        assert summary['proposed_authors']==1
        assert summary['proposed_name_changes']==summary['proposed_aliases']==summary['proposed_birth_year_changes']==1
        assert all(r['applied']=='No' for r in case.changes())
        case.apply_authors.assert_not_called();case.apply_history.assert_not_called();case.upload.assert_not_called()
    finally:
        case.doCleanups()
