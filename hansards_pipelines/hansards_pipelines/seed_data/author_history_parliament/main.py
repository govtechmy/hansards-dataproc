"""Run the complete Parliament author flow. Preview by default; development only."""
import argparse
from collections import Counter
from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path
import uuid

import boto3
from dotenv import dotenv_values
import psycopg2
from psycopg2.extras import RealDictCursor

from import_members import (build_preview, find_latest_official_csv, read_members,
                            read_official_csv, verify_official_source, write_csv)
from load_history import FIELDS, apply_history, describe_changes, record_key
from sync_authors import plan_author_sync, apply_author_sync
from update_birth_years import plan_corrections, read_db
from update_names import plan_names
from upload_reports import DEV_BUCKET, upload_reports

HERE = Path(__file__).resolve().parent


def projected_database(db, rows):
    """Model the official-table load so preview needs no prior ingestion."""
    projected = deepcopy(db)
    official = {record_key(r): r for r in projected['official']}
    for i, row in enumerate(rows, 1):
        official[record_key(row)] = dict(
            {field: row[field] for field in FIELDS},
            id=row['existing_id'] if row['existing_id'] is not None else -i)
    projected['official'] = list(official.values())
    return projected


def snapshot(db):
    # Matching caches are not database fields.
    return json.dumps({k: [{f: v for f, v in row.items() if not f.startswith('_')}
                          for row in rows] for k, rows in db.items()},
                      sort_keys=True, default=str)


def write_report(out, summary, changes, issues):
    write_csv(out/'changes.csv', changes)
    if not changes:
        (out/'changes.csv').write_text('table,record_id,field,old_value,new_value,applied\n')
    write_csv(out/'exceptions.csv', issues)
    if not issues:
        (out/'exceptions.csv').write_text('record_id,issue\n')
    content = json.dumps(summary, indent=2, default=str)
    (out/'summary.json').write_text(content)


def main(argv=None):
    parser = argparse.ArgumentParser(__doc__)
    parser.add_argument('--env-file', type=Path, default=Path('.env'))
    parser.add_argument('--source-key', help='Default: newest official CSV in development S3')
    parser.add_argument('--output', type=Path, help='New local report directory')
    parser.add_argument('--apply', action='store_true', help='Apply to development only')
    parser.add_argument('--upload-reports', action='store_true', help='Also upload preview reports; apply always uploads')
    args = parser.parse_args(argv)
    env = dotenv_values(args.env_file)
    if args.env_file.name != '.env' or env.get('S3_DATAPROC_BUCKET') != DEV_BUCKET:
        parser.error('Development .env only; production disabled')

    client = boto3.client('s3', region_name=env.get('AWS_REGION') or 'ap-southeast-5')
    key = args.source_key or find_latest_official_csv(client, DEV_BUCKET)
    raw, source = read_official_csv(client, DEV_BUCKET, key)
    indexed, parse_issues = read_members(raw)
    run = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:8]
    out = args.output or HERE/'outputs'/run
    out.mkdir(parents=True, exist_ok=False)
    summary = {'run_id': run, 'operation': 'sync_parliament_authors',
               'environment': 'development', 'mode': 'planning',
               'source_input': source, 'input_sha256': source['sha256'],
               'stage': 'planning', 'no_writes': ['api_author', 'api_author_history',
                                                'api_author_history_parliament', 'api_author_alias', 'S3']}
    changes, issues = [], list(parse_issues)
    try:
        with psycopg2.connect(env['HANSARD_DB_URL'], connect_timeout=10) as conn:
            conn.set_session(readonly=True, isolation_level='REPEATABLE READ')
            with conn.cursor(cursor_factory=RealDictCursor) as cursor:
                db = read_db(cursor)
        expected = snapshot(db)
        history = build_preview(indexed, db)
        corrections, birth_issues, _ = plan_corrections(
            indexed, projected_database(db, history['rows']), audit=history)
        name_changes, name_issues = plan_names(indexed, projected_database(db, history['rows']), audit=history)
        corrections += name_changes
        for issue in history['exceptions']:
            if issue['issue'] == 'birth_year_conflict':
                issue['detail']['action'] = 'Checked by author correction rules; see changes.csv'
        issues += history['exceptions'] + birth_issues + name_issues
        # Mapping discrepancies must remain visible even when the stored ID is retained.
        issues += [dict(r, issue='stored_mapping_discrepancy') for r in history['mapping_audit']]
        author_plan = plan_author_sync(client, env, corrections)
        official_changes = describe_changes(history['rows'])
        changes = official_changes + author_plan['reports']
        summary.update(mode='preview_only', stage='planned', input_rows=len(indexed),
                       official_records=dict(Counter(r['action'] for r in history['rows'])),
                       matched_source_rows=sum(r['author_id'] is not None for r in history['rows']),
                       unresolved_source_rows=sum(r['author_id'] is None for r in history['rows']),
                       proposed_authors=len({int(r['record_id']) for r in corrections}),
                       proposed_name_changes=sum(r['old_value']!=r['new_value'] for r in name_changes),
                       proposed_aliases=len(author_plan.get('aliases',[])),
                       proposed_birth_year_changes=sum(r['field']=='birth_year' for r in corrections),
                       blocked_cases=len(issues))
        summary['evidence'] = {'identities': history['identities'], 'corrections': corrections,
                               'new_author_candidates': history['new_authors']}
        write_report(out, summary, changes, issues)
        if args.apply:
            verify_official_source(client, source)
            summary['stage'] = 'loading_parliament_history'
            write_report(out, summary, changes, issues)
            with psycopg2.connect(env['HANSARD_DB_URL'], connect_timeout=10) as conn:
                with conn.cursor(cursor_factory=RealDictCursor) as cursor:
                    cursor.execute("SET LOCAL lock_timeout='10s'")
                    cursor.execute('LOCK TABLE public.api_author, public.api_author_history, '
                                   'public.api_area, public.api_parliamentary_cycle, public.api_author_alias IN SHARE MODE')
                    if snapshot(read_db(cursor)) != expected:
                        raise ValueError('Identity data changed since planning; rerun')
                application = apply_history(conn, history['rows'], db['official'])
            # Context manager has committed before rows are marked applied.
            for row in official_changes:
                row['applied'] = 'Yes'
            summary.update(mode='partially_applied', stage='syncing_authors', application=application,
                           no_writes=['api_author', 'api_author_history', 'S3'])
            write_report(out, summary, changes, issues)
            verify_official_source(client, source)
            verification = apply_author_sync(client, env, author_plan, run)
            for row in author_plan['reports']:
                row['applied'] = 'Yes'
            for row in corrections:
                row['applied'] = 'Yes'
            summary.update(mode='applied', stage='uploading_reports', **verification,
                           no_writes=['api_author_history'])
            write_report(out, summary, changes, issues)
        if args.apply or args.upload_reports:
            summary = upload_reports(client, DEV_BUCKET, run, raw, dict(summary, stage='complete'),
                                     (out/'changes.csv').read_bytes(), (out/'exceptions.csv').read_bytes())
        summary['stage'] = 'complete'
        write_report(out, summary, changes, issues)
    except Exception as error:
        summary.update(mode='incomplete', failed_stage=summary['stage'], error_type=type(error).__name__)
        # S3/DB writes can be separate commits. Do not claim a failed run was rolled back.
        summary.pop('no_writes', None)
        write_report(out, summary, changes, issues)
        print('Incomplete run; inspect:', out/'summary.json')
        raise
    print(json.dumps(summary, indent=2, default=str))
    print('Reports:', out)
    return summary


if __name__ == '__main__':
    main()
