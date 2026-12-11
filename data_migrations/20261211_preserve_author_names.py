"""Preserve four verified current names as aliases before adopting official names.

Development only; preview by default. Does not rename authors or touch S3 master/
seed data. Reports use the Parliament development source/report prefix.
"""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import uuid

import boto3
from dotenv import dotenv_values
import psycopg2
from psycopg2.extras import RealDictCursor

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'hansards_pipelines'),
               str(ROOT/'hansards_pipelines/hansards_pipelines/seed_data/author_history_parliament')]
from import_members import find_latest_official_csv, read_official_csv, verify_official_source
from main import write_report
from upload_reports import DEV_BUCKET, upload_reports

NAMES = {
    3204: ('LIEW CHIN JIN', 'CHRISTINA LIEW CHIN JIN'),
    3613: ('ABDUL WAHAB BIN HAJI DOLAH', 'WAHAB BIN HAJI DOLLAH'),
    4907: ('RADZI JIDIN', 'MOHD RADZI BIN MD JIDIN'),
    5064: ('MUSTAPHA SAKMUD', 'MUSTAPHA @ MOHD YUNUS BIN SAKMUD'),
}


def plan_aliases(authors, aliases):
    by_id = {r['new_author_id']: r for r in authors}
    existing = {(r['author_id'], r['name'].strip().lower()) for r in aliases}
    plans = []
    for aid, (old, official) in NAMES.items():
        if aid not in by_id or by_id[aid]['name'] not in (old, official):
            raise ValueError(f'Unexpected canonical identity for author {aid}')
        if (aid, old.lower()) not in existing:
            plans.append(dict(author_id=aid, name=old, source='previous_author_name'))
    return plans


def read_state(conn):
    with conn.cursor(cursor_factory=RealDictCursor) as cursor:
        cursor.execute('SELECT new_author_id,name FROM public.api_author WHERE new_author_id=ANY(%s) ORDER BY new_author_id', (list(NAMES),))
        authors = [dict(r) for r in cursor.fetchall()]
        cursor.execute('SELECT author_id,name,source FROM public.api_author_alias WHERE author_id=ANY(%s) ORDER BY id', (list(NAMES),))
        aliases = [dict(r) for r in cursor.fetchall()]
    return authors, aliases


def main(argv=None):
    parser = argparse.ArgumentParser(__doc__)
    parser.add_argument('--env-file', type=Path, default=Path('.env'))
    parser.add_argument('--source-key')
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args(argv)
    env = dotenv_values(args.env_file)
    if args.env_file.name != '.env' or env.get('S3_DATAPROC_BUCKET') != DEV_BUCKET:
        parser.error('Development .env only; production disabled')
    client = boto3.client('s3', region_name=env.get('AWS_REGION') or 'ap-southeast-5')
    key = args.source_key or find_latest_official_csv(client, DEV_BUCKET)
    raw, source = read_official_csv(client, DEV_BUCKET, key)
    with psycopg2.connect(env['HANSARD_DB_URL'], connect_timeout=10) as conn:
        conn.set_session(readonly=True)
        authors, aliases = read_state(conn)
    plans = plan_aliases(authors, aliases)
    changes = [dict(table='api_author_alias', record_id=r['author_id'], field='name',
                    old_value=None, new_value=r['name'], source=r['source'], applied='No') for r in plans]
    run = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:8]
    out = ROOT/'hansards_pipelines/hansards_pipelines/seed_data/author_history_parliament/outputs'/run
    out.mkdir(parents=True)
    summary = dict(run_id=run, environment='development', operation='preserve_author_names',
                   mode='preview_only', source_input=source, input_sha256=source['sha256'],
                   proposed_aliases=len(plans), evidence=dict(aliases=plans),
                   no_writes=['api_author', 'api_author_history', 'api_author_history_parliament', 'api_author_alias', 'S3'])
    write_report(out, summary, changes, [])
    try:
        if args.apply:
            verify_official_source(client, source)
            with psycopg2.connect(env['HANSARD_DB_URL'], connect_timeout=10) as conn:
                with conn.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout='10s'")
                    cursor.execute("SET LOCAL statement_timeout='30s'")
                    cursor.execute('LOCK TABLE public.api_author_alias IN SHARE ROW EXCLUSIVE MODE')
                    cursor.execute('SELECT new_author_id FROM public.api_author WHERE new_author_id=ANY(%s) FOR SHARE', (list(NAMES),))
                current_authors, current_aliases = read_state(conn)
                if current_authors != authors or current_aliases != aliases:
                    raise ValueError('Authors or aliases changed since preview; rerun')
                with conn.cursor() as cursor:
                    for row in plans:
                        cursor.execute('INSERT INTO public.api_author_alias(author_id,name,source) VALUES (%s,%s,%s)',
                                       (row['author_id'], row['name'], row['source']))
                after_authors, after_aliases = read_state(conn)
                if after_authors != authors or plan_aliases(after_authors, after_aliases):
                    raise ValueError('Alias preservation verification failed')
            for row in changes:
                row['applied'] = 'Yes'
            summary.update(mode='applied', aliases_verified=True,
                           no_writes=['api_author', 'api_author_history', 'api_author_history_parliament'])
            write_report(out, summary, changes, [])
            summary = upload_reports(client, DEV_BUCKET, run, raw, summary,
                                     (out/'changes.csv').read_bytes(), (out/'exceptions.csv').read_bytes())
            write_report(out, summary, changes, [])
    except Exception as error:
        summary.update(mode='incomplete', error_type=type(error).__name__)
        write_report(out, summary, changes, [])
        raise
    print(json.dumps(summary, indent=2))
    print('Reports:', out)
    return summary


if __name__ == '__main__':
    main()
