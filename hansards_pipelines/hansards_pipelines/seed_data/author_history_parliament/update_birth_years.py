"""Preview/apply supported Parlimen birth-year corrections, DEVELOPMENT ONLY."""
import argparse
from collections import defaultdict
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import uuid

import psycopg2
from psycopg2.extras import RealDictCursor
from dotenv import dotenv_values
from import_members import read_members, build_preview, write_csv, find_latest_official_csv, read_official_csv, verify_official_source
from match_authors import as_date, clean
from load_history import source_key
from upload_reports import DEV_BUCKET, upload_reports

HERE=Path(__file__).resolve().parent
QUERIES={'authors':'SELECT new_author_id,name,birth_year FROM public.api_author ORDER BY new_author_id',
         'histories':'SELECT record_id,author_id,area_id,start_date,end_date,exec_posts FROM public.api_author_history ORDER BY record_id',
         'areas':'SELECT id,name,type FROM public.api_area ORDER BY id',
         'cycles':'SELECT house,term,start_date,end_date FROM public.api_parliamentary_cycle ORDER BY cycle_id',
         'official':'SELECT * FROM public.api_author_history_parliament ORDER BY id',
         'aliases':'SELECT author_id,name,source FROM public.api_author_alias ORDER BY id'}

def read_db(cursor):
    db={}
    for key,query in QUERIES.items():cursor.execute(query);db[key]=[dict(r) for r in cursor.fetchall()]
    return db

def plan_corrections(indexed,db,audit=None):
    audit=build_preview(indexed,db) if audit is None else audit
    authors={a['new_author_id']:a for a in db['authors']}
    groups=defaultdict(list)
    for r in audit['identities']:groups[(r['source_name'],r['term'])].append(r)
    identity_by_row={i:r for r in audit['identities'] for i in r['source_rows']}
    stored=defaultdict(list)
    for r in db['official']:stored[source_key(r['source_row'])].append(r)
    claims=defaultdict(list);strong=defaultdict(list);blocks=defaultdict(set);exceptions=[]
    for i,raw in indexed:
        matching=identity_by_row[i];aid=matching['author_id']
        saved=stored.get(source_key(raw),[])
        saved_ids={r['author_id'] for r in saved if r['author_id'] is not None}
        # Never use the stored mapping as proof, but require it to agree.
        if aid is None or saved_ids!={aid}:
            if saved_ids:
                for old in saved_ids:
                    blocks[old].add('identity_not_independently_validated')
                    exceptions.append({'record_id':old,'source_rows':[i],'issue':'identity_not_independently_validated; no profile correction'})
            continue
        claims[aid].append((i,raw))
        candidate=next((c for c in matching['candidates'] if c['author_id']==aid),None)
        exacts=[c for c in matching['candidates'] if c['exact'] or c['spacing']]
        if len(exacts)>1:blocks[aid].add('duplicate_name_author_ids')
        if (candidate and candidate['dated_history_ids'] and matching['status'] in {'matched_name_pru','matched_membership_pru'}):
            strong[aid].append({'source_row':i,'term':int(raw['Pru']),'history_ids':candidate['dated_history_ids']})
    # Include all stored claims for each person when checking internal DOB conflicts.
    for aid in list(claims):
        for r in db['official']:
            if r['author_id']==aid and r['source_row'] not in [x for _,x in claims[aid]]:
                claims[aid].append((None,r['source_row']))
    split_ids=set()
    for issue in audit['exceptions']:
        if issue['issue']=='cross_term_author_id_conflict':split_ids.update(issue['detail']['candidate_author_ids'])
    for aid in split_ids:blocks[aid].add('cross_term_author_id_conflict')
    plans=[]
    cycles=defaultdict(list)
    for c in db['cycles']:
        if c['house']==0 and c['start_date']:cycles[int(c['term'])].append(as_date(c['start_date']))
    for aid,rows in claims.items():
        dates=set()
        for i,r in rows:
            if not clean(r['TahunKehaliran']):continue
            try:born=as_date(r['TahunKehaliran'])
            except ValueError:blocks[aid].add('invalid_official_birth_date');continue
            if not cycles[int(r['Pru'])] or born>=min(cycles[int(r['Pru'])]):
                blocks[aid].add('invalid_or_unverifiable_birth_date');continue
            dates.add(born)
        if len(dates)>1:blocks[aid].add('conflicting_official_birth_dates')
        if not strong[aid]:blocks[aid].add('no_non_derived_identity_support')
        old=authors[aid]['birth_year']
        if len(dates)==1:
            new=next(iter(dates)).year
            if new!=old:
                row={'table':'api_author','record_id':aid,'name':authors[aid]['name'],
                     'field':'birth_year','old_value':old,'new_value':new,'applied':'No',
                     'reason':'Parlimen birth date; independently matched name and dated PRU history'}
                if blocks[aid]:exceptions.append(dict(row,issue='; '.join(sorted(blocks[aid]))))
                else:plans.append(dict(row,evidence=strong[aid]))
        elif blocks[aid]:exceptions.append({'record_id':aid,'name':authors[aid]['name'],'issue':'; '.join(sorted(blocks[aid]))})
    return plans,exceptions,audit

def main(argv=None):
    p=argparse.ArgumentParser(__doc__)
    p.add_argument('--source-key',help='Official S3 key; default newest development source')
    p.add_argument('--env-file',type=Path,default=Path('.env'))
    p.add_argument('--apply',action='store_true');p.add_argument('--upload-reports',action='store_true')
    args=p.parse_args(argv);env=dotenv_values(args.env_file)
    if args.env_file.name!='.env' or env.get('S3_DATAPROC_BUCKET')!=DEV_BUCKET:
        p.error('This command supports development .env only; production is disabled')
    import boto3
    source_client = boto3.client('s3', region_name=env.get('AWS_REGION') or 'ap-southeast-5')
    bucket_name = env['S3_DATAPROC_BUCKET']
    object_key = args.source_key or find_latest_official_csv(source_client, bucket_name)
    raw, source_info = read_official_csv(source_client, bucket_name, object_key)
    indexed,parse_issues=read_members(raw)
    run=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+uuid.uuid4().hex[:8]
    out=HERE/'outputs'/('birth_years_'+run);out.mkdir(parents=True)
    with psycopg2.connect(env['HANSARD_DB_URL'],connect_timeout=10) as c:
        c.set_session(readonly=True,isolation_level='REPEATABLE READ')
        with c.cursor(cursor_factory=RealDictCursor) as q:db=read_db(q)
    plans,issues,audit=plan_corrections(indexed,db)
    issues=parse_issues+issues
    def report():
        write_csv(out/'changes.csv',[{k:v for k,v in r.items() if k!='evidence'} for r in plans])
        if not plans:(out/'changes.csv').write_text('table,record_id,name,field,old_value,new_value,applied,reason\n')
        write_csv(out/'exceptions.csv',issues)
        if not issues:(out/'exceptions.csv').write_text('record_id,name,issue\n')
    report()
    summary={'environment':'development','mode':'preview_only','operation':'correct_author_birth_years',
             'input_sha256':hashlib.sha256(raw).hexdigest(),'source_input':source_info,'run_id':run,'proposed_authors':len(plans),
             'blocked_cases':len(issues),'evidence':{'corrections':plans},'no_writes':['api_author','api_author_history','api_author_history_parliament','S3']}
    (out/'summary.json').write_text(json.dumps(summary,indent=2,default=str))
    if args.apply:
        verify_official_source(source_client,source_info)
        # The same report directory is updated in place by the canonical flow.
        # No author SQL writes happen in this command.
        import sync_authors
        return sync_authors.main([
            '--changes', str(out/'changes.csv'),
            '--source-key', source_info['key'],
            '--env-file', str(args.env_file),
            '--output', str(out),
            '--apply',
        ])
    if args.upload_reports:
        import boto3
        client = source_client
        summary=upload_reports(client,DEV_BUCKET,run,raw,summary,(out/'changes.csv').read_bytes(),(out/'exceptions.csv').read_bytes())
        (out/'summary.json').write_text(json.dumps(summary,indent=2,default=str))
    print(json.dumps(summary,indent=2,default=str));print('Changes CSV:',out/'changes.csv')

if __name__=='__main__':main()
