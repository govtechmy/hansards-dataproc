"""Correct three retained Parliament identity links in development.

Preview by default. Only updates api_author_history_parliament.author_id; does
not consolidate authors, rename profiles, alter dated history or relink speeches.
"""
import argparse
from collections import Counter, defaultdict
from copy import deepcopy
from datetime import datetime, timezone
import gzip
from pathlib import Path
import sys
import uuid

import boto3
from dotenv import dotenv_values
import psycopg2
from psycopg2.extras import RealDictCursor

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT/'hansards_pipelines/hansards_pipelines/seed_data/author_history_parliament'
sys.path[:0] = [str(ROOT/'hansards_pipelines'), str(MODULE)]
from import_members import find_latest_official_csv, read_official_csv, read_members, verify_official_source
from load_history import source_key
from main import write_report
from match_authors import Matcher, name_key
from update_birth_years import QUERIES, read_db
from upload_reports import DEV_BUCKET, put_new_object
import json

# Old ID, target ID, expected original source-row counts by PRU.
SOURCE_NAMES = {21627: 'M KULASEGARAN', 21772: 'ABD LATIFF AHMAD', 21023: 'MUJAHID YUSOF'}

CORRECTIONS = ((21627, 3383, {13: 3, 14: 3, 15: 3}),
               (21772, 3512, {14: 1}), (21023, 2990, {13: 2, 14: 2}))


def plan_links(db, indexed):
    """Require current source content and independent dated identity evidence."""
    claims = Counter(source_key(row) for _, row in indexed)
    matcher = Matcher(deepcopy(db['authors']), db['histories'], db['areas'], db['cycles'], db['official'], db['aliases'])
    changes = []
    for old, target, expected in CORRECTIONS:
        def is_claim(row):
            return name_key(row['source_row']['YbName']).replace(' ', '') == SOURCE_NAMES[old].replace(' ', '')
        if any(not is_claim(row) for row in db['official'] if row['author_id'] == old):
            raise ValueError(f'Unexpected original source identity for {old}')
        # The target may already own unrelated valid source spellings. Leave
        # those claims untouched, including on an identical rerun.
        rows = [row for row in db['official'] if row['author_id'] in (old, target) and is_claim(row)]
        if Counter(row['term'] for row in rows) != Counter(expected):
            raise ValueError(f'Unexpected source-row counts for {old}/{target}')
        occurrences = Counter(source_key(row['source_row']) for row in rows)
        if any(count > claims[key] for key, count in occurrences.items()):
            raise ValueError('Stored claim is missing from the current official S3 CSV')
        grouped = defaultdict(list)
        for row in rows:
            grouped[row['term']].append(row)
        for term, group in grouped.items():
            aid, status, candidates = matcher.match_person([row['source_row'] for row in group])
            evidence = next((c for c in candidates if c['author_id'] == target), None)
            if aid != target or not evidence or not all((evidence['birth_agrees'], evidence['history_ids'], evidence['dated_history_ids'], evidence['temporal_valid'])):
                raise ValueError(f'Independent identity validation failed for {target}, PRU {term}: {status}')
            for row in group:
                if row['author_id'] == old:
                    changes.append(dict(table='api_author_history_parliament', record_id=row['id'],
                                        field='author_id', old_value=old, new_value=target, term=term, applied='No'))
    return sorted(changes, key=lambda row: row['record_id'])


def snapshot(db):
    return json.dumps(db, sort_keys=True, default=str)


def main(argv=None):
    parser = argparse.ArgumentParser(__doc__)
    parser.add_argument('--env-file', type=Path, default=Path('.env'))
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args(argv)
    env = dotenv_values(args.env_file)
    if args.env_file.resolve() != (ROOT/'.env').resolve() or env.get('S3_DATAPROC_BUCKET') != DEV_BUCKET:
        parser.error('Development .env only; production disabled')
    client = boto3.client('s3', region_name=env.get('AWS_REGION') or 'ap-southeast-5')
    raw, source = read_official_csv(client, DEV_BUCKET, find_latest_official_csv(client, DEV_BUCKET))
    indexed, issues = read_members(raw)
    if issues:
        raise ValueError('Official source parsing requires review')
    with psycopg2.connect(env['HANSARD_DB_URL'], connect_timeout=10) as conn:
        conn.set_session(readonly=True, isolation_level='REPEATABLE READ')
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            before = read_db(cur)
    changes = plan_links(before, indexed)
    run = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+uuid.uuid4().hex[:8]
    out = MODULE/'outputs'/run
    out.mkdir(parents=True)
    summary = dict(run_id=run, operation='correct_parliament_links', environment='development',
                   mode='preview_only', source_input=source, proposed_link_changes=len(changes))
    write_report(out, summary, changes, [])
    if args.apply and changes:
        try:
            with psycopg2.connect(env['HANSARD_DB_URL'], connect_timeout=10) as conn:
                conn.set_session(isolation_level='REPEATABLE READ')
                with conn.cursor(cursor_factory=RealDictCursor) as cur:
                    cur.execute("SET LOCAL lock_timeout='10s'")
                    cur.execute("SET LOCAL statement_timeout='90s'")
                    cur.execute('LOCK TABLE public.api_author, public.api_author_alias, public.api_author_history, public.api_author_history_parliament, public.api_area, public.api_parliamentary_cycle IN SHARE ROW EXCLUSIVE MODE')
                    current = read_db(cur)
                    if snapshot(current) != snapshot(before):
                        raise ValueError('Reference data changed since preview; rerun')
                    verify_official_source(client, source)
                    backup = gzip.compress(snapshot(before).encode())
                    key = f'canonical/master/author_history_parliament/archived/{run}/database.json.gz'
                    put_new_object(client, Bucket=DEV_BUCKET, Key=key, Body=backup, ContentType='application/gzip')
                    if client.get_object(Bucket=DEV_BUCKET, Key=key)['Body'].read() != backup:
                        raise ValueError('Database backup verification failed')
                    summary['database_backup_uri'] = f's3://{DEV_BUCKET}/{key}'
                    for change in changes:
                        cur.execute('UPDATE public.api_author_history_parliament SET author_id=%s WHERE id=%s AND author_id=%s',
                                    (change['new_value'], change['record_id'], change['old_value']))
                        if cur.rowcount != 1:
                            raise ValueError('Unexpected Parliament link update count')
                    after = read_db(cur)
                    if plan_links(after, indexed):
                        raise ValueError('Identical rerun still proposes link changes')
                    expected = json.loads(snapshot(before))
                    updates = {row['record_id']: row['new_value'] for row in changes}
                    for row in expected['official']:
                        if row['id'] in updates:
                            row['author_id'] = updates[row['id']]
                    actual = json.loads(snapshot(after))
                    # Only changed rows may receive new timestamps.
                    for rows in (expected['official'], actual['official']):
                        for row in rows:
                            if row['id'] in updates:
                                row.pop('updated_at', None)
                    if expected != actual:
                        raise ValueError('Unexpected reference data change')
            summary['mode'] = 'applied'
            for row in changes:
                row['applied'] = 'Yes'
        except Exception:
            summary['mode'] = 'incomplete'
            write_report(out, summary, changes, [])
            raise
    write_report(out, summary, changes, [])
    print(json.dumps(summary, indent=2))
    print('Reports:', out)
    return summary


if __name__ == '__main__':
    main()
