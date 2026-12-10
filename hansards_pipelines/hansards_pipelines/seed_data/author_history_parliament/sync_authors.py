"""Sync accepted birth corrections: development S3 master -> seed -> selected DB authors."""
import argparse
import csv
from datetime import datetime, timezone
import hashlib
import io
import json
import logging
from pathlib import Path
import sys
import uuid

import boto3
import pandas as pd
import psycopg2
from dotenv import dotenv_values

sys.path.insert(0,str(Path(__file__).resolve().parents[3]))
from hansards_pipelines.seed_data.author.handle_duplicate_author import check_duplicate_ids,normalize_names,deduplicate
from hansards_pipelines.seed_data.author.load_author_csv_to_db import load_author_csv_to_db
from upload_reports import DEV_BUCKET,PREFIX,put_new_object,upload_reports
from import_members import write_csv,find_latest_official_csv,read_official_csv,verify_official_source

MASTER='canonical/master/author.csv';SEED='canonical/seed/author.csv'
FIELDS=['new_author_id','name','birth_year','ethnicity','sex']

def canonical(value):
    return None if pd.isna(value) else value

def corrected_files(master,seed,changes):
    check_duplicate_ids(master);check_duplicate_ids(seed)
    result=master.copy();accepted={}
    for r in changes:
        if r['table']!='api_author' or r['field']!='birth_year':raise ValueError('Only accepted author birth-year corrections supported')
        aid=int(r['record_id']);new=int(r['new_value']);old=int(r['old_value']) if r['old_value'] else None
        if aid in accepted:raise ValueError('Repeated correction for author')
        accepted[aid]=(old,new)
        found=result[result.new_author_id==aid]
        if len(found)!=1:raise ValueError('Accepted author missing from master')
        value=canonical(found.iloc[0].birth_year)
        if value not in (old,new):raise ValueError('Master value differs from accepted correction')
        if found.iloc[0]['name']!=r['name']:raise ValueError('Master identity differs from accepted author')
        result.loc[result.new_author_id==aid,'birth_year']=new
    normalized=result.copy();normalized['_normalized_name']=normalize_names(normalized)
    regenerated=deduplicate(normalized).drop(columns='_normalized_name')
    # Do not let the deduplication stage change unrelated seed records or IDs.
    if set(regenerated.new_author_id)!=set(seed.new_author_id):raise ValueError('Regeneration changes seed IDs; stop for investigation')
    before=seed.set_index('new_author_id');after=regenerated.set_index('new_author_id')
    for aid in before.index:
        for field in ['name','birth_year','ethnicity','sex']:
            a,b=canonical(before.loc[aid,field]),canonical(after.loc[aid,field])
            if a!=b and not (aid in accepted and field=='birth_year' and a in accepted[aid] and b==accepted[aid][1]):
                raise ValueError('Unexpected seed change outside accepted corrections')
    return result,regenerated,accepted

def put_version(s3,bucket,key,body,etag):
    def require(params,**unused):params['headers']['If-Match']=etag
    event='before-call.s3.PutObject';s3.meta.events.register_first(event,require,unique_id='author-sync-if-match')
    try:s3.put_object(Bucket=bucket,Key=key,Body=body,ContentType='text/csv')
    finally:s3.meta.events.unregister(event,unique_id='author-sync-if-match')
    if s3.get_object(Bucket=bucket,Key=key)['Body'].read()!=body:raise ValueError('S3 write verification failed')

def archive_author_csv(s3_client, source_key, source_bytes, timestamp):
    if source_key not in (MASTER, SEED):
        raise ValueError('Only master/seed author CSVs can be archived')
    if not timestamp or any(c not in '0123456789TZ' for c in timestamp):
        raise ValueError('Invalid archive timestamp')
    parent, filename = source_key.rsplit('/', 1)
    archive_key = f'{parent}/archived/{timestamp}/{filename}'
    put_new_object(s3_client, Bucket=DEV_BUCKET, Key=archive_key,
                   Body=source_bytes, ContentType='text/csv')
    saved = s3_client.get_object(Bucket=DEV_BUCKET, Key=archive_key)['Body'].read()
    if saved != source_bytes:
        raise ValueError('Archive verification failed; active CSV must not change')
    return f's3://{DEV_BUCKET}/{archive_key}'


def plan_author_sync(s3, env, changes):
    """Read and validate master, seed and selected DB rows without writes."""
    objects={};frames={}
    for key in [MASTER,SEED]:
        obj=s3.get_object(Bucket=DEV_BUCKET,Key=key);body=obj['Body'].read()
        objects[key]={'body':body,'etag':obj['ETag']};frames[key]=pd.read_csv(io.BytesIO(body))
    master,seed,accepted=corrected_files(frames[MASTER],frames[SEED],changes)
    with psycopg2.connect(env['HANSARD_DB_URL'],connect_timeout=10) as c:
        c.set_session(readonly=True)
        with c.cursor() as q:
            q.execute('SELECT new_author_id,name,birth_year,ethnicity,sex FROM public.api_author ORDER BY new_author_id')
            before=q.fetchall()
    db={r[0]:r for r in before};expected={}
    for aid,(old,new) in accepted.items():
        if aid not in db or db[aid][2] not in (old,new):raise ValueError('DB value differs from accepted correction')
        sr=seed.loc[seed.new_author_id==aid].iloc[0]
        if tuple(canonical(sr[f]) for f in ['name','ethnicity','sex'])!=(db[aid][1],db[aid][3],db[aid][4]):
            raise ValueError('Seed would overwrite unrelated selected-author fields')
        expected[aid]=db[aid]
    reports=[]
    for key,frame in [(MASTER,master),(SEED,seed)]:
        original=frames[key].set_index('new_author_id')
        for aid,(_,new) in accepted.items():
            old=canonical(original.loc[aid,'birth_year'])
            if old!=new:reports.append({'table':key,'record_id':aid,'field':'birth_year','old_value':old,'new_value':new,'applied':'No'})
    for aid,(_,new) in accepted.items():
        if db[aid][2]!=new:reports.append({'table':'api_author','record_id':aid,'field':'birth_year','old_value':db[aid][2],'new_value':new,'applied':'No'})
    return dict(objects=objects, master=master, seed=seed, accepted=accepted,
                before=before, expected=expected, reports=reports)


def apply_author_sync(s3, env, plan, run):
    """Archive both originals, replace CSVs, load selected authors, and verify."""
    master, seed = plan['master'], plan['seed']
    objects, accepted = plan['objects'], plan['accepted']
    before, expected = plan['before'], plan['expected']
    if not accepted:
        return dict(s3_master_verified=True, s3_seed_verified=True, db_verified=True, archives={})
    payloads = {MASTER: master.to_csv(index=False).encode(),
                SEED: seed.to_csv(index=False).encode()}
    changed_keys = [key for key in (MASTER, SEED)
                    if payloads[key] != objects[key]['body']]
    archives = {}
    for key in changed_keys:
        archives[key] = archive_author_csv(
            s3, key, objects[key]['body'], run.split('-', 1)[0])
    # All required archives must be verified before replacing either CSV.
    for key in changed_keys:
        put_version(s3, DEV_BUCKET, key, payloads[key], objects[key]['etag'])
    context=type('Context',(),{'log':logging.getLogger('author_sync')})()
    load_author_csv_to_db(DEV_BUCKET,SEED,env['HANSARD_DB_URL'],context,
                          env.get('AWS_REGION'),author_ids=list(accepted),expected_authors=expected)
    with psycopg2.connect(env['HANSARD_DB_URL'],connect_timeout=10) as c:
        c.set_session(readonly=True)
        with c.cursor() as q:
            q.execute('SELECT new_author_id,name,birth_year,ethnicity,sex FROM public.api_author ORDER BY new_author_id');after=q.fetchall()
    desired=[(r[0],r[1],accepted[r[0]][1] if r[0] in accepted else r[2],r[3],r[4]) for r in before]
    if after!=desired:raise ValueError('Post-load database differs from intended corrections')
    return dict(s3_master_verified=True, s3_seed_verified=True, db_verified=True, archives=archives)


def main(argv=None):
    p=argparse.ArgumentParser(__doc__)
    p.add_argument('--changes',type=Path,required=True)
    p.add_argument('--source-key',help='Official S3 key; default newest development source')
    p.add_argument('--env-file',type=Path,default=Path('.env'))
    p.add_argument('--output', type=Path, help='Report directory; may reuse the accepted report directory')
    p.add_argument('--apply',action='store_true');args=p.parse_args(argv);env=dotenv_values(args.env_file)
    if args.env_file.name!='.env' or env.get('S3_DATAPROC_BUCKET')!=DEV_BUCKET:p.error('Development .env only; production disabled')
    logging.basicConfig(level=logging.INFO,format='%(message)s')
    s3=boto3.client('s3',region_name=env.get('AWS_REGION') or 'ap-southeast-5')
    object_key = args.source_key or find_latest_official_csv(s3, DEV_BUCKET)
    source, source_info = read_official_csv(s3, DEV_BUCKET, object_key)
    source_client = s3
    accepted_summary=json.loads(args.changes.with_name('summary.json').read_text())
    if accepted_summary.get('input_sha256')!=source_info['sha256']:
        raise ValueError('Accepted corrections belong to a different official source; pin its --source-key')
    with args.changes.open() as handle:
        changes = list(csv.DictReader(handle))
    # Retain the accepted input when this same report is updated for apply/retry.
    changes = accepted_summary.get('accepted_corrections', changes)
    reuse_report = args.output is not None and args.output.resolve() == args.changes.parent.resolve()
    run = accepted_summary['run_id'] if reuse_report else datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+uuid.uuid4().hex[:8]
    out = args.output or Path(__file__).parent/'outputs'/('sync_'+run)
    out.mkdir(parents=True, exist_ok=reuse_report)
    plan = plan_author_sync(s3, env, changes)
    master, seed, accepted, reports = (plan[k] for k in ('master', 'seed', 'accepted', 'reports'))
    summary={'environment':'development','mode':'preview_only','operation':'sync_author_master_seed_db',
             'run_id':run,'source_input':source_info,'input_sha256':hashlib.sha256(source).hexdigest(),'accepted_authors':len(accepted),
             'accepted_corrections':changes,'evidence':accepted_summary.get('evidence',{}),
             'master_rows':len(master),'seed_rows':len(seed),'blocked_cases':accepted_summary.get('blocked_cases',0),
             'no_writes':['api_author','api_author_history','api_author_history_parliament','S3']}
    write_csv(out/'changes.csv',reports)
    if not reports:(out/'changes.csv').write_text('table,record_id,field,old_value,new_value,applied\n')
    exception_source = args.changes.with_name('exceptions.csv')
    if exception_source.exists():
        exception_bytes = exception_source.read_bytes()
    else:
        exception_bytes = b'record_id,issue\n'
    (out/'exceptions.csv').write_bytes(exception_bytes)
    (out/'summary.json').write_text(json.dumps(summary,indent=2,default=str))
    if args.apply:
        verify_official_source(source_client,source_info)
        verification = apply_author_sync(s3, env, plan, run)
        for r in reports:r['applied']='Yes'
        write_csv(out/'changes.csv',reports)
        if not reports:(out/'changes.csv').write_text('table,record_id,field,old_value,new_value,applied\n')
        summary.update(mode='applied', **verification,
                       no_writes=['api_author_history','api_author_history_parliament'])
        (out/'summary.json').write_text(json.dumps(summary,indent=2,default=str))
        summary=upload_reports(s3,DEV_BUCKET,run,source,summary,(out/'changes.csv').read_bytes(),(out/'exceptions.csv').read_bytes())
        (out/'summary.json').write_text(json.dumps(summary,indent=2,default=str))
    print(json.dumps(summary,indent=2,default=str));print('Changes CSV:',out/'changes.csv')
    return summary

if __name__=='__main__':main()
