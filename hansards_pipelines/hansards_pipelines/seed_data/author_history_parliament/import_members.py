"""Import official Parlimen source rows. Preview by default; --apply writes only the official table."""
import argparse
from collections import Counter,defaultdict
import csv
import io
from datetime import datetime,timezone
import hashlib
import json
from pathlib import Path
import sys
import uuid

import psycopg2
from psycopg2.extras import RealDictCursor
from dotenv import dotenv_values
from match_authors import Matcher,as_date,clean,name_key
from load_history import prepare_history,apply_history,record_key,source_key,describe_changes

HERE=Path(__file__).resolve().parent

def read_members(content):
    with io.StringIO(content.decode('utf-8-sig'),newline='') as f:
        reader=csv.DictReader(f)
        required={'YbName','Kawasan','TahunKehaliran','Pru','jawatan'}
        if not required.issubset(reader.fieldnames or []):raise ValueError('CSV missing required columns: '+', '.join(sorted(required)))
        rows=[];issues=[]
        for i,r in enumerate(reader,2):
            if not clean(r['YbName']) or not clean(r['Kawasan']) or not clean(r['Pru']).isdigit() or int(r['Pru'])<=0:
                raise ValueError(f'CSV row {i}: missing name/constituency or invalid PRU; no source rows may be silently dropped')
            if clean(r['TahunKehaliran']):
                try:as_date(r['TahunKehaliran'])
                except ValueError:
                    issues.append({'source_rows':[i],'issue':'invalid_birth_date','detail':'Birth field excluded; membership can proceed'})
                    # Preserve raw input; typed birth_date is NULL when invalid.
                    pass
            rows.append((i,r))
    return rows,issues

def find_latest_official_csv(s3_client, bucket_name):
    from upload_reports import DEV_BUCKET, PREFIX

    if bucket_name != DEV_BUCKET:
        raise ValueError('Official source reads require the development bucket')
    prefix = PREFIX + '/source/'
    latest = None
    pages = s3_client.get_paginator('list_objects_v2').paginate(
        Bucket=bucket_name, Prefix=prefix)
    for page in pages:
        for obj in page.get('Contents', []):
            if obj['Key'].endswith('/official.csv') and obj.get('Size', 0) > 0:
                candidate = (obj['LastModified'], obj['Key'])
                if latest is None or candidate > latest:
                    latest = candidate
    if latest is None:
        raise ValueError('No official CSV found under ' + prefix)
    return latest[1]


def read_official_csv(s3_client, bucket_name, object_key):
    from upload_reports import DEV_BUCKET, PREFIX

    if bucket_name != DEV_BUCKET:
        raise ValueError('Official source reads require the development bucket')
    prefix = PREFIX + '/source/'
    if not object_key.startswith(prefix) or not object_key.endswith('/official.csv'):
        raise ValueError('Official source key must be under ' + prefix)
    obj = s3_client.get_object(Bucket=bucket_name, Key=object_key)
    content = obj['Body'].read()
    source = {
        'bucket': bucket_name,
        'key': object_key,
        'etag': obj['ETag'],
        'uri': f's3://{bucket_name}/{object_key}',
        'sha256': hashlib.sha256(content).hexdigest(),
    }
    return content, source


def verify_official_source(client,source):
    current=client.head_object(Bucket=source['bucket'],Key=source['key'])
    if current['ETag']!=source['etag']:raise ValueError('S3 official source changed during run; rerun')


def build_preview(indexed,db):
    matcher=Matcher(db['authors'],db['histories'],db['areas'],db['cycles'],db['official'],db.get('aliases',[]))
    groups=defaultdict(list)
    for i,r in indexed:groups[(name_key(r['YbName']),int(r['Pru']))].append((i,r))
    identities=[];prepared=[];issues=[];new_authors=[]
    by_id={a['new_author_id']:a for a in db['authors']}
    for (key,term),items in groups.items():
        aid,status,candidates=matcher.match_person([r for _,r in items])
        identities.append({'source_name':key,'term':term,'source_rows':[i for i,_ in items],'author_id':aid,'status':status,'candidates':candidates})
        if aid is None:
            issues.append({'source_rows':[i for i,_ in items],'issue':status,'detail':candidates})
            if status=='new_author_candidate':
                new_authors.append({'source_name':key,'term':term,'source_rows':[i for i,_ in items],
                    'status':'proposed_only','blocker':'Existing api_author requires ethnicity and sex without defaults; no values inferred. No author ID allocated.'})
        for i,r in items:
            area,area_status=matcher.match_area(r,aid)
            if area is None:issues.append({'source_rows':[i],'author_id':aid,'issue':area_status,'detail':'Membership can retain original constituency with NULL area_id'})
            if not matcher.cycles[int(r['Pru'])]:
                issues.append({'source_rows':[i],'author_id':aid,'issue':'missing_parliamentary_term','detail':'No DR meeting ranges; term membership cannot be temporally corroborated'})
            try:birth=as_date(r['TahunKehaliran'])
            except ValueError:birth=None
            first=min((c['start_date'] for c in matcher.cycles[int(r['Pru'])]),default=None)
            if birth and first and birth>=first:
                issues.append({'source_rows':[i],'author_id':aid,'issue':'birth_after_term_started','detail':str(birth)});birth=None
            if birth and aid is not None and by_id[aid]['birth_year'] is not None and birth.year!=by_id[aid]['birth_year']:
                issues.append({'source_rows':[i],'author_id':aid,'issue':'birth_year_conflict','detail':{'db':by_id[aid]['birth_year'],'official':birth.year,'action':'No api_author update'}})
            prepared.append({'author_id':aid,'name':r['YbName'].strip(),'birth_date':str(birth) if birth else None,
                             'term':int(r['Pru']),'area_id':area,'constituency_name':r['Kawasan'].strip(),
                             'role':clean(r['jawatan']) or None,'source_rows':[i],'source_row':dict(r)})
    # A PRU-specific result may expose duplicate canonical IDs for the same
    # source name/birth date. Flag it; do not silently consolidate identities.
    source_people=defaultdict(list)
    for r in prepared:
        birth=clean(r['source_row']['TahunKehaliran'])
        if birth:source_people[(name_key(r['name']),birth)].append(r)
    for person,claims in source_people.items():
        owners={r['author_id'] for r in claims if r['author_id'] is not None}
        if len(owners)>1:
            issues.append({'issue':'cross_term_author_id_conflict','source_rows':[i for r in claims for i in r['source_rows']],
                           'detail':{'source_name':person[0],'candidate_author_ids':sorted(owners),
                                     'action':'Investigate duplicate identities; do not merge or approve these links automatically'}})
    # Official dates may disagree across title/role variants of the same matched person.
    births=defaultdict(set)
    for r in prepared:
        if r['birth_date'] and r['author_id'] is not None:births[r['author_id']].add(r['birth_date'])
    for aid,dates in births.items():
        if len(dates)>1:
            issues.append({'author_id':aid,'issue':'conflicting_official_person_birth_dates','detail':sorted(dates)})
            # Preserve each official claim independently; do not reconcile source fields here.
    # Report fresh validation separately: load planning intentionally preserves
    # existing IDs until an explicit reassignment/clearing step is authorized.
    old_by_key={record_key(r):r for r in db['official']}
    seen=Counter();audit=[]
    for r in prepared:
        content=source_key(r['source_row']);seen[content]+=1
        old=old_by_key.get((content,seen[content]))
        if old and old['author_id']!=r['author_id']:
            audit.append({'existing_id':old['id'],'source_rows':r['source_rows'],'name':r['name'],
                          'term':r['term'],'stored_author_id':old['author_id'],
                          'validated_author_id':r['author_id'],
                          'action':'hold_stored_mapping; audit_only_no_database_change'})
    validated_counts={'resolved':sum(r['author_id'] is not None for r in prepared),
                      'unresolved':sum(r['author_id'] is None for r in prepared)}
    plan,load_issues=prepare_history(prepared,db['official'])
    return {'identities':identities,'rows':plan,'exceptions':issues+load_issues,'new_authors':new_authors,'mapping_audit':audit,'validation':[validated_counts]}

def write_csv(path,rows):
    if not rows:path.write_text('');return
    with path.open('w',encoding='utf-8',newline='') as f:
        w=csv.DictWriter(f,fieldnames=list(dict.fromkeys(k for r in rows for k in r)));w.writeheader()
        for r in rows:w.writerow({k:json.dumps(v,default=str,ensure_ascii=False) if isinstance(v,(dict,list)) else v for k,v in r.items()})

def main():
    p=argparse.ArgumentParser(__doc__)
    p.add_argument('--source-key',help='Official S3 key; default: newest source/.../official.csv in development bucket')
    p.add_argument('--env-file',required=True,type=Path)
    p.add_argument('--output',type=Path)
    p.add_argument('--upload-reports',action='store_true',help='Archive source and reports to the configured development dataproc bucket')
    p.add_argument('--apply',action='store_true',help='Ingest only api_author_history_parliament; never creates/updates authors or existing history')
    args=p.parse_args()
    environment=dotenv_values(args.env_file)
    if args.upload_reports:
        from upload_reports import DEV_BUCKET
        if environment.get('S3_DATAPROC_BUCKET')!=DEV_BUCKET:
            p.error('--upload-reports requires the development dataproc bucket configuration')
    import boto3
    source_client = boto3.client('s3', region_name=environment.get('AWS_REGION') or 'ap-southeast-5')
    bucket_name = environment['S3_DATAPROC_BUCKET']
    object_key = args.source_key or find_latest_official_csv(source_client, bucket_name)
    source_bytes, source_info = read_official_csv(source_client, bucket_name, object_key)
    input_hash=source_info['sha256']
    indexed,issues=read_members(source_bytes)
    run_id=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+uuid.uuid4().hex[:8]
    out=args.output or HERE/'outputs'/datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    out.mkdir(parents=True,exist_ok=False)
    queries={'authors':'SELECT new_author_id,name,birth_year FROM public.api_author',
             'histories':'SELECT record_id,author_id,area_id,start_date,end_date,exec_posts FROM public.api_author_history',
             'areas':'SELECT id,name,type FROM public.api_area',
             'cycles':'SELECT house,term,start_date,end_date FROM public.api_parliamentary_cycle WHERE house=0',
             'official':'SELECT * FROM public.api_author_history_parliament'}
    ingestion_committed=False
    summary={'run_id':run_id,'input_sha256':input_hash,'source_input':source_info}
    try:
        with psycopg2.connect(dotenv_values(args.env_file)['HANSARD_DB_URL'],connect_timeout=10) as c:
            c.set_session(readonly=True,isolation_level='REPEATABLE READ')
            with c.cursor(cursor_factory=RealDictCursor) as q:
                q.execute("SET LOCAL statement_timeout='30s'")
                db={}
                for label,sql in queries.items():q.execute(sql);db[label]=[dict(r) for r in q.fetchall()]
        result=build_preview(indexed,db);result['exceptions']=issues+result['exceptions']
        simulated=[dict(r,id=i+1) for i,r in enumerate(result['rows'])]
        replay,_=prepare_history(result['rows'],simulated)
        if any(r['action']!='unchanged' for r in replay):raise ValueError('Rerun simulation failed')
        summary={'mode':'preview_only','input_sha256':input_hash,
                 'run_id':run_id,'configuration':args.env_file.name,'source_input':source_info,
                 'generated_at':datetime.now(timezone.utc).isoformat(),'input_rows':len(indexed),
                 'identity_term_groups':dict(Counter(r['status'] for r in result['identities'])),
                 'official_records':dict(Counter(r['action'] for r in result['rows'])),
                 'exception_types':dict(Counter(r['issue'] for r in result['exceptions'])),
                 'new_author_candidates':len(result['new_authors']),
                 'preserved_source_rows':len(result['rows']),
                 'matched_source_rows':sum(r['author_id'] is not None for r in result['rows']),
                 'unresolved_source_rows':sum(r['author_id'] is None for r in result['rows']),
                 'fresh_pru_validation':result['validation'][0],
                 'stored_mapping_discrepancies':len(result['mapping_audit']),
                 'rerun_simulation':'all planned records unchanged; no database writes',
                 'db_counts':{k:len(v) for k,v in db.items()},
                 'destination':'api_author_history_parliament',
                 'no_writes':['api_author','api_author_history','api_author_history_parliament','S3']}
        summary['evidence'] = {key: value for key, value in result.items() if key != 'exceptions'}
        write_csv(out/'exceptions.csv', result['exceptions'])
        (out/'summary.json').write_text(json.dumps(summary,indent=2,default=str))
        if args.apply:
            # Read/planning remains read-only above. Only this explicit branch writes.
            verify_official_source(source_client,source_info)
            with psycopg2.connect(dotenv_values(args.env_file)['HANSARD_DB_URL'],connect_timeout=10) as conn:
                applied=apply_history(conn,result['rows'],db['official'])
            ingestion_committed=True
            summary.update(mode='applied',application=applied)
            summary['no_writes']=['api_author','api_author_history','S3']
            (out/'summary.json').write_text(json.dumps(summary,indent=2,default=str))
        changes=describe_changes(result['rows'],applied=ingestion_committed)
        write_csv(out/'changes.csv',changes)
        if not changes:(out/'changes.csv').write_text('table,record_id,source_rows,field,old_value,new_value,applied\n')
        if not result['exceptions']:(out/'exceptions.csv').write_text('source_rows,author_id,issue,detail\n')
        if args.upload_reports:
            import boto3
            from upload_reports import upload_reports
            client = source_client
            summary=upload_reports(client,environment['S3_DATAPROC_BUCKET'],run_id,source_bytes,summary,
                                   (out/'changes.csv').read_bytes(),(out/'exceptions.csv').read_bytes())
            (out/'summary.json').write_text(json.dumps(summary,indent=2,default=str))
        print(json.dumps(summary,indent=2));print('Reports:',out)
    except Exception as e:
        summary.update(mode='incomplete',error_type=type(e).__name__,ingestion_committed=ingestion_committed)
        (out/'summary.json').write_text(json.dumps(summary,indent=2,default=str))
        for filename,header in [('changes.csv','table,record_id,field,old_value,new_value,applied'),
                                ('exceptions.csv','source_rows,author_id,issue,detail')]:
            if not (out/filename).exists():(out/filename).write_text(header+'\n')
        print('Preview failed:',type(e).__name__,file=sys.stderr);return 1
    return 0

if __name__=='__main__':sys.exit(main())
