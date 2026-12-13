"""Retire unused development author 10000004; keep Suhaimi as author 4420.

Preview by default. Requires the retiring ID to have no references anywhere in
known author columns, foreign keys, sitting JSON or canonical S3 CSVs. Back up
DB profiles before preserving its name as an alias and deleting the empty row.
"""
import argparse
from datetime import datetime,timezone
import gzip
import io
import json
from pathlib import Path
import sys
import uuid

import boto3
from dotenv import dotenv_values
import pandas as pd
import psycopg2
from psycopg2 import sql
from psycopg2.extras import RealDictCursor

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'hansards_pipelines'),str(ROOT/'hansards_pipelines/hansards_pipelines/seed_data/author_history_parliament')]
from import_members import find_latest_official_csv,read_official_csv,read_members,verify_official_source
from load_history import source_key
from main import write_report
from upload_reports import DEV_BUCKET,put_new_object,upload_reports

KEEP=4420
OLD=10000004
NAME='MOHD SUHAIMI BIN HAJI ABDULLAH'
ALIAS='MOHD SUHAIMI BIN ABDULLAH'
KEYS=['canonical/master/author.csv','canonical/seed/author.csv','canonical/master/author_history.csv','canonical/seed/author_history.csv']


def validate_profiles(profiles):
    by_id={r['new_author_id']:r for r in profiles}
    for aid,name in [(KEEP,NAME),(OLD,ALIAS)]:
        if aid==OLD and aid not in by_id:continue
        row=by_id.get(aid)
        if not row or row['name']!=name or row['birth_year'] not in ({1955} if aid==OLD else {1955,1958}) or row['sex']!='m' or row['ethnicity']!='bumiputera':
            raise ValueError('Unexpected Suhaimi identity; no consolidation')


def get_state(cur):
    state={}
    cur.execute('SELECT * FROM public.api_author WHERE new_author_id=ANY(%s) ORDER BY new_author_id',([KEEP,OLD],))
    state['authors']=[dict(r) for r in cur.fetchall()];validate_profiles(state['authors'])
    cur.execute("SELECT ns.nspname AS schema,t.relname AS table,a.attname AS column FROM pg_constraint con JOIN pg_class t ON t.oid=con.conrelid JOIN pg_namespace ns ON ns.oid=t.relnamespace JOIN pg_attribute a ON a.attrelid=t.oid AND a.attnum=ANY(con.conkey) WHERE con.contype='f' AND con.confrelid='public.api_author'::regclass ORDER BY 1,2,3")
    references=[dict(r) for r in cur.fetchall()]
    cur.execute("SELECT table_schema AS schema,table_name AS table,column_name AS column FROM information_schema.columns WHERE table_schema='public' AND column_name IN ('author_id','new_author_id') ORDER BY table_name,column_name")
    references += [dict(r) for r in cur.fetchall()]
    unique={(r['schema'],r['table'],r['column']) for r in references}
    state['references']=[]
    for schema,table,column in sorted(unique):
        if (schema,table,column)==('public','api_author','new_author_id'):continue
        cur.execute(sql.SQL('SELECT count(*) AS n FROM {}.{} WHERE {}=%s').format(sql.Identifier(schema),sql.Identifier(table),sql.Identifier(column)),(OLD,))
        count=cur.fetchone()['n']
        if count:raise ValueError(f'Retiring ID is referenced by {schema}.{table}.{column}; no deletion')
        state['references'].append(dict(schema=schema,table=table,column=column,count=count))
    cur.execute('SELECT sitting_id FROM public.api_sitting WHERE speech_data LIKE %s ORDER BY sitting_id',('%10000004%',))
    if cur.fetchall():raise ValueError('Retiring ID appears in sitting JSON; inspect before deletion')
    cur.execute('SELECT * FROM public.api_author_history WHERE author_id=%s ORDER BY record_id',(KEEP,));state['histories']=[dict(r) for r in cur.fetchall()]
    if not any(r['record_id']==2031 and str(r['start_date'])=='2022-11-19' for r in state['histories']):raise ValueError('Expected Langkawi history changed')
    cur.execute('SELECT * FROM public.api_author_history_parliament WHERE author_id=%s ORDER BY id',(KEEP,));state['official']=[dict(r) for r in cur.fetchall()]
    if not state['official'] or any(r['term']!=15 or r['constituency_name'].strip().upper()!='LANGKAWI' or str(r['birth_date'])!='1958-04-14' for r in state['official']):raise ValueError('Official Parliament identity evidence changed')
    cur.execute('SELECT * FROM public.api_author_alias ORDER BY id');state['aliases']=[dict(r) for r in cur.fetchall()]
    cur.execute('SELECT p.speech_id,p.speaker_id FROM public.api_speech p JOIN public.api_author_history h ON h.record_id=p.speaker_id WHERE h.author_id=%s ORDER BY speech_id',(KEEP,));state['speech_links']=[dict(r) for r in cur.fetchall()]
    cur.execute('SELECT count(*) AS n FROM public.api_author');state['author_count']=cur.fetchone()['n']
    return state


def has_alias(state):
    return any(r['author_id']==KEEP and r['name'].strip().lower()==ALIAS.lower() for r in state['aliases'])


def main(argv=None):
    parser=argparse.ArgumentParser(__doc__)
    parser.add_argument('--env-file',type=Path,default=Path('.env'));parser.add_argument('--apply',action='store_true')
    args=parser.parse_args(argv);env=dotenv_values(args.env_file)
    if args.env_file.name!='.env' or env.get('S3_DATAPROC_BUCKET')!=DEV_BUCKET:parser.error('Development only; production disabled')
    client=boto3.client('s3',region_name=env.get('AWS_REGION') or 'ap-southeast-5')
    raw,source=read_official_csv(client,DEV_BUCKET,find_latest_official_csv(client,DEV_BUCKET))
    indexed,_=read_members(raw);claims={source_key(r) for _,r in indexed}
    csv_sources=[]
    for key in KEYS:
        obj=client.get_object(Bucket=DEV_BUCKET,Key=key);body=obj['Body'].read()
        frame=pd.read_csv(io.BytesIO(body),dtype=str,keep_default_na=False)
        field='new_author_id' if key.endswith('/author.csv') else 'author_id'
        if frame[field].astype(int).eq(OLD).any():raise ValueError('Retiring ID is present in canonical S3 data; no DB-only deletion')
        csv_sources.append(dict(bucket=DEV_BUCKET,key=key,etag=obj['ETag']))
    with psycopg2.connect(env['HANSARD_DB_URL'],connect_timeout=10) as conn:
        conn.set_session(readonly=True,isolation_level='REPEATABLE READ')
        with conn.cursor(cursor_factory=RealDictCursor) as cur:before=get_state(cur)
    if any(source_key(r['source_row']) not in claims for r in before['official']):raise ValueError('Official source claims not present in current S3 CSV')
    old=next((r for r in before['authors'] if r['new_author_id']==OLD),None)
    changes=[]
    if not has_alias(before):changes.append(dict(table='api_author_alias',record_id=KEEP,field='name',old_value=None,new_value=ALIAS,source='previous_author_name',applied='No'))
    if old:changes.append(dict(table='api_author',record_id=OLD,field='author_record',old_value=old,new_value=None,applied='No'))
    run=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+uuid.uuid4().hex[:8]
    out=ROOT/'hansards_pipelines/hansards_pipelines/seed_data/author_history_parliament/outputs'/run;out.mkdir(parents=True)
    summary=dict(run_id=run,operation='consolidate_suhaimi',environment='development',mode='preview_only',source_input=source,input_sha256=source['sha256'],
        canonical_author_id=KEEP,canonical_name=NAME,retired_author_id=OLD,unused_duplicate=bool(old),speech_links_preserved=len(before['speech_links']),
        s3_csvs_unchanged=csv_sources,db_commit_verified=False)
    write_report(out,summary,changes,[])
    try:
        if args.apply and changes:
            verify_official_source(client,source)
            for obj in csv_sources:verify_official_source(client,obj)
            with psycopg2.connect(env['HANSARD_DB_URL'],connect_timeout=10) as conn:
                conn.set_session(isolation_level='REPEATABLE READ')
                with conn.cursor(cursor_factory=RealDictCursor) as cur:
                    cur.execute("SET LOCAL lock_timeout='10s'");cur.execute("SET LOCAL statement_timeout='90s'")
                    tables={('public','api_author'),('public','api_sitting'),('public','api_speech')}
                    tables.update((r['schema'],r['table']) for r in before['references'])
                    cur.execute(sql.SQL('LOCK TABLE {} IN SHARE ROW EXCLUSIVE MODE').format(sql.SQL(',').join(sql.Identifier(*r) for r in sorted(tables))))
                    if get_state(cur)!=before:raise ValueError('Database changed since preview; rerun')
                    backup=gzip.compress(json.dumps(before,default=str).encode());key=f'canonical/master/archived/{run.split("-",1)[0]}/suhaimi_database.json.gz'
                    put_new_object(client,Bucket=DEV_BUCKET,Key=key,Body=backup,ContentType='application/gzip')
                    if client.get_object(Bucket=DEV_BUCKET,Key=key)['Body'].read()!=backup:raise ValueError('Database backup verification failed')
                    summary['database_backup_uri']=f's3://{DEV_BUCKET}/{key}';write_report(out,summary,changes,[])
                    if not has_alias(before):cur.execute('INSERT INTO public.api_author_alias(author_id,name,source) VALUES (%s,%s,%s)',(KEEP,ALIAS,'previous_author_name'))
                    if old:
                        cur.execute('DELETE FROM public.api_author WHERE new_author_id=%s',(OLD,))
                        if cur.rowcount!=1:raise ValueError('Unexpected duplicate deletion count')
                    after=get_state(cur)
                    keep=next(r for r in before['authors'] if r['new_author_id']==KEEP)
                    if after['authors']!=[keep] or after['author_count']!=before['author_count']-int(old is not None):raise ValueError('Unexpected profile change')
                    for field in ['histories','official','speech_links','references']:
                        if before[field]!=after[field]:raise ValueError(f'Unexpected {field} change')
                    old_aliases={r['id']:r for r in before['aliases']};new_aliases={r['id']:r for r in after['aliases']}
                    if any(new_aliases.get(k)!=v for k,v in old_aliases.items()) or not has_alias(after) or len(after['aliases'])!=len(before['aliases'])+int(not has_alias(before)):
                        raise ValueError('Alias preservation verification failed')
            summary.update(mode='applied',db_commit_verified=True,total_aliases=len(after['aliases']),author_count=after['author_count'])
            for row in changes:row['applied']='Yes'
            write_report(out,summary,changes,[])
            summary=upload_reports(client,DEV_BUCKET,run,raw,summary,(out/'changes.csv').read_bytes(),(out/'exceptions.csv').read_bytes())
            write_report(out,summary,changes,[])
    except Exception as error:
        summary.update(mode='incomplete',error_type=type(error).__name__);write_report(out,summary,changes,[]);raise
    print(json.dumps(summary,indent=2,default=str));print('Reports:',out)
    return summary


if __name__=='__main__':main()
