"""Preserve the verified Hansard spelling JEFFERY KITINGAN as an alias.

Development only; preview by default. Never changes main names or speech links.
"""
import argparse
from collections import Counter
from datetime import datetime, timezone
import gzip
import hashlib
import io
import json
from pathlib import Path
import sys
import uuid

import boto3
from dotenv import dotenv_values
import pandas as pd
import psycopg2
from psycopg2.extras import RealDictCursor

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'hansards_pipelines'),str(ROOT/'hansards_pipelines/hansards_pipelines/seed_data/author_history_parliament')]
from hansards_pipelines.author_matching import (preprocess_names_for_matching,prepare_author_name_choices,
    build_anchored_name_index,normalize_malaysian_name,_anchored_name_key)
from import_members import find_latest_official_csv,read_official_csv,read_members,verify_official_source
from load_history import source_key
from main import write_report
from upload_reports import DEV_BUCKET,put_new_object,upload_reports

AUTHOR=5103
NAME='JEFFERY KITINGAN'
LABEL='Datuk Dr. Jeffery Kitingan [Keningau]'
INDICES={407,409,410,412,414,416}
KEY='tabulated/dewanrakyat/18032019/result.csv'


def leaves(value):
    if isinstance(value,dict):
        if 'speech' in value and 'index' in value: yield value
        else:
            for child in value.values(): yield from leaves(child)
    elif isinstance(value,list):
        for child in value: yield from leaves(child)


def get_state(cur):
    state={}
    for key,query,params in [
        ('authors','SELECT * FROM public.api_author ORDER BY new_author_id',None),
        ('aliases','SELECT * FROM public.api_author_alias ORDER BY id',None),
        ('histories','SELECT h.*,ar.name AS area FROM public.api_author_history h LEFT JOIN public.api_area ar ON ar.id=h.area_id WHERE h.author_id=%s ORDER BY record_id',(AUTHOR,)),
        ('official','SELECT * FROM public.api_author_history_parliament WHERE author_id=%s ORDER BY id',(AUTHOR,)),
        ('sittings','SELECT * FROM public.api_sitting WHERE sitting_id=26550',None),
        ('speeches','SELECT * FROM public.api_speech WHERE sitting_id=26550 ORDER BY speech_id',None),
    ]:
        cur.execute(query,params);state[key]=[dict(r) for r in cur.fetchall()]
    return state


def needed(state):
    return not any(r['author_id']==AUTHOR and r['name'].strip().lower()==NAME.lower() for r in state['aliases'])


def validate(state,source_rows,claims):
    profile=next(r for r in state['authors'] if r['new_author_id']==AUTHOR)
    if profile['name']!='GAPARI BIN KATINGAN @ GEOFFREY KITINGAN' or profile['birth_year']!=1947:
        raise ValueError('Jeffrey identity changed')
    history=next((r for r in state['histories'] if r['record_id']==2131),None)
    if not history or history['area']!='P.180 Keningau' or str(history['start_date'])!='2018-05-09' or str(history['end_date'])!='2022-10-10' or history['exec_posts']:
        raise ValueError('Dated Keningau history no longer agrees')
    if not any(r['term']==14 and r['constituency_name'].strip().upper()=='KENINGAU' and str(r['birth_date'])=='1947-10-22'
               and source_key(r['source_row']) in claims for r in state['official']):
        raise ValueError('Official PRU 14 evidence missing')
    sitting=state['sittings'][0]
    if sitting['filename']!='dr_2019-03-18' or str(sitting['date'])[:10]!='2019-03-18': raise ValueError('Sitting changed')
    value=json.loads(sitting['speech_data'])
    if isinstance(value,str):value=json.loads(value)
    targets=[r for r in leaves(value) if r.get('author')==LABEL]
    if len(targets)!=6 or {int(r['index']) for r in targets}!=INDICES or any(int(r['author_id'])!=AUTHOR for r in targets):
        raise ValueError('Unexpected Hansard speaker references')
    speech_rows=[r for r in state['speeches'] if int(r['index']) in INDICES]
    if len(speech_rows)!=6 or any(r['speaker_id']!=2131 for r in speech_rows): raise ValueError('Unexpected stored speech links')
    text=lambda rows:Counter(' '.join(str(r['speech']).split()) for r in rows)
    original=[r for r in source_rows if str(r.get('author','')).strip()==LABEL]
    if len(original)!=6 or text(original)!=text(targets) or text(targets)!=text(speech_rows):
        raise ValueError('S3 source text does not corroborate the six speeches')
    authors=preprocess_names_for_matching(pd.DataFrame(state['authors']),'name','name_norm')
    authors['name_up']=authors.name_norm.str.upper()
    aliases=pd.DataFrame(state['aliases']+[dict(author_id=AUTHOR,name=NAME)])
    owners=build_anchored_name_index(prepare_author_name_choices(authors,aliases))
    if owners.get(_anchored_name_key(normalize_malaysian_name(NAME)))!={AUTHOR}: raise ValueError('Competing alias owner')
    return speech_rows


def main(argv=None):
    parser=argparse.ArgumentParser(__doc__)
    parser.add_argument('--env-file',type=Path,default=Path('.env'))
    parser.add_argument('--apply',action='store_true')
    args=parser.parse_args(argv);env=dotenv_values(args.env_file)
    if args.env_file.name!='.env' or env.get('S3_DATAPROC_BUCKET')!=DEV_BUCKET: parser.error('Development .env only; production disabled')
    client=boto3.client('s3',region_name=env.get('AWS_REGION') or 'ap-southeast-5')
    raw,official=read_official_csv(client,DEV_BUCKET,find_latest_official_csv(client,DEV_BUCKET))
    indexed,_=read_members(raw);claims={source_key(r) for _,r in indexed}
    obj=client.get_object(Bucket=DEV_BUCKET,Key=KEY);source_bytes=obj['Body'].read()
    source=dict(bucket=DEV_BUCKET,key=KEY,etag=obj['ETag'],sha256=hashlib.sha256(source_bytes).hexdigest())
    rows=pd.read_csv(io.BytesIO(source_bytes),keep_default_na=False).to_dict('records')
    with psycopg2.connect(env['HANSARD_DB_URL'],connect_timeout=10) as conn:
        conn.set_session(readonly=True,isolation_level='REPEATABLE READ')
        with conn.cursor(cursor_factory=RealDictCursor) as cur:before=get_state(cur)
    targets=validate(before,rows,claims)
    changes=[dict(table='api_author_alias',record_id=AUTHOR,field='name',old_value=None,new_value=NAME,source='hansard',applied='No')] if needed(before) else []
    run=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+uuid.uuid4().hex[:8]
    out=ROOT/'hansards_pipelines/hansards_pipelines/seed_data/author_history_parliament/outputs'/run;out.mkdir(parents=True)
    summary=dict(run_id=run,operation='add_jeffery_alias',environment='development',mode='preview_only',source_input=official,input_sha256=official['sha256'],
                 hansard_source=source,proposed_aliases=len(changes),evidence=dict(speech_ids=[r['speech_id'] for r in targets],label=LABEL,history_record_id=2131),db_commit_verified=False)
    write_report(out,summary,changes,[])
    try:
        if args.apply and changes:
            verify_official_source(client,official);verify_official_source(client,source)
            with psycopg2.connect(env['HANSARD_DB_URL'],connect_timeout=10) as conn:
                conn.set_session(isolation_level='REPEATABLE READ')
                with conn.cursor(cursor_factory=RealDictCursor) as cur:
                    cur.execute("SET LOCAL lock_timeout='10s'");cur.execute("SET LOCAL statement_timeout='60s'")
                    cur.execute('LOCK TABLE public.api_author,public.api_author_alias,public.api_author_history,public.api_area,public.api_author_history_parliament,public.api_sitting,public.api_speech IN SHARE ROW EXCLUSIVE MODE')
                    if get_state(cur)!=before:raise ValueError('Database changed since preview')
                    backup=gzip.compress(json.dumps(before,default=str).encode());key=f'canonical/master/archived/{run.split("-",1)[0]}/jeffery_alias_database.json.gz'
                    put_new_object(client,Bucket=DEV_BUCKET,Key=key,Body=backup,ContentType='application/gzip')
                    if client.get_object(Bucket=DEV_BUCKET,Key=key)['Body'].read()!=backup:raise ValueError('Backup verification failed')
                    summary['database_backup_uri']=f's3://{DEV_BUCKET}/{key}'
                    write_report(out,summary,changes,[])
                    cur.execute('INSERT INTO public.api_author_alias(author_id,name,source) VALUES (%s,%s,%s)',(AUTHOR,NAME,'hansard'))
                    after=get_state(cur)
                    if any(before[k]!=after[k] for k in before if k!='aliases'):raise ValueError('Unrelated data changed')
                    existing={r['id']:r for r in after['aliases']}
                    if needed(after) or len(after['aliases'])!=len(before['aliases'])+1 or any(existing.get(r['id'])!=r for r in before['aliases']):raise ValueError('Alias verification failed')
            summary.update(mode='applied',db_commit_verified=True,total_aliases=len(after['aliases']),main_names_and_speech_links_preserved=True)
            changes[0]['applied']='Yes';write_report(out,summary,changes,[])
            summary=upload_reports(client,DEV_BUCKET,run,raw,summary,(out/'changes.csv').read_bytes(),(out/'exceptions.csv').read_bytes())
            write_report(out,summary,changes,[])
    except Exception as error:
        summary.update(mode='incomplete',error_type=type(error).__name__);write_report(out,summary,changes,[]);raise
    print(json.dumps(summary,indent=2,default=str));print('Reports:',out)
    return summary


if __name__=='__main__':main()
