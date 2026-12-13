"""Sync accepted name and birth corrections: development S3 master -> seed -> selected DB authors."""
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
from hansards_pipelines.seed_data.author_history.prepare_seed_author_history import prepare_seed_data
from upload_reports import DEV_BUCKET,PREFIX,put_new_object,upload_reports
from import_members import write_csv,find_latest_official_csv,read_official_csv,verify_official_source

MASTER='canonical/master/author.csv';SEED='canonical/seed/author.csv'
HISTORY_MASTER='canonical/master/author_history.csv';HISTORY_SEED='canonical/seed/author_history.csv'
FIELDS=['new_author_id','name','birth_year','ethnicity','sex']

def canonical(value):
    return None if pd.isna(value) else value

def corrected_files(master,seed,changes):
    check_duplicate_ids(master);check_duplicate_ids(seed)
    result=master.copy();accepted={}
    for row in changes:
        if row['table']!='api_author' or row['field'] not in {'birth_year','name'}:
            raise ValueError('Only accepted author name/birth-year corrections supported')
        aid=int(row['record_id']);field=row['field']
        old=row['old_value'];new=row['new_value']
        if field=='birth_year':old=int(old) if old is not None and str(old) else None;new=int(new)
        else:
            if not isinstance(new,str) or not new.strip():raise ValueError('Empty official name')
        if field in accepted.setdefault(aid,{}):raise ValueError('Repeated correction for author field')
        accepted[aid][field]=(old,new)
    for row in changes:
        aid=int(row['record_id']);field=row['field'];old,new=accepted[aid][field]
        found=result[result.new_author_id==aid]
        if len(found)!=1:raise ValueError('Accepted author missing from master')
        if canonical(found.iloc[0][field]) not in (old,new):raise ValueError('Master value differs from accepted correction')
        permitted_names={row['name']}
        if 'name' in accepted[aid]:permitted_names.update(accepted[aid]['name'])
        if found.iloc[0]['name'] not in permitted_names:raise ValueError('Master identity differs from accepted author')
        result.loc[result.new_author_id==aid,field]=new
    normalized=result.copy();normalized['_normalized_name']=normalize_names(normalized)
    regenerated=deduplicate(normalized).drop(columns='_normalized_name')
    if set(regenerated.new_author_id)!=set(seed.new_author_id):raise ValueError('Regeneration changes seed IDs; stop for investigation')
    before=seed.set_index('new_author_id');after=regenerated.set_index('new_author_id')
    for aid in before.index:
        for field in ['name','birth_year','ethnicity','sex']:
            a,b=canonical(before.loc[aid,field]),canonical(after.loc[aid,field])
            allowed=accepted.get(aid,{}).get(field)
            if a!=b and not (allowed and a in allowed and b==allowed[1]):
                raise ValueError('Unexpected seed change outside accepted corrections')
    return result,regenerated,accepted

def put_version(s3,bucket,key,body,etag):
    def require(params,**unused):params['headers']['If-Match']=etag
    event='before-call.s3.PutObject';s3.meta.events.register_first(event,require,unique_id='author-sync-if-match')
    try:s3.put_object(Bucket=bucket,Key=key,Body=body,ContentType='text/csv')
    finally:s3.meta.events.unregister(event,unique_id='author-sync-if-match')
    if s3.get_object(Bucket=bucket,Key=key)['Body'].read()!=body:raise ValueError('S3 write verification failed')

def archive_author_csv(s3_client, source_key, source_bytes, timestamp):
    if source_key not in (MASTER, SEED, HISTORY_MASTER):
        raise ValueError('Only supported canonical author CSVs can be archived')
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
    for aid,fields in accepted.items():
        if aid not in db:raise ValueError('Selected author missing from DB')
        sr=seed.loc[seed.new_author_id==aid].iloc[0]
        for index,field in enumerate(FIELDS):
            current=db[aid][index];desired=canonical(sr[field]);allowed=fields.get(field)
            if (allowed and current not in allowed) or (not allowed and desired!=current):
                raise ValueError('Seed would overwrite unaccepted selected-author fields')
        expected[aid]=db[aid]
    reports=[]
    for key,frame in [(MASTER,master),(SEED,seed)]:
        original=frames[key].set_index('new_author_id')
        for aid,fields in accepted.items():
            for field,(_,new) in fields.items():
                old=canonical(original.loc[aid,field])
                if old!=new:reports.append(dict(table=key,record_id=aid,field=field,old_value=old,new_value=new,applied='No'))
    for aid,fields in accepted.items():
        for field,(_,new) in fields.items():
            old=db[aid][FIELDS.index(field)]
            if old!=new:reports.append(dict(table='api_author',record_id=aid,field=field,old_value=old,new_value=new,applied='No'))
    name_fields={aid:fields['name'] for aid,fields in accepted.items() if 'name' in fields}
    aliases=[];alias_before=[];history_frames={}
    if name_fields:
        with psycopg2.connect(env['HANSARD_DB_URL'],connect_timeout=10) as c:
            c.set_session(readonly=True)
            with c.cursor() as q:
                q.execute('SELECT author_id,name,source FROM public.api_author_alias ORDER BY id');alias_before=q.fetchall()
        alias_keys={(r[0],r[1].strip().lower()) for r in alias_before}
        alias_candidates=[(aid,old,'previous_author_name') for aid,(old,new) in name_fields.items() if old!=new]
        for row in changes:
            if row['field']=='name':
                alternatives=row.get('parliament_aliases') or []
                if isinstance(alternatives,str):alternatives=json.loads(alternatives)
                if not isinstance(alternatives,list) or any(not isinstance(name,str) or not name.strip() for name in alternatives):
                    raise ValueError('Official alternative aliases must be nonempty names')
                alias_candidates.extend((int(row['record_id']),name,'parlimen') for name in alternatives)
        for aid,name,source in alias_candidates:
            key=(aid,name.strip().lower())
            if key not in alias_keys:
                aliases.append((aid,name,source));alias_keys.add(key)
                reports.append(dict(table='api_author_alias',record_id=aid,field='name',old_value=None,new_value=name,source=source,applied='No'))
        for key in (HISTORY_MASTER,HISTORY_SEED):
            obj=s3.get_object(Bucket=DEV_BUCKET,Key=key);body=obj['Body'].read()
            objects[key]=dict(body=body,etag=obj['ETag'])
            frames[key]=pd.read_csv(io.BytesIO(body),dtype=str,keep_default_na=False)
        history=frames[HISTORY_MASTER].copy()
        if history.record_id.duplicated().any():raise ValueError('Duplicate master history IDs')
        for aid,(_,new) in name_fields.items():
            mask=history.author_id.astype(int)==aid
            for row in history.loc[mask].to_dict('records'):
                if row['author_name']!=new:reports.append(dict(table=HISTORY_MASTER,record_id=row['record_id'],field='author_name',old_value=row['author_name'],new_value=new,applied='No'))
            history.loc[mask,'author_name']=new
        pd.testing.assert_frame_equal(prepare_seed_data(history).reset_index(drop=True),frames[HISTORY_SEED].reset_index(drop=True))
        history_frames={HISTORY_MASTER:history,HISTORY_SEED:frames[HISTORY_SEED]}
    desired={MASTER:master,SEED:seed,**history_frames}
    # Identical cells retain their original bytes; reruns do not archive/rewrite.
    payloads={key:(frame.to_csv(index=False).encode() if not frame.equals(frames[key]) else objects[key]['body']) for key,frame in desired.items()}
    return dict(objects=objects,master=master,seed=seed,accepted=accepted,before=before,expected=expected,reports=reports,
                aliases=aliases,alias_before=alias_before,payloads=payloads,name_fields=name_fields)


def load_names_from_seed(env,plan,seed):
    """Preserve previous names and load selected seed values in one DB commit."""
    expected=plan['before'];desired=[]
    for row in expected:
        values=list(row)
        for field,(_,new) in plan['accepted'].get(row[0],{}).items():values[FIELDS.index(field)]=new
        desired.append(tuple(values))
    with psycopg2.connect(env['HANSARD_DB_URL'],connect_timeout=10) as c:
        with c.cursor() as q:
            q.execute("SET LOCAL lock_timeout='10s'");q.execute("SET LOCAL statement_timeout='60s'")
            q.execute('LOCK TABLE public.api_author,public.api_author_alias IN SHARE ROW EXCLUSIVE MODE')
            q.execute('SELECT new_author_id,name,birth_year,ethnicity,sex FROM public.api_author ORDER BY new_author_id')
            if q.fetchall()!=expected:raise ValueError('Authors changed since synchronization preview')
            q.execute('SELECT author_id,name,source FROM public.api_author_alias ORDER BY id')
            if q.fetchall()!=plan['alias_before']:raise ValueError('Aliases changed since synchronization preview')
            for aid in plan['accepted']:
                row=seed.loc[seed.new_author_id==aid]
                if len(row)!=1:raise ValueError('Selected seed author missing or duplicated')
                values=tuple(canonical(row.iloc[0][field]) for field in FIELDS)
                wanted=next(r for r in desired if r[0]==aid)
                if values!=wanted:raise ValueError('Saved seed differs from accepted profile values')
            for alias in plan['aliases']:
                q.execute('INSERT INTO public.api_author_alias(author_id,name,source) VALUES (%s,%s,%s)',alias)
            for aid in plan['accepted']:
                row=seed.loc[seed.new_author_id==aid].iloc[0]
                year=canonical(row.birth_year)
                q.execute('UPDATE public.api_author SET name=%s,birth_year=%s WHERE new_author_id=%s AND (name IS DISTINCT FROM %s OR birth_year IS DISTINCT FROM %s)',
                    (row['name'],int(year) if year is not None else None,aid,row['name'],int(year) if year is not None else None))
                if q.rowcount not in (0,1):raise ValueError('Unexpected selected-author update count')
            q.execute('SELECT new_author_id,name,birth_year,ethnicity,sex FROM public.api_author ORDER BY new_author_id')
            if q.fetchall()!=desired:raise ValueError('Database differs from accepted names/birth years')
            q.execute('SELECT author_id,name,source FROM public.api_author_alias ORDER BY id')
            if q.fetchall()!=plan['alias_before']+plan['aliases']:raise ValueError('Previous-name alias preservation failed')


def apply_author_sync(s3, env, plan, run):
    """Archive changed canonical CSVs, load selected authors, and verify."""
    master, seed = plan['master'], plan['seed']
    objects, accepted = plan['objects'], plan['accepted']
    before, expected = plan['before'], plan['expected']
    if not accepted:
        return dict(s3_master_verified=True, s3_seed_verified=True, db_verified=True, archives={})
    payloads = plan['payloads']
    if plan['name_fields']:
        for key,obj in objects.items():
            if s3.head_object(Bucket=DEV_BUCKET,Key=key)['ETag']!=obj['etag']:
                raise ValueError('Canonical CSV changed since synchronization preview')
    changed_keys = [key for key in payloads
                    if payloads[key] != objects[key]['body']]
    archives = {}
    for key in changed_keys:
        archives[key] = archive_author_csv(
            s3, key, objects[key]['body'], run.split('-', 1)[0])
    # Verify every required archive before replacing any canonical CSV.
    for key in changed_keys:
        put_version(s3, DEV_BUCKET, key, payloads[key], objects[key]['etag'])
        for row in plan['reports']:
            if row['table']==key:row['applied']='Yes'
    saved=s3.get_object(Bucket=DEV_BUCKET,Key=SEED)['Body'].read()
    if saved!=payloads[SEED]:raise ValueError('Seed changed before DB load')
    if plan['name_fields']:
        load_names_from_seed(env,plan,pd.read_csv(io.BytesIO(saved)))
    else:
        context=type('Context',(),{'log':logging.getLogger('author_sync')})()
        load_author_csv_to_db(DEV_BUCKET,SEED,env['HANSARD_DB_URL'],context,
                              env.get('AWS_REGION'),author_ids=list(accepted),expected_authors=expected)
    for row in plan['reports']:
        if row['table'] in {'api_author','api_author_alias'}:row['applied']='Yes'
    with psycopg2.connect(env['HANSARD_DB_URL'],connect_timeout=10) as c:
        c.set_session(readonly=True)
        with c.cursor() as q:
            q.execute('SELECT new_author_id,name,birth_year,ethnicity,sex FROM public.api_author ORDER BY new_author_id');after=q.fetchall()
    desired=[]
    for row in before:
        values=list(row)
        for field,(_,new) in accepted.get(row[0],{}).items():values[FIELDS.index(field)]=new
        desired.append(tuple(values))
    if after!=desired:raise ValueError('Post-load database differs from intended corrections')
    return dict(s3_master_verified=True, s3_seed_verified=True, db_verified=True, previous_names_preserved=True, archives=archives)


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
             'no_writes':['api_author','api_author_history','api_author_history_parliament','api_author_alias','S3']}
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
