"""Explicit-target consolidation: keep MORDI ANAK BIMOL (5153), retire 3940.

Preview by default. Archives canonical CSVs before conditional replacement,
then moves existing history ownership without changing speech/history IDs.
Rerunnable after partial S3/DB failure; production requires --production and .env.prod.

Run from the repository root using the AWS credential chain:
    python data_migrations/20261210_consolidate_mordi_bimol.py --env-file .env
    python data_migrations/20261210_consolidate_mordi_bimol.py --env-file .env --apply

Production requires explicit authorization and explicit targeting:
    python data_migrations/20261210_consolidate_mordi_bimol.py --env-file .env.prod --production --apply

The apply path archives all changed author/history master and seed CSVs under
canonical/{master,seed}/archived/<UTC timestamp>/ before replacing them. It also
saves a compressed pre-change DB snapshot and a changes.csv report locally and
under the selected environment's Parliament report prefix. S3/DB cannot share a transaction; inspect
those backups and rerun if a partial failure occurs. Dates, raw official source
fields, history record IDs and api_speech links are preserved. Only author-owner
references, embedded sitting author IDs, helper CSV names and the redundant
api_author row are changed.
"""
import argparse
from collections import Counter
from datetime import datetime, timezone
import gzip
import hashlib
import io
import json
from pathlib import Path
import re
import sys
import uuid

import boto3
import pandas as pd
import psycopg2
from psycopg2.extras import RealDictCursor
from dotenv import dotenv_values

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'hansards_pipelines'),str(ROOT/'hansards_pipelines/hansards_pipelines/seed_data/author_history_parliament')]
from hansards_pipelines.author_matching import normalize_malaysian_name,_anchored_name_key
from hansards_pipelines.seed_data.author.handle_duplicate_author import normalize_names,deduplicate,check_duplicate_ids
from sync_authors import put_version
from upload_reports import DEV_BUCKET,PREFIX,put_new_object
from import_members import write_csv

OLD=3940;KEEP=5153;NAME='MORDI ANAK BIMOL'
PROD_BUCKET='my.gov.parlimen.hsd-dataproc-bucket-prod'
KEYS=['canonical/master/author.csv','canonical/seed/author.csv',
      'canonical/master/author_history.csv','canonical/seed/author_history.csv']

def validate_author(row,old=False):
    if row is None:
        if old:return
        raise ValueError('Canonical Mordi author missing')
    name=row['name'];birth=row['birth_year']
    if name!=('MORDI BIMOL' if old else NAME) or int(float(birth))!=1985:
        raise ValueError('Unexpected Mordi identity; stop')

def patch_csv(frame,key):
    result=frame.copy()
    id_col='new_author_id' if key.endswith('/author.csv') else 'record_id'
    if result[id_col].duplicated().any():raise ValueError('Duplicate canonical primary keys')
    if key.endswith('/author.csv'):
        for aid,old in [(OLD,True),(KEEP,False)]:
            found=result[result.new_author_id.astype(int)==aid]
            validate_author(found.iloc[0].to_dict() if len(found) else None,old)
        result=result[result.new_author_id.astype(int)!=OLD].copy()
    else:
        selected=result.author_id.astype(int)==OLD
        if not set(result.loc[selected,'record_id'].astype(int)).issubset({1849,5476}):
            raise ValueError('Unexpected old-owner history records')
        result.loc[selected,'author_id']=str(KEEP)
        if 'author_name' in result:result.loc[selected,'author_name']=NAME
    return result

def patch_json(raw):
    value=json.loads(raw);double=isinstance(value,str)
    if double:value=json.loads(value)
    changes=0
    def walk(v):
        nonlocal changes
        if isinstance(v,dict):
            for key,x in list(v.items()):
                if key in {'author_id','speaker','new_author_id'} and str(x)==str(OLD):
                    label=str(v.get('author',''))
                    if not re.search(r'\bMORDI\b.*\bBIMOL\b',label.upper()):
                        raise ValueError('Embedded old ID has unexpected label: '+label)
                    v[key]=str(KEEP) if isinstance(x,str) else KEEP;changes+=1
                elif isinstance(x,(dict,list)):walk(x)
        elif isinstance(v,list):
            for x in v:walk(x)
    walk(value)
    if not changes:return raw,0
    revised=json.dumps(value,ensure_ascii=False)
    return (json.dumps(revised,ensure_ascii=False) if double else revised),changes

def get_state(cur):
    state={}
    cur.execute('SELECT count(*) AS n FROM public.api_author');state['author_count']=cur.fetchone()['n']
    cur.execute('SELECT count(*) AS n FROM public.api_author_history');state['history_count']=cur.fetchone()['n']
    cur.execute('SELECT * FROM public.api_author WHERE new_author_id=ANY(%s) ORDER BY new_author_id',([OLD,KEEP],))
    state['authors']=[dict(r) for r in cur.fetchall()]
    mapping={r['new_author_id']:r for r in state['authors']}
    validate_author(mapping.get(OLD),True);validate_author(mapping.get(KEEP))
    cur.execute('SELECT * FROM public.api_author_history WHERE author_id=ANY(%s) ORDER BY record_id',([OLD,KEEP],))
    state['histories']=[dict(r) for r in cur.fetchall()]
    if not {r['record_id'] for r in state['histories'] if r['author_id']==OLD}.issubset({1849,5476}):raise ValueError('Unexpected old-owner histories')
    cur.execute('SELECT * FROM public.api_author_history_parliament WHERE name ILIKE %s OR author_id=ANY(%s) ORDER BY id',('%Mordi%',[OLD,KEEP]))
    state['official']=[dict(r) for r in cur.fetchall()]
    for r in state['official']:
        if _anchored_name_key(normalize_malaysian_name(r['name']))!='MORDI BIMOL' or r['author_id'] not in (None,OLD,KEEP):
            raise ValueError('Unexpected official Mordi identity')
        if r['term'] not in (14,15):raise ValueError('Unexpected official Mordi term')
    cur.execute('SELECT * FROM public.api_attendance WHERE author_id=%s',(OLD,))
    state['attendance']=[dict(r) for r in cur.fetchall()]
    # Attendance schema has no FK identifying whether these are person/history
    # IDs. None exist in the inspected data; stop rather than guess if that changes.
    if state['attendance']:raise ValueError('Unexpected attendance references require review')
    cur.execute("SELECT sitting_id,filename,speech_data FROM public.api_sitting WHERE speech_data LIKE '%3940%'")
    state['sittings']=[]
    for r in cur:
        revised,count=patch_json(r['speech_data'])
        if count:state['sittings'].append(dict(r,revised=revised,replacements=count))
    cur.execute('SELECT p.speech_id,p.speaker_id FROM public.api_speech p JOIN public.api_author_history h ON h.record_id=p.speaker_id WHERE h.author_id=ANY(%s) ORDER BY p.speech_id',([OLD,KEEP],))
    state['speech_links']=[dict(r) for r in cur.fetchall()]
    return state

def apply_state(cur,state):
    cur.execute('UPDATE public.api_author_history SET author_id=%s WHERE author_id=%s RETURNING record_id',(KEEP,OLD))
    moved=[r['record_id'] for r in cur.fetchall()]
    official=[r['id'] for r in state['official'] if r['author_id']!=KEEP]
    if official:cur.execute('UPDATE public.api_author_history_parliament SET author_id=%s WHERE id=ANY(%s)',(KEEP,official))
    for r in state['sittings']:
        cur.execute('UPDATE public.api_sitting SET speech_data=%s WHERE sitting_id=%s AND speech_data=%s',
                    (r['revised'],r['sitting_id'],r['speech_data']))
        if cur.rowcount!=1:raise ValueError('Sitting JSON changed during migration')
    cur.execute('DELETE FROM public.api_author WHERE new_author_id=%s RETURNING new_author_id',(OLD,))
    deleted=cur.fetchone() is not None
    cur.execute('SELECT * FROM public.api_author_history WHERE author_id=%s ORDER BY record_id',(KEEP,))
    after=[dict(r) for r in cur.fetchall()]
    for old in state['histories']:
        got=next((r for r in after if r['record_id']==old['record_id']),None)
        if got is None:raise ValueError('History ID lost')
        for field,value in old.items():
            if field not in {'author_id','updated_at'} and got[field]!=value:raise ValueError('History data changed unexpectedly')
    cur.execute('SELECT p.speech_id,p.speaker_id FROM public.api_speech p JOIN public.api_author_history h ON h.record_id=p.speaker_id WHERE h.author_id=%s ORDER BY p.speech_id',(KEEP,))
    if [dict(r) for r in cur.fetchall()]!=state['speech_links']:raise ValueError('Speech/history links changed')
    for table in ['api_author_history','api_author_history_parliament','api_attendance']:
        cur.execute('SELECT count(*) AS n FROM public.'+table+' WHERE author_id=%s',(OLD,))
        if cur.fetchone()['n']:raise ValueError('Old relational reference remains')
    for r in state['sittings']:
        cur.execute('SELECT speech_data FROM public.api_sitting WHERE sitting_id=%s',(r['sitting_id'],))
        if patch_json(cur.fetchone()['speech_data'])[1]:raise ValueError('Old JSON reference remains')
    cur.execute('SELECT count(*) AS n FROM public.api_author');assert cur.fetchone()['n']==state['author_count']-int(deleted)
    cur.execute('SELECT count(*) AS n FROM public.api_author_history');assert cur.fetchone()['n']==state['history_count']
    return {'retired_author_id':OLD,'canonical_author_id':KEEP,'deleted_author_row':deleted,
            'histories_transferred':moved,'official_rows_linked':len(official),
            'sitting_json_updated':len(state['sittings']),
            'embedded_ids_updated':sum(r['replacements'] for r in state['sittings']),
            'speech_links_preserved':len(state['speech_links'])}

def select_target(environment_file, environment, production):
    if production:
        if environment_file.name != '.env.prod' or environment.get('S3_DATAPROC_BUCKET') != PROD_BUCKET:
            raise ValueError('Production requires .env.prod and the production bucket')
        return 'production', PROD_BUCKET
    if environment_file.name != '.env' or environment.get('S3_DATAPROC_BUCKET') != DEV_BUCKET:
        raise ValueError('Default target is development; production requires explicit --production')
    return 'development', DEV_BUCKET


def main():
    p=argparse.ArgumentParser(__doc__)
    p.add_argument('--env-file',type=Path,default=Path('.env'));p.add_argument('--apply',action='store_true')
    p.add_argument('--production', action='store_true', help='Explicitly target production; requires .env.prod')
    a=p.parse_args();env=dotenv_values(a.env_file)
    try:environment_name,bucket=select_target(a.env_file,env,a.production)
    except ValueError as error:p.error(str(error))
    s3=boto3.client('s3',region_name=env.get('AWS_REGION') or 'ap-southeast-5')
    run=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+uuid.uuid4().hex[:8]
    out=ROOT/'hansards_pipelines/hansards_pipelines/seed_data/author_history_parliament/outputs'/('merge_mordi_'+environment_name+'_'+run);out.mkdir(parents=True)
    originals={};revised={}
    for key in KEYS:
        obj=s3.get_object(Bucket=bucket,Key=key);body=obj['Body'].read()
        frame=pd.read_csv(io.BytesIO(body),dtype=str,keep_default_na=False)
        originals[key]={'bytes':body,'etag':obj['ETag'],'frame':frame}
        revised[key]=patch_csv(frame,key)
    # Regenerate author seed using the existing pipeline and preserve all other IDs.
    author_seed=revised[KEYS[0]].copy();check_duplicate_ids(author_seed)
    author_seed['_normalized_name']=normalize_names(author_seed)
    author_seed=deduplicate(author_seed).drop(columns='_normalized_name')
    if set(author_seed.new_author_id.astype(int))!=set(originals[KEYS[1]]['frame'].new_author_id.astype(int))-{OLD}:
        raise ValueError('Seed regeneration changes unrelated IDs')
    expected_seed=patch_csv(originals[KEYS[1]]['frame'],KEYS[1])
    pd.testing.assert_frame_equal(author_seed.reset_index(drop=True),expected_seed.reset_index(drop=True))
    revised[KEYS[1]]=author_seed
    with psycopg2.connect(env['HANSARD_DB_URL'],connect_timeout=10) as conn:
        conn.set_session(readonly=not a.apply,isolation_level='REPEATABLE READ')
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SET LOCAL lock_timeout='10s'");cur.execute("SET LOCAL statement_timeout='90s'")
            if a.apply:
                cur.execute('LOCK TABLE public.api_author,public.api_author_history,public.api_author_history_parliament,public.api_attendance IN SHARE ROW EXCLUSIVE MODE')
            state=get_state(cur)
            (out/'database_before.json.gz').write_bytes(gzip.compress(json.dumps(state,default=str).encode()))
            summary={'environment':environment_name,'bucket':bucket,'mode':'preview_only','run_id':run,'old_id':OLD,'keep_id':KEEP,
                     'old_histories':[r['record_id'] for r in state['histories'] if r['author_id']==OLD],
                     'official_rows':len(state['official']),'sitting_json_records':len(state['sittings']),
                     'embedded_refs':sum(r['replacements'] for r in state['sittings']),
                     'speech_rows':len(state['speech_links'])}
            (out/'summary.json').write_text(json.dumps(summary,indent=2))
            if a.apply:
                archives={}
                # Verify ALL archives before replacing ANY active canonical file.
                for key in KEYS:
                    if revised[key].to_csv(index=False).encode()==originals[key]['bytes']:continue
                    parent,name=key.rsplit('/',1);archive=f'{parent}/archived/{run.split("-")[0]}/{name}'
                    put_new_object(s3,Bucket=bucket,Key=archive,Body=originals[key]['bytes'],ContentType='text/csv')
                    if s3.get_object(Bucket=bucket,Key=archive)['Body'].read()!=originals[key]['bytes']:raise ValueError('Archive mismatch')
                    archives[key]=f's3://{bucket}/{archive}'
                backup_key=f'{PREFIX}/reports/{run}/database_before.json.gz'
                put_new_object(s3,Bucket=bucket,Key=backup_key,Body=(out/'database_before.json.gz').read_bytes(),ContentType='application/gzip')
                for key in archives:put_version(s3,bucket,key,revised[key].to_csv(index=False).encode(),originals[key]['etag'])
                applied=apply_state(cur,state)
                summary.update(mode='applied',archives=archives,application=applied)
        # Commit succeeds before marking changes applied.
    (out/'summary.json').write_text(json.dumps(summary,indent=2))
    applied_flag = 'Yes' if a.apply else 'No'
    changes=[]
    def change(table, record, field, old, new):
        changes.append({'table':table,'record_id':record,'field':field,
                        'old_value':old,'new_value':new,'applied':applied_flag})
    old_profile=next((r for r in state['authors'] if r['new_author_id']==OLD),None)
    if old_profile:change('api_author',OLD,'author_record',old_profile,None)
    for row in state['histories']:
        if row['author_id']==OLD:change('api_author_history',row['record_id'],'author_id',OLD,KEEP)
    for row in state['official']:
        if row['author_id']!=KEEP:change('api_author_history_parliament',row['id'],'author_id',row['author_id'],KEEP)
    for row in state['sittings']:
        change('api_sitting',row['sitting_id'],f"embedded_author_id ({row['replacements']} occurrences)",OLD,KEEP)
    for key in KEYS:
        original=originals[key]['frame'];result=revised[key]
        if key.endswith('/author.csv'):
            for row in original[original.new_author_id.astype(int)==OLD].to_dict('records'):
                change(key,OLD,'author_record',row,None)
        else:
            by_record={int(r['record_id']):r for r in result.to_dict('records')}
            for row in original[original.author_id.astype(int)==OLD].to_dict('records'):
                for field in ['author_id','author_name']:
                    if field in row and row[field]!=by_record[int(row['record_id'])][field]:
                        change(key,row['record_id'],field,row[field],by_record[int(row['record_id'])][field])
    write_csv(out/'changes.csv',changes)
    if not changes:(out/'changes.csv').write_text('table,record_id,field,old_value,new_value,applied\n')
    if a.apply:
        for name,kind in [('summary.json','application/json'),('changes.csv','text/csv')]:
            body=(out/name).read_bytes();key=f'{PREFIX}/reports/{run}/{name}'
            put_new_object(s3,Bucket=bucket,Key=key,Body=body,ContentType=kind)
            if s3.get_object(Bucket=bucket,Key=key)['Body'].read()!=body:raise ValueError('Report verification failed')
    print(json.dumps(summary,indent=2));print('Report:',out)

if __name__=='__main__':main()
