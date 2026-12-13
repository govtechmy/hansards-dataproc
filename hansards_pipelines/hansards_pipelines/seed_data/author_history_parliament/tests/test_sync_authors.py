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


# Official-name policy and name/alias synchronization.
from copy import deepcopy
import io
from pathlib import Path
import sys
from unittest.mock import MagicMock,patch

import pandas as pd
import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from update_names import official_name,plan_names
from sync_authors import corrected_files,load_names_from_seed,plan_author_sync,apply_author_sync,MASTER,SEED,HISTORY_MASTER,HISTORY_SEED


def fixture():
    source=[(2,dict(YbName='YB Datuk Ahmad Ali',Pru='14',Kawasan='Test',TahunKehaliran='1970-01-01',jawatan='AHLI DEWAN')),
            (3,dict(YbName='YB Dr. Ahmad bin Ali',Pru='15',Kawasan='Test',TahunKehaliran='1970-01-01',jawatan='AHLI DEWAN'))]
    db=dict(authors=[dict(new_author_id=1,name='AHMAD ALI',birth_year=1970),dict(new_author_id=2,name='OTHER PERSON',birth_year=1960)],
            histories=[dict(record_id=10,author_id=1,area_id=20,start_date='2010-01-01',end_date='2030-01-01',exec_posts=None)],
            areas=[dict(id=20,name='Test',type='parlimen')],
            cycles=[dict(house=0,term=14,start_date='2018-05-09',end_date='2022-10-10'),dict(house=0,term=15,start_date='2022-11-19',end_date='2027-01-01')],aliases=[])
    db['official']=[dict(id=i,author_id=1,term=int(r['Pru']),area_id=20,constituency_name='Test',source_row=r,source_occurrence=1,birth_date=r['TahunKehaliran'],name=r['YbName'],role=r['jawatan']) for i,r in source]
    return source,db


@pytest.mark.parametrize(('raw','expected'),[
    ('YB Datuk Haji Wahab Bin Haji Dollah','WAHAB BIN HAJI DOLLAH'),
    ("YB Dato’ Seri Ahmad bin Ali",'AHMAD BIN ALI'),
    ('YB Senator Datuk Dr. Mohd Radzi bin Md. Jidin','MOHD RADZI BIN MD JIDIN'),
    ('YB Datuk Ts. Mustapha@Mohd Yunus bin Sakmud','MUSTAPHA @ MOHD YUNUS BIN SAKMUD'),
    ('YB Dr. Mordi Anak Bimol','MORDI ANAK BIMOL'),
    ("YB Dr. Ahmad O'Connor", "AHMAD O'CONNOR"),
])
def test_official_display_name_preserves_real_name_parts(raw,expected):
    assert official_name(raw)==expected


def test_latest_term_name_selected_and_authors_without_source_retained():
    source,db=fixture();plans,issues=plan_names(source,db)
    assert not issues and len(plans)==1
    assert plans[0]['old_value']=='AHMAD ALI' and plans[0]['new_value']=='AHMAD BIN ALI'
    assert plans[0]['evidence'][0]['term']==15
    assert db['authors'][1]['name']=='OTHER PERSON'
    db['authors'][0]['name']='AHMAD BIN ALI'
    assert plan_names(source,db)==([],[])


def test_conflicting_latest_names_are_not_guessed():
    source,db=fixture();source[0][1]['Pru']='15';db['official'][0]['term']=15
    source[0][1]['YbName']='YB Dr. Ahmad bin Ali'
    source[1][1]['YbName']='YB Dr. Ahmad binti Ali'
    plans,issues=plan_names(source,db)
    assert not plans and any('conflicting_latest_parliament_names' in r['issue'] for r in issues)


@pytest.mark.parametrize('problem',['derived_only','stored_mapping','alias_collision','cross_term_ids'])
def test_unverified_or_competing_identity_blocks_name_update(problem):
    source,db=fixture()
    if problem=='derived_only':db['histories'][0]['exec_posts']='derived_years_mentioned'
    elif problem=='stored_mapping':db['official'][1]['author_id']=2
    elif problem=='alias_collision':db['aliases']=[dict(author_id=2,name='AHMAD BIN ALI',source='previous_author_name')]
    else:
        db['authors'][1]['name']='AHMAD ALI'
        db['histories'].append(dict(record_id=11,author_id=2,area_id=20,start_date='2010-01-01',end_date='2030-01-01',exec_posts=None))
    plans,issues=plan_names(source,db)
    assert not plans and issues


def author_frames():
    frame=pd.DataFrame([dict(new_author_id=1,name='AHMAD ALI',birth_year=1971,ethnicity='unknown',sex='u'),
                        dict(new_author_id=2,name='OTHER PERSON',birth_year=1960,ethnicity='unknown',sex='u')])
    return frame,frame.copy()


def corrections():
    return [dict(table='api_author',record_id=1,name='AHMAD ALI',field='birth_year',old_value=1971,new_value=1970),
            dict(table='api_author',record_id=1,name='AHMAD ALI',field='name',old_value='AHMAD ALI',new_value='AHMAD BIN ALI')]


def test_combined_name_and_birth_corrections_preserve_every_other_field():
    master,seed=author_frames();m,s,accepted=corrected_files(master,seed,corrections())
    assert m.loc[0,'name']=='AHMAD BIN ALI' and m.loc[0,'birth_year']==1970
    pd.testing.assert_frame_equal(m,s)
    assert m.loc[1].to_dict()==master.loc[1].to_dict()
    assert accepted[1]==dict(name=('AHMAD ALI','AHMAD BIN ALI'),birth_year=(1971,1970))
    pd.testing.assert_frame_equal(corrected_files(m,s,corrections())[0],m)
    duplicate=corrections()+[corrections()[1]]
    with pytest.raises(ValueError):corrected_files(master,seed,duplicate)


def test_name_and_alias_commit_together_and_stale_aliases_block_writes():
    before=[(1,'AHMAD ALI',1971,'unknown','u'),(2,'OTHER PERSON',1960,'unknown','u')]
    after=[(1,'AHMAD BIN ALI',1970,'unknown','u'),before[1]]
    plan=dict(before=before,accepted={1:dict(name=('AHMAD ALI','AHMAD BIN ALI'),birth_year=(1971,1970))},
              aliases=[(1,'AHMAD ALI','previous_author_name')],alias_before=[])
    seed=pd.DataFrame(after,columns=['new_author_id','name','birth_year','ethnicity','sex'])
    conn=MagicMock();conn.__enter__.return_value=conn
    cur=conn.cursor.return_value.__enter__.return_value;cur.rowcount=1
    cur.fetchall.side_effect=[before,[],after,plan['aliases']]
    with patch('sync_authors.psycopg2.connect',return_value=conn):load_names_from_seed({'HANSARD_DB_URL':'unused'},plan,seed)
    statements=[call.args[0] for call in cur.execute.call_args_list]
    insert=next(i for i,s in enumerate(statements) if s.startswith('INSERT INTO'))
    update=next(i for i,s in enumerate(statements) if s.startswith('UPDATE'))
    assert insert<update
    cur.reset_mock();cur.fetchall.side_effect=[before,[(2,'UNEXPECTED','parlimen')]]
    with patch('sync_authors.psycopg2.connect',return_value=conn),pytest.raises(ValueError):
        load_names_from_seed({'HANSARD_DB_URL':'unused'},plan,seed)
    assert not any(call.args[0].startswith(('INSERT','UPDATE')) for call in cur.execute.call_args_list)


def test_s3_name_flow_archives_before_writing_and_leaves_history_seed_unchanged():
    master,seed=author_frames()
    history=pd.DataFrame([dict(record_id='10',author_id='1',author_name='AHMAD ALI',party='',area_id='20',exec_posts='',service_posts='',start_date='2010-01-01',end_date='2030-01-01')])
    from hansards_pipelines.seed_data.author_history.prepare_seed_author_history import prepare_seed_data
    objects={MASTER:master.to_csv(index=False).encode(),SEED:seed.to_csv(index=False).encode(),
             HISTORY_MASTER:history.to_csv(index=False).encode(),HISTORY_SEED:prepare_seed_data(history).to_csv(index=False).encode()}
    original=deepcopy(objects);client=MagicMock()
    client.get_object.side_effect=lambda **kw:dict(Body=io.BytesIO(objects[kw['Key']]),ETag='original')
    client.head_object.return_value={'ETag':'original'}
    before=[tuple(r) for r in master.itertuples(index=False,name=None)]
    after=[(1,'AHMAD BIN ALI',1970,'unknown','u'),before[1]]
    conn=MagicMock();conn.__enter__.return_value=conn
    cur=conn.cursor.return_value.__enter__.return_value;cur.fetchall.side_effect=[before,[],after]
    events=[]
    def archive(s,key,body,stamp):
        assert body==original[key];events.append(('archive',key));return 's3://archive/'+key
    def put(s,bucket,key,body,etag):events.append(('write',key));objects[key]=body
    with patch('sync_authors.psycopg2.connect',return_value=conn):
        plan=plan_author_sync(client,{'HANSARD_DB_URL':'unused'},corrections())
        assert plan['aliases']==[(1,'AHMAD ALI','previous_author_name')]
        assert plan['payloads'][HISTORY_SEED]==original[HISTORY_SEED]
        with patch('sync_authors.archive_author_csv',side_effect=archive),patch('sync_authors.put_version',side_effect=put),patch('sync_authors.load_names_from_seed') as loader:
            apply_author_sync(client,{'HANSARD_DB_URL':'unused'},plan,'20261213T100000Z-test')
    assert events==[('archive',key) for key in [MASTER,SEED,HISTORY_MASTER]]+[('write',key) for key in [MASTER,SEED,HISTORY_MASTER]]
    assert objects[HISTORY_SEED]==original[HISTORY_SEED]
    assert loader.call_args.args[2].loc[0,'name']=='AHMAD BIN ALI'


def test_existing_official_variant_is_retained_when_source_has_alternatives():
    source,db=fixture();source[0][1]['Pru']='15';db['official'][0]['term']=15
    assert plan_names(source,db)==([],[])
    db['authors'][0]['name']='AHMAD ALI SALLEH'
    db['aliases']=[dict(author_id=1,name='AHMAD BIN ALI',source='parlimen')]
    plans,issues=plan_names(source,db)
    assert not issues and plans[0]['new_value']=='AHMAD BIN ALI'


def test_previous_name_alias_keeps_old_source_identity_after_rename():
    source,db=fixture()
    db['authors'][0]['name']='COMPLETELY DIFFERENT NAME'
    db['aliases']=[dict(author_id=1,name='AHMAD ALI',source='previous_author_name')]
    plans,issues=plan_names(source,db)
    assert not issues and plans[0]['record_id']==1
    db['histories'][0]['start_date']='2030-01-01'
    assert not plan_names(source,db)[0]


def test_wan_azizah_explicit_dr_choice_preserves_other_official_version():
    from update_names import PREFERRED_NAMES
    source,db=fixture()
    db['authors'][0].update(new_author_id=4901,name='WAN AZIZAH BINTI DR. WAN ISMAIL',birth_year=1952)
    db['histories'][0]['author_id']=4901
    for (i,raw),saved in zip(source,db['official']):
        raw.update(YbName='YB Dr. Wan Azizah Dr. Wan Ismail' if i==2 else 'YB Dr. Wan Azizah Wan Ismail',Pru='15',TahunKehaliran='1952-12-03')
        saved.update(author_id=4901,term=15)
    plans,issues=plan_names(source,db)
    assert not issues and len(plans)==1
    assert plans[0]['new_value']==PREFERRED_NAMES[4901]=='WAN AZIZAH DR WAN ISMAIL'
    assert plans[0]['parliament_aliases']==['WAN AZIZAH WAN ISMAIL']
    assert plans[0]['old_value']=='WAN AZIZAH BINTI DR. WAN ISMAIL'
    db['authors'][0]['name']=PREFERRED_NAMES[4901]
    db['aliases']=[dict(author_id=4901,name='WAN AZIZAH WAN ISMAIL',source='parlimen'),
                   dict(author_id=4901,name='WAN AZIZAH BINTI DR. WAN ISMAIL',source='previous_author_name')]
    assert plan_names(source,db)==([],[])


def test_preferred_spelling_is_not_invented_when_absent_from_official_source():
    source,db=fixture()
    db['authors'][0]['new_author_id']=4901;db['histories'][0]['author_id']=4901
    for row in db['official']:row['author_id']=4901
    plans,issues=plan_names(source,db)
    assert not issues and plans[0]['new_value']=='AHMAD BIN ALI'


def test_suhaimi_choice_keeps_current_name_and_plans_alias_without_merging_ids():
    source,db=fixture()
    db['authors'][0].update(new_author_id=4420,name='MOHD SUHAIMI BIN HAJI ABDULLAH')
    db['authors'][1].update(new_author_id=10000004,name='MOHD SUHAIMI BIN ABDULLAH')
    db['histories'][0]['author_id']=4420
    for (_,raw),saved in zip(source,db['official']):
        raw['YbName']="YB Dato' Haji Mohd Suhaimi bin Abdullah"
        saved['author_id']=4420
    plans,issues=plan_names(source,db)
    assert not issues and len(plans)==1
    assert plans[0]['record_id']==4420
    assert plans[0]['new_value']==plans[0]['old_value']=='MOHD SUHAIMI BIN HAJI ABDULLAH'
    assert plans[0]['parliament_aliases']==['MOHD SUHAIMI BIN ABDULLAH']
    assert plans[0]['evidence']
    assert {a['new_author_id'] for a in db['authors']}=={4420,10000004}
    db['aliases']=[dict(author_id=4420,name='MOHD SUHAIMI BIN ABDULLAH',source='parlimen')]
    assert plan_names(source,db)==([],[])
