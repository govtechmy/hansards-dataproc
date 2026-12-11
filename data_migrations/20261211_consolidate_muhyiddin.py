"""Development-only consolidation: keep 2797 as MAHIADDIN BIN MD YASIN; retire 21414.

Preview by default. Archives all affected canonical CSVs and the DB preimage
before writes. Preserves both previous names as aliases, history 3230, speech
IDs/history links, and original speaker labels. Jeffrey is outside this migration.
"""
import argparse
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
from dotenv import dotenv_values
import pandas as pd
import psycopg2
from psycopg2.extras import RealDictCursor

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'hansards_pipelines'), str(ROOT/'hansards_pipelines/hansards_pipelines/seed_data/author_history_parliament')]
from hansards_pipelines.seed_data.author.handle_duplicate_author import check_duplicate_ids, normalize_names, deduplicate
from hansards_pipelines.seed_data.author_history.prepare_seed_author_history import prepare_seed_data
from import_members import read_official_csv, find_latest_official_csv, verify_official_source, read_members
from load_history import source_key as source_row_key
from main import write_report
from match_authors import name_key
from sync_authors import put_version
from upload_reports import DEV_BUCKET, put_new_object, upload_reports

OLD = 21414
KEEP = 2797
NAME = 'MAHIADDIN BIN MD YASIN'
PREVIOUS_NAMES = ['TAN SRI MUHYIDDIN BIN MOHD. YASSIN', 'MAHIADDIN MD YASSIN']
KEYS = ['canonical/master/author.csv', 'canonical/seed/author.csv',
        'canonical/master/author_history.csv', 'canonical/seed/author_history.csv']


def validate_profile(row, old=False):
    if row is None:
        if old: return
        raise ValueError('Retained author is missing')
    allowed = {PREVIOUS_NAMES[1]} if old else {PREVIOUS_NAMES[0], NAME}
    if row['name'] not in allowed or int(float(row['birth_year'])) != 1947 or row['sex'] != 'm' or row['ethnicity'] != 'bumiputera':
        raise ValueError('Unexpected Muhyiddin identity or attributes')


def patch_csv(frame, key):
    result = frame.copy()
    id_col = 'new_author_id' if key.endswith('/author.csv') else 'record_id'
    if result[id_col].duplicated().any(): raise ValueError('Duplicate canonical CSV IDs')
    if key.endswith('/author.csv'):
        for aid, old in [(OLD, True), (KEEP, False)]:
            found = result[result.new_author_id.astype(int) == aid]
            validate_profile(found.iloc[0].to_dict() if len(found) else None, old)
        result = result[result.new_author_id.astype(int) != OLD].copy()
        result.loc[result.new_author_id.astype(int) == KEEP, 'name'] = NAME
    else:
        old_rows = result.author_id.astype(int) == OLD
        if not set(result.loc[old_rows, 'record_id'].astype(int)).issubset({3230}):
            raise ValueError('Unexpected secondary-author history')
        target = result.record_id.astype(int) == 3230
        if target.sum() != 1 or not result.loc[target, 'author_id'].astype(int).isin([OLD, KEEP]).all():
            raise ValueError('History 3230 missing or owned by another person')
        result.loc[old_rows, 'author_id'] = str(KEEP)
        if 'author_name' in result:
            result.loc[result.author_id.astype(int) == KEEP, 'author_name'] = NAME
    return result


def patch_json(raw):
    value = json.loads(raw)
    double = isinstance(value, str)
    if double: value = json.loads(value)
    count = 0
    def walk(node):
        nonlocal count
        if isinstance(node, dict):
            for key, child in list(node.items()):
                if key in {'author_id', 'speaker', 'new_author_id'} and str(child) in {'21414', '21414.0'}:
                    label = str(node.get('author', '')).upper()
                    if not re.search(r'\b(?:MAHIADDIN|MUHYIDDIN)\b.*\bYAS{1,2}IN\b', label) or 'PAGOH' not in label:
                        raise ValueError('Old embedded ID has an unsupported speaker label')
                    node[key] = str(KEEP) if isinstance(child, str) else KEEP
                    count += 1
                else: walk(child)
        elif isinstance(node, list):
            for child in node: walk(child)
    walk(value)
    if not count: return raw, 0
    result = json.dumps(value, ensure_ascii=False)
    return (json.dumps(result, ensure_ascii=False) if double else result), count


def get_state(cur):
    state = {}
    for table, label in [('api_author', 'author_count'), ('api_author_history', 'history_count')]:
        cur.execute('SELECT count(*) AS n FROM public.' + table)
        state[label] = cur.fetchone()['n']
    cur.execute('SELECT * FROM public.api_author WHERE new_author_id=ANY(%s) ORDER BY new_author_id', ([OLD, KEEP],))
    state['authors'] = [dict(r) for r in cur.fetchall()]
    profiles = {r['new_author_id']: r for r in state['authors']}
    validate_profile(profiles.get(OLD), True); validate_profile(profiles.get(KEEP))
    cur.execute('SELECT * FROM public.api_author_history WHERE author_id=ANY(%s) ORDER BY record_id', ([OLD, KEEP],))
    state['histories'] = [dict(r) for r in cur.fetchall()]
    if not {r['record_id'] for r in state['histories'] if r['author_id'] == OLD}.issubset({3230}):
        raise ValueError('Unreviewed history belongs to secondary ID')
    row = next((r for r in state['histories'] if r['record_id'] == 3230), None)
    if not row or row['exec_posts'] != 'derived_years_mentioned' or str(row['start_date']) != '2023-01-01' or str(row['end_date']) != '2026-12-31':
        raise ValueError('Unexpected history 3230 dates or marker')
    if profiles.get(OLD) is None and any(r['author_id'] == OLD for r in state['histories']):
        raise ValueError('Orphaned history requires separate investigation')
    cur.execute('SELECT * FROM public.api_author_alias ORDER BY id')
    state['aliases'] = [dict(r) for r in cur.fetchall()]
    cur.execute('SELECT * FROM public.api_author_history_parliament WHERE author_id=ANY(%s) ORDER BY id', ([OLD, KEEP],))
    state['official'] = [dict(r) for r in cur.fetchall()]
    if (len(state['official']) != 3 or {r['term'] for r in state['official']} != {13, 14, 15}
            or any(r['author_id'] != KEEP or r['constituency_name'].strip().upper() != 'PAGOH'
                   or name_key(r['name']) != name_key(NAME) or str(r['birth_date']) != '1947-05-15' for r in state['official'])):
        raise ValueError('Official Parliament identity support differs from tested records')
    cur.execute('SELECT * FROM public.api_attendance WHERE author_id=%s', (OLD,))
    state['attendance'] = [dict(r) for r in cur.fetchall()]
    if state['attendance'] or any(r['author_id'] == OLD for r in state['aliases']):
        raise ValueError('Unreviewed attendance or alias references to secondary ID')
    cur.execute("SELECT sitting_id,filename,speech_data FROM public.api_sitting WHERE speech_data LIKE '%21414%' ORDER BY sitting_id")
    state['sittings'] = []
    for row in cur:
        revised, count = patch_json(row['speech_data'])
        if count: state['sittings'].append(dict(row, revised=revised, replacements=count))
    cur.execute('SELECT p.speech_id,p.speaker_id FROM public.api_speech p JOIN public.api_author_history h ON h.record_id=p.speaker_id WHERE h.author_id=ANY(%s) ORDER BY p.speech_id', ([OLD, KEEP],))
    state['speech_links'] = [dict(r) for r in cur.fetchall()]
    return state


def apply_database(cur, before, seed_row):
    old = next((r for r in before['authors'] if r['new_author_id'] == OLD), None)
    keep = next(r for r in before['authors'] if r['new_author_id'] == KEEP)
    if (seed_row['name'] != NAME or int(float(seed_row['birth_year'])) != keep['birth_year']
            or seed_row['sex'] != keep['sex'] or seed_row['ethnicity'] != keep['ethnicity']):
        raise ValueError('Verified seed would change unrelated profile fields')
    for name in PREVIOUS_NAMES:
        cur.execute('INSERT INTO public.api_author_alias(author_id,name,source) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING', (KEEP, name, 'previous_author_name'))
    # Load the renamed canonical value from the verified S3 seed in the same
    # transaction as consolidation, so no half-renamed competing IDs are visible.
    cur.execute('UPDATE public.api_author SET name=%s WHERE new_author_id=%s AND name IS DISTINCT FROM %s', (seed_row['name'], KEEP, seed_row['name']))
    cur.execute('UPDATE public.api_author_history SET author_id=%s WHERE record_id=3230 AND author_id=%s', (KEEP, OLD))
    for row in before['sittings']:
        cur.execute('UPDATE public.api_sitting SET speech_data=%s WHERE sitting_id=%s AND speech_data=%s', (row['revised'], row['sitting_id'], row['speech_data']))
        if cur.rowcount != 1: raise ValueError('Sitting changed since preview')
    cur.execute('DELETE FROM public.api_author WHERE new_author_id=%s', (OLD,))
    after = get_state(cur)
    if after['sittings'] or any(r['new_author_id'] == OLD for r in after['authors']):
        raise ValueError('Secondary author or JSON ID remains')
    current = next(r for r in after['authors'] if r['new_author_id'] == KEEP)
    if any(current[k] != v for k, v in keep.items() if k not in {'name', 'updated_at'}) or current['name'] != NAME:
        raise ValueError('Unintended canonical profile change')
    by_history = {r['record_id']: r for r in after['histories']}
    for row in before['histories']:
        got = by_history[row['record_id']]
        if got['author_id'] != KEEP or any(got[k] != v for k, v in row.items() if k not in {'author_id', 'updated_at'}):
            raise ValueError('History dates, IDs or markers changed')
        if row['author_id'] == KEEP and got['updated_at'] != row['updated_at']:
            raise ValueError('Unchanged history timestamp changed')
    if after['speech_links'] != before['speech_links'] or after['official'] != before['official']:
        raise ValueError('Speech/history links or official records changed')
    old_aliases = {r['id']: r for r in before['aliases']}
    new_aliases = {r['id']: r for r in after['aliases']}
    if any(new_aliases.get(aid) != row for aid, row in old_aliases.items()):
        raise ValueError('Existing alias changed')
    if not all(any(r['author_id'] == KEEP and r['name'].strip().lower() == name.lower() for r in after['aliases']) for name in PREVIOUS_NAMES):
        raise ValueError('Previous names were not preserved')
    for row in before['sittings']:
        cur.execute('SELECT speech_data FROM public.api_sitting WHERE sitting_id=%s', (row['sitting_id'],))
        if cur.fetchone()['speech_data'] != row['revised']: raise ValueError('JSON write verification failed')
    if after['author_count'] != before['author_count'] - int(old is not None) or after['history_count'] != before['history_count']:
        raise ValueError('Unexpected table row counts')
    return dict(canonical_author_id=KEEP, canonical_name=NAME, retired_author_id=OLD,
                history_id_preserved=3230, speech_links_preserved=len(after['speech_links']),
                sitting_json_records=len(before['sittings']), embedded_ids_changed=sum(r['replacements'] for r in before['sittings']),
                total_aliases=len(after['aliases']), author_count=after['author_count'], history_count=after['history_count'])


def describe_csv_changes(original, revised, key):
    id_col = 'new_author_id' if key.endswith('/author.csv') else 'record_id'
    after = revised.set_index(id_col)
    changes = []
    for row in original.to_dict('records'):
        rid = row[id_col]
        if rid not in after.index:
            changes.append(dict(table=key, record_id=rid, field='author_record', old_value=row, new_value=None, applied='No'))
        else:
            for field in original.columns:
                if field == id_col: continue
                if row[field] != after.loc[rid, field]:
                    changes.append(dict(table=key, record_id=rid, field=field, old_value=row[field], new_value=after.loc[rid, field], applied='No'))
    return changes


def main(argv=None):
    parser = argparse.ArgumentParser(__doc__)
    parser.add_argument('--env-file', type=Path, default=Path('.env'))
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args(argv)
    env = dotenv_values(args.env_file)
    if args.env_file.name != '.env' or env.get('S3_DATAPROC_BUCKET') != DEV_BUCKET:
        parser.error('Development .env only; production disabled')
    client = boto3.client('s3', region_name=env.get('AWS_REGION') or 'ap-southeast-5')
    source_key = find_latest_official_csv(client, DEV_BUCKET)
    raw_source, source = read_official_csv(client, DEV_BUCKET, source_key)
    run = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:8]
    out = ROOT/'hansards_pipelines/hansards_pipelines/seed_data/author_history_parliament/outputs'/run
    out.mkdir(parents=True)
    objects = {}; frames = {}; revised = {}
    for key in KEYS:
        obj = client.get_object(Bucket=DEV_BUCKET, Key=key); body = obj['Body'].read()
        objects[key] = dict(body=body, etag=obj['ETag'])
        frames[key] = pd.read_csv(io.BytesIO(body), dtype=str, keep_default_na=False)
        revised[key] = patch_csv(frames[key], key)
    master = revised[KEYS[0]].copy(); check_duplicate_ids(master)
    master['_normalized_name'] = normalize_names(master)
    author_seed = deduplicate(master).drop(columns='_normalized_name')
    pd.testing.assert_frame_equal(author_seed.reset_index(drop=True), revised[KEYS[1]].reset_index(drop=True))
    revised[KEYS[1]] = author_seed
    history_seed = prepare_seed_data(revised[KEYS[2]])
    pd.testing.assert_frame_equal(history_seed.reset_index(drop=True), revised[KEYS[3]].reset_index(drop=True))
    revised[KEYS[3]] = history_seed
    payloads = {key: frame.to_csv(index=False).encode() for key, frame in revised.items()}
    changed_keys = [key for key in KEYS if payloads[key] != objects[key]['body']]
    with psycopg2.connect(env['HANSARD_DB_URL'], connect_timeout=10) as conn:
        conn.set_session(readonly=True, isolation_level='REPEATABLE READ')
        with conn.cursor(cursor_factory=RealDictCursor) as cur: before = get_state(cur)
    indexed, _ = read_members(raw_source)
    source_claims = {source_row_key(row) for _, row in indexed}
    if any(source_row_key(row['source_row']) not in source_claims for row in before['official']):
        raise ValueError('Verified Parliament claims are missing from the selected S3 source')
    changes = [row for key in KEYS for row in describe_csv_changes(frames[key], revised[key], key)]
    profile = next(r for r in before['authors'] if r['new_author_id'] == KEEP)
    if profile['name'] != NAME: changes.append(dict(table='api_author', record_id=KEEP, field='name', old_value=profile['name'], new_value=NAME, applied='No'))
    if any(r['new_author_id'] == OLD for r in before['authors']): changes.append(dict(table='api_author', record_id=OLD, field='author_record', old_value=next(r for r in before['authors'] if r['new_author_id'] == OLD), new_value=None, applied='No'))
    if any(r['author_id'] == OLD for r in before['histories']): changes.append(dict(table='api_author_history', record_id=3230, field='author_id', old_value=OLD, new_value=KEEP, applied='No'))
    for name in PREVIOUS_NAMES:
        if not any(r['author_id'] == KEEP and r['name'].strip().lower() == name.lower() for r in before['aliases']):
            changes.append(dict(table='api_author_alias', record_id=KEEP, field='name', old_value=None, new_value=name, applied='No'))
    for row in before['sittings']:
        changes.append(dict(table='api_sitting', record_id=row['sitting_id'], field='embedded_author_id', old_value=OLD, new_value=KEEP, references=row['replacements'], applied='No'))
    summary = dict(mode='preview_only', operation='consolidate_muhyiddin', environment='development', run_id=run,
                   source_input=source, input_sha256=source['sha256'], canonical_author_id=KEEP, canonical_name=NAME,
                   speech_links=len(before['speech_links']), archives={}, s3_files_written=[], db_commit_verified=False)
    write_report(out, summary, changes, [])
    try:
        if args.apply:
            verify_official_source(client, source)
            with psycopg2.connect(env['HANSARD_DB_URL'], connect_timeout=10) as conn:
                conn.set_session(isolation_level='REPEATABLE READ')
                with conn.cursor(cursor_factory=RealDictCursor) as cur:
                    cur.execute("SET LOCAL lock_timeout='10s'"); cur.execute("SET LOCAL statement_timeout='90s'")
                    cur.execute('LOCK TABLE public.api_author,public.api_author_history,public.api_author_history_parliament,public.api_author_alias,public.api_attendance,public.api_sitting,public.api_speech IN SHARE ROW EXCLUSIVE MODE')
                    current = get_state(cur)
                    if current != before: raise ValueError('Database changed since preview; rerun')
                    stamp = run.split('-', 1)[0]
                    backup = gzip.compress(json.dumps(before, default=str).encode())
                    backup_key = f'canonical/master/archived/{stamp}/muhyiddin_database.json.gz'
                    put_new_object(client, Bucket=DEV_BUCKET, Key=backup_key, Body=backup, ContentType='application/gzip')
                    if client.get_object(Bucket=DEV_BUCKET, Key=backup_key)['Body'].read() != backup: raise ValueError('DB backup verification failed')
                    summary['database_backup_uri'] = f's3://{DEV_BUCKET}/{backup_key}'
                    for key in changed_keys:
                        parent, filename = key.rsplit('/', 1); archive = f'{parent}/archived/{stamp}/{filename}'
                        put_new_object(client, Bucket=DEV_BUCKET, Key=archive, Body=objects[key]['body'], ContentType='text/csv')
                        if client.get_object(Bucket=DEV_BUCKET, Key=archive)['Body'].read() != objects[key]['body']: raise ValueError('CSV archive verification failed')
                        summary['archives'][key] = f's3://{DEV_BUCKET}/{archive}'
                    write_report(out, summary, changes, [])
                    # Every archive and the DB preimage are verified before replacing any active CSV.
                    for key in changed_keys:
                        put_version(client, DEV_BUCKET, key, payloads[key], objects[key]['etag'])
                        summary['s3_files_written'].append(key)
                        for row in changes:
                            if row['table'] == key: row['applied'] = 'Yes'
                        write_report(out, summary, changes, [])
                    saved = client.get_object(Bucket=DEV_BUCKET, Key=KEYS[1])['Body'].read()
                    if saved != payloads[KEYS[1]]: raise ValueError('Seed changed before DB load')
                    seed_row = pd.read_csv(io.BytesIO(saved), dtype=str, keep_default_na=False)
                    seed_row = seed_row[seed_row.new_author_id.astype(int) == KEEP].iloc[0].to_dict()
                    summary['application'] = apply_database(cur, before, seed_row)
            summary.update(mode='applied', db_commit_verified=True)
            for row in changes: row['applied'] = 'Yes'
            write_report(out, summary, changes, [])
            summary = upload_reports(client, DEV_BUCKET, run, raw_source, summary,
                                     (out/'changes.csv').read_bytes(), (out/'exceptions.csv').read_bytes())
            write_report(out, summary, changes, [])
    except Exception as error:
        summary.update(mode='incomplete', error_type=type(error).__name__)
        write_report(out, summary, changes, [])
        raise
    print(json.dumps(summary, indent=2, default=str)); print('Reports:', out)
    return summary


if __name__ == '__main__': main()
