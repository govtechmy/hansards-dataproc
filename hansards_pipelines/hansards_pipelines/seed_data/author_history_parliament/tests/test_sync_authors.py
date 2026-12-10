import sys
from pathlib import Path
import unittest
import pandas as pd
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from sync_authors import corrected_files

class SyncTests(unittest.TestCase):
    def frames(self):
        f=pd.DataFrame([{'new_author_id':1,'name':'AHMAD ALI','birth_year':1971,'ethnicity':'unknown','sex':'u'},
                        {'new_author_id':2,'name':'OTHER PERSON','birth_year':1960,'ethnicity':'unknown','sex':'u'}])
        return f,f.copy()
    def changes(self):return [{'table':'api_author','field':'birth_year','record_id':'1','name':'AHMAD ALI','old_value':'1971','new_value':'1970'}]
    def test_only_accepted_field_changes(self):
        m,s=self.frames();master,seed,accepted=corrected_files(m,s,self.changes())
        self.assertEqual(master.loc[0,'birth_year'],1970);self.assertEqual(seed.loc[0,'birth_year'],1970)
        self.assertEqual(master.loc[1].to_dict(),m.loc[1].to_dict());self.assertEqual(m.loc[0,'birth_year'],1971)
    def test_unexpected_master_value_blocks_sync(self):
        m,s=self.frames();m.loc[0,'birth_year']=1980
        with self.assertRaises(ValueError):corrected_files(m,s,self.changes())
    def test_identity_mismatch_blocks_sync(self):
        m,s=self.frames();m.loc[0,'name']='DIFFERENT PERSON'
        with self.assertRaises(ValueError):corrected_files(m,s,self.changes())
    def test_unrelated_seed_changes_block_sync(self):
        m,s=self.frames();s.loc[1,'name']='DIFFERENT PERSON'
        with self.assertRaises(ValueError):corrected_files(m,s,self.changes())
    def test_already_correct_master_is_rerunnable(self):
        m,s=self.frames();m.loc[0,'birth_year']=1970;s.loc[0,'birth_year']=1970
        master,seed,_=corrected_files(m,s,self.changes())
        self.assertTrue(master.equals(m));self.assertTrue(seed.equals(s))

class ScopedLoaderTests(unittest.TestCase):
    def test_only_selected_authors_are_loaded_from_seed(self):
        from unittest.mock import MagicMock,patch
        import io
        from hansards_pipelines.seed_data.author.load_author_csv_to_db import load_author_csv_to_db
        content=b'new_author_id,name,birth_year,ethnicity,sex\n1,AHMAD ALI,1970,unknown,u\n2,OTHER PERSON,1960,unknown,u\n'
        client=MagicMock();client.get_object.return_value={'Body':io.BytesIO(content)}
        conn=MagicMock();conn.__enter__.return_value=conn
        cur=conn.cursor.return_value.__enter__.return_value
        cur.fetchall.return_value=[(1,'AHMAD ALI',1971,'unknown','u')]
        with patch('hansards_pipelines.seed_data.author.load_author_csv_to_db.boto3.client',return_value=client),patch('hansards_pipelines.seed_data.author.load_author_csv_to_db.psycopg.connect',return_value=conn):
            load_author_csv_to_db('dev','seed','unused',MagicMock(),author_ids=[1],expected_authors={1:(1,'AHMAD ALI',1971,'unknown','u')})
        self.assertEqual(cur.executemany.call_args.args[1],[(1,'AHMAD ALI',1970,'unknown','u')])
        self.assertIn('FOR UPDATE',cur.execute.call_args.args[0])
    def test_stale_database_blocks_seed_load(self):
        from unittest.mock import MagicMock,patch
        import io
        from hansards_pipelines.seed_data.author.load_author_csv_to_db import load_author_csv_to_db
        client=MagicMock();client.get_object.return_value={'Body':io.BytesIO(b'new_author_id,name,birth_year,ethnicity,sex\n1,AHMAD ALI,1970,unknown,u\n')}
        conn=MagicMock();conn.__enter__.return_value=conn
        cur=conn.cursor.return_value.__enter__.return_value;cur.fetchall.return_value=[(1,'AHMAD ALI',1980,'unknown','u')]
        with patch('hansards_pipelines.seed_data.author.load_author_csv_to_db.boto3.client',return_value=client),patch('hansards_pipelines.seed_data.author.load_author_csv_to_db.psycopg.connect',return_value=conn):
            with self.assertRaises(ValueError):load_author_csv_to_db('dev','seed','unused',MagicMock(),author_ids=[1],expected_authors={1:(1,'AHMAD ALI',1971,'unknown','u')})
        cur.executemany.assert_not_called()

class ArchiveTests(unittest.TestCase):
    def test_archive_preserves_filename_and_uses_existing_folder(self):
        import io
        from unittest.mock import patch
        from sync_authors import archive_author_csv,DEV_BUCKET,MASTER
        client=type('Client',(),{'get_object':lambda self,**kw:{'Body':io.BytesIO(b'original')}})()
        with patch('sync_authors.put_new_object') as put:
            uri=archive_author_csv(client,MASTER,b'original','20261210T104005Z')
        self.assertEqual(put.call_args.kwargs['Key'],'canonical/master/archived/20261210T104005Z/author.csv')
        self.assertTrue(uri.endswith('/archived/20261210T104005Z/author.csv'))
    def test_archive_mismatch_aborts(self):
        import io
        from unittest.mock import patch
        from sync_authors import archive_author_csv,SEED
        client=type('Client',(),{'get_object':lambda self,**kw:{'Body':io.BytesIO(b'wrong')}})()
        with patch('sync_authors.put_new_object'):
            with self.assertRaises(ValueError):archive_author_csv(client,SEED,b'original','20261210T104005Z')

class SyncCommandTests(unittest.TestCase):
    frames = SyncTests.frames
    changes = SyncTests.changes
    def test_apply_archives_before_writes_and_reuses_one_report(self):
        import csv
        import hashlib
        import io
        import json
        import tempfile
        from contextlib import ExitStack
        from unittest.mock import MagicMock, patch
        import sync_authors as command

        raw = b'official source'
        source = {'key': 'source/run/official.csv', 'sha256': hashlib.sha256(raw).hexdigest()}
        master, seed = self.frames()
        objects = {command.MASTER: master.to_csv(index=False).encode(),
                   command.SEED: seed.to_csv(index=False).encode()}
        client = MagicMock()
        client.get_object.side_effect = lambda **kw: {'Body': io.BytesIO(objects[kw['Key']]), 'ETag': 'original'}
        conn = MagicMock()
        conn.__enter__.return_value = conn
        cursor = conn.cursor.return_value.__enter__.return_value
        before = [(1, 'AHMAD ALI', 1971, 'unknown', 'u'), (2, 'OTHER PERSON', 1960, 'unknown', 'u')]
        after = [(1, 'AHMAD ALI', 1970, 'unknown', 'u'), before[1]]
        cursor.fetchall.side_effect = [before, after]
        events = []
        def archive(client, key, body, timestamp):
            events.append(('archive', key))
            self.assertEqual(body, objects[key])
            return 's3://archive/' + key
        def put(client, bucket, key, body, etag):
            events.append(('write', key))
            objects[key] = body
        def load(*args, **kwargs):
            events.append(('load', None))
            self.assertEqual(kwargs['author_ids'], [1])
            self.assertEqual(kwargs['expected_authors'], {1: before[0]})
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            out = Path(tmp)
            changes = out/'changes.csv'
            command.write_csv(changes, self.changes())
            (out/'summary.json').write_text(json.dumps({'run_id': '20261210T104005Z-test',
                'input_sha256': source['sha256'], 'blocked_cases': 1}))
            exceptions = b'record_id,issue\n3,held\n'
            (out/'exceptions.csv').write_bytes(exceptions)
            for name, value in {
                'dotenv_values': lambda _: {'S3_DATAPROC_BUCKET': command.DEV_BUCKET, 'HANSARD_DB_URL': 'unused'},
                'read_official_csv': lambda *a: (raw, source),
                'archive_author_csv': archive, 'put_version': put,
                'load_author_csv_to_db': load,
                'upload_reports': lambda client, bucket, run, raw, summary, changes, issues: summary,
            }.items():
                stack.enter_context(patch.object(command, name, value))
            stack.enter_context(patch.object(command.boto3, 'client', return_value=client))
            stack.enter_context(patch.object(command.psycopg2, 'connect', return_value=conn))
            stack.enter_context(patch.object(command, 'verify_official_source'))
            stack.enter_context(patch('builtins.print'))
            summary = command.main(['--changes', str(changes), '--output', str(out),
                                    '--source-key', source['key'], '--apply'])
            self.assertEqual(events, [('archive', command.MASTER), ('archive', command.SEED),
                                     ('write', command.MASTER), ('write', command.SEED), ('load', None)])
            self.assertEqual(summary['mode'], 'applied')
            self.assertEqual(summary['run_id'], '20261210T104005Z-test')
            self.assertEqual(summary['blocked_cases'], 1)
            self.assertEqual(summary['accepted_corrections'], self.changes())
            self.assertEqual((out/'exceptions.csv').read_bytes(), exceptions)
            with changes.open() as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 3)
            self.assertTrue(all(row['applied'] == 'Yes' for row in rows))
            # The same report remains usable after changes.csv contains S3 rows.
            cursor.fetchall.side_effect = [after, after]
            def load_again(*args, **kwargs):
                self.assertEqual(kwargs['author_ids'], [1])
                self.assertEqual(kwargs['expected_authors'], {1: after[0]})
            stack.enter_context(patch.object(command, 'load_author_csv_to_db', load_again))
            rerun = command.main(['--changes', str(changes), '--output', str(out),
                                  '--source-key', source['key'], '--apply'])
            self.assertEqual(rerun['accepted_authors'], 1)

class NoCorrectionTests(unittest.TestCase):
    def test_no_corrections_skip_archives_s3_writes_and_db_loader(self):
        from unittest.mock import MagicMock, patch
        import sync_authors as command
        client = MagicMock()
        plan = dict(master=None, seed=None, objects={}, accepted={}, before=[], expected={})
        with patch.object(command, 'load_author_csv_to_db') as loader, patch.object(command, 'archive_author_csv') as archive:
            result = command.apply_author_sync(client, {}, plan, '20261210T104005Z-test')
        client.put_object.assert_not_called()
        archive.assert_not_called()
        loader.assert_not_called()
        self.assertEqual(result['archives'], {})
