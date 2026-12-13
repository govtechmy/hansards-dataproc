"""Adopt five verified Parliament names in development; preview by default.

Archive master/seed CSVs and database profiles before changing names. Keep old
names as aliases and preserve every author/history ID and speech link.
"""
import argparse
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
sys.path[:0] = [str(ROOT/'hansards_pipelines'), str(ROOT/'hansards_pipelines/hansards_pipelines/seed_data/author_history_parliament')]
from hansards_pipelines.seed_data.author.handle_duplicate_author import check_duplicate_ids, normalize_names, deduplicate
from hansards_pipelines.seed_data.author_history.prepare_seed_author_history import prepare_seed_data
from hansards_pipelines.author_matching import (preprocess_names_for_matching, prepare_author_name_choices,
    build_anchored_name_index, normalize_malaysian_name, _anchored_name_key)
from import_members import find_latest_official_csv, read_official_csv, read_members, verify_official_source
from load_history import source_key
from main import write_report
from match_authors import name_key
from sync_authors import put_version
from upload_reports import DEV_BUCKET, put_new_object, upload_reports

NAMES = {
    3204: ('LIEW CHIN JIN', 'CHRISTINA LIEW CHIN JIN'),
    3613: ('ABDUL WAHAB BIN HAJI DOLAH', 'WAHAB BIN HAJI DOLLAH'),
    4907: ('RADZI JIDIN', 'MOHD RADZI BIN MD JIDIN'),
    5064: ('MUSTAPHA SAKMUD', 'MUSTAPHA @ MOHD YUNUS BIN SAKMUD'),
    5103: ('JEFFREY G. KITINGAN', 'GAPARI BIN KATINGAN @ GEOFFREY KITINGAN'),
}
KEYS = ['canonical/master/author.csv', 'canonical/seed/author.csv',
        'canonical/master/author_history.csv', 'canonical/seed/author_history.csv']


def patch_csv(frame, key):
    if key not in KEYS: raise ValueError('Unexpected CSV key')
    result = frame.copy()
    id_col = 'new_author_id' if key.endswith('/author.csv') else 'record_id'
    if result[id_col].astype(int).duplicated().any(): raise ValueError('Duplicate CSV IDs')
    if id_col == 'new_author_id':
        for aid, (old, new) in NAMES.items():
            mask = result.new_author_id.astype(int) == aid
            if mask.sum() != 1 or result.loc[mask, 'name'].iloc[0] not in {old, new}:
                raise ValueError(f'Unexpected CSV identity for {aid}')
            result.loc[mask, 'name'] = new
    elif 'author_name' in result:
        for aid, (old, new) in NAMES.items():
            mask = result.author_id.astype(int) == aid
            if not result.loc[mask, 'author_name'].isin([old, new]).all():
                raise ValueError(f'Unexpected history helper name for {aid}')
            result.loc[mask, 'author_name'] = new
    return result


def missing_aliases(state):
    existing = {(r['author_id'], r['name'].strip().lower()) for r in state['aliases']}
    return [dict(author_id=aid, name=old, source='previous_author_name')
            for aid, (old, _) in NAMES.items() if (aid, old.lower()) not in existing]


def validate_state(state, claims):
    profiles = {r['new_author_id']: r for r in state['authors']}
    for aid, (old, new) in NAMES.items():
        if aid not in profiles or profiles[aid]['name'] not in {old, new}:
            raise ValueError(f'Unexpected database identity for {aid}')
        evidence = [r for r in state['official'] if r['author_id'] == aid]
        if not evidence or any(source_key(r['source_row']) not in claims or name_key(r['name']) != name_key(new)
                               or r['birth_date'] is None or r['birth_date'].year != profiles[aid]['birth_year'] for r in evidence):
            raise ValueError(f'Official S3 evidence disagrees for {aid}')
    projected = pd.DataFrame(state['authors'])
    for aid, (_, new) in NAMES.items(): projected.loc[projected.new_author_id == aid, 'name'] = new
    projected = preprocess_names_for_matching(projected, 'name', 'name_norm')
    projected['name_up'] = projected.name_norm.str.upper()
    aliases = pd.DataFrame(state['aliases'] + missing_aliases(state))
    owners = build_anchored_name_index(prepare_author_name_choices(projected, aliases))
    for aid, names in NAMES.items():
        for name in names:
            if owners.get(_anchored_name_key(normalize_malaysian_name(name))) != {aid}:
                raise ValueError(f'Competing canonical/alias owner for {aid}')


def get_state(cur):
    state = {}
    for label, query, params in [
        ('authors', 'SELECT * FROM public.api_author ORDER BY new_author_id', None),
        ('aliases', 'SELECT * FROM public.api_author_alias ORDER BY id', None),
        ('histories', 'SELECT * FROM public.api_author_history ORDER BY record_id', None),
        ('official', 'SELECT * FROM public.api_author_history_parliament WHERE author_id=ANY(%s) ORDER BY id', (list(NAMES),)),
        ('speech_links', 'SELECT p.speech_id,p.speaker_id FROM public.api_speech p JOIN public.api_author_history h ON h.record_id=p.speaker_id WHERE h.author_id=ANY(%s) ORDER BY p.speech_id', (list(NAMES),)),
    ]:
        cur.execute(query, params)
        state[label] = [dict(r) for r in cur.fetchall()]
    return state


def verify_database(before, after):
    if [r['new_author_id'] for r in before['authors']] != [r['new_author_id'] for r in after['authors']]:
        raise ValueError('Author IDs changed')
    for old, new in zip(before['authors'], after['authors']):
        aid = old['new_author_id']
        expected = dict(old)
        if aid in NAMES: expected['name'] = NAMES[aid][1]
        ignored = {'updated_at'} if old['name'] != expected['name'] else set()
        if {k:v for k,v in new.items() if k not in ignored} != {k:v for k,v in expected.items() if k not in ignored}:
            raise ValueError('Unintended author profile change')
        if ignored and new['updated_at'] <= old['updated_at']:
            raise ValueError('Name update did not advance updated_at')
    for key in ['histories', 'official', 'speech_links']:
        if before[key] != after[key]: raise ValueError(f'Unexpected {key} change')
    aliases = {r['id']:r for r in after['aliases']}
    if any(aliases.get(r['id']) != r for r in before['aliases']): raise ValueError('Existing alias changed')
    if missing_aliases(after) or len(after['aliases']) != len(before['aliases']) + len(missing_aliases(before)):
        raise ValueError('Previous-name alias preservation failed')


def csv_changes(before, after, key):
    id_col = 'new_author_id' if key.endswith('/author.csv') else 'record_id'
    if list(before[id_col]) != list(after[id_col]) or list(before.columns) != list(after.columns):
        raise ValueError('CSV IDs, order or schema changed')
    return [dict(table=key, record_id=old[id_col], field=field, old_value=old[field], new_value=new[field], applied='No')
            for old, new in zip(before.to_dict('records'), after.to_dict('records'))
            for field in before.columns if old[field] != new[field]]


def main(argv=None):
    parser = argparse.ArgumentParser(__doc__)
    parser.add_argument('--env-file', type=Path, default=Path('.env'))
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args(argv)
    env = dotenv_values(args.env_file)
    if args.env_file.name != '.env' or env.get('S3_DATAPROC_BUCKET') != DEV_BUCKET:
        parser.error('Development .env only; production disabled')
    client = boto3.client('s3', region_name=env.get('AWS_REGION') or 'ap-southeast-5')
    raw, source = read_official_csv(client, DEV_BUCKET, find_latest_official_csv(client, DEV_BUCKET))
    indexed, _ = read_members(raw)
    claims = {source_key(row) for _, row in indexed}
    objects = {}; frames = {}; revised = {}
    for key in KEYS:
        obj = client.get_object(Bucket=DEV_BUCKET, Key=key); body = obj['Body'].read()
        objects[key] = dict(body=body, etag=obj['ETag'])
        frames[key] = pd.read_csv(io.BytesIO(body), dtype=str, keep_default_na=False)
        revised[key] = patch_csv(frames[key], key)
    master = revised[KEYS[0]].copy(); check_duplicate_ids(master)
    master['_normalized_name'] = normalize_names(master)
    seed = deduplicate(master).drop(columns='_normalized_name')
    pd.testing.assert_frame_equal(seed.reset_index(drop=True), revised[KEYS[1]].reset_index(drop=True))
    pd.testing.assert_frame_equal(prepare_seed_data(revised[KEYS[2]]).reset_index(drop=True), revised[KEYS[3]].reset_index(drop=True))
    # Preserve byte-identical files when no cell changed, including reruns.
    changed_keys = [key for key in KEYS if not frames[key].equals(revised[key])]
    payloads = {key: revised[key].to_csv(index=False).encode() if key in changed_keys else objects[key]['body'] for key in KEYS}
    with psycopg2.connect(env['HANSARD_DB_URL'], connect_timeout=10) as conn:
        conn.set_session(readonly=True, isolation_level='REPEATABLE READ')
        with conn.cursor(cursor_factory=RealDictCursor) as cur: before = get_state(cur)
    validate_state(before, claims)
    for key in KEYS[:2]:
        for aid in NAMES:
            row = revised[key].loc[revised[key].new_author_id.astype(int) == aid].iloc[0]
            db = next(r for r in before['authors'] if r['new_author_id'] == aid)
            if int(float(row.birth_year)) != db['birth_year'] or row.ethnicity != db['ethnicity'] or row.sex != db['sex']:
                raise ValueError('S3/DB profile attributes disagree')
    changes = [r for key in KEYS for r in csv_changes(frames[key], revised[key], key)]
    changes += [dict(table='api_author', record_id=r['new_author_id'], field='name', old_value=r['name'], new_value=NAMES[r['new_author_id']][1], applied='No')
                for r in before['authors'] if r['new_author_id'] in NAMES and r['name'] != NAMES[r['new_author_id']][1]]
    changes += [dict(table='api_author_alias', record_id=r['author_id'], field='name', old_value=None, new_value=r['name'], source=r['source'], applied='No') for r in missing_aliases(before)]
    run = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:8]
    out = ROOT/'hansards_pipelines/hansards_pipelines/seed_data/author_history_parliament/outputs'/run
    summary = dict(run_id=run, environment='development', operation='adopt_parliament_names', mode='preview_only',
                   source_input=source, input_sha256=source['sha256'], proposed_changes=len(changes),
                   evidence=dict(names={aid:dict(previous=old, official=new) for aid,(old,new) in NAMES.items()}),
                   archives={}, s3_files_written=[], db_commit_verified=False)
    out.mkdir(parents=True); write_report(out, summary, changes, [])
    try:
        if args.apply and changes:
            verify_official_source(client, source)
            for key in KEYS:
                if client.head_object(Bucket=DEV_BUCKET, Key=key)['ETag'] != objects[key]['etag']:
                    raise ValueError('Canonical CSV changed since preview')
            with psycopg2.connect(env['HANSARD_DB_URL'], connect_timeout=10) as conn:
                conn.set_session(isolation_level='REPEATABLE READ')
                with conn.cursor(cursor_factory=RealDictCursor) as cur:
                    cur.execute("SET LOCAL lock_timeout='10s'"); cur.execute("SET LOCAL statement_timeout='90s'")
                    cur.execute('LOCK TABLE public.api_author,public.api_author_alias,public.api_author_history,public.api_author_history_parliament,public.api_speech IN SHARE ROW EXCLUSIVE MODE')
                    if get_state(cur) != before: raise ValueError('Database changed since preview')
                    stamp = run.split('-', 1)[0]
                    backup = gzip.compress(json.dumps(before, default=str).encode())
                    backup_key = f'canonical/master/archived/{stamp}/parliament_names_database.json.gz'
                    put_new_object(client, Bucket=DEV_BUCKET, Key=backup_key, Body=backup, ContentType='application/gzip')
                    if client.get_object(Bucket=DEV_BUCKET, Key=backup_key)['Body'].read() != backup: raise ValueError('DB backup verification failed')
                    summary['database_backup_uri'] = f's3://{DEV_BUCKET}/{backup_key}'
                    for key in changed_keys:
                        parent, filename = key.rsplit('/', 1); archived = f'{parent}/archived/{stamp}/{filename}'
                        put_new_object(client, Bucket=DEV_BUCKET, Key=archived, Body=objects[key]['body'], ContentType='text/csv')
                        if client.get_object(Bucket=DEV_BUCKET, Key=archived)['Body'].read() != objects[key]['body']: raise ValueError('CSV archive verification failed')
                        summary['archives'][key] = f's3://{DEV_BUCKET}/{archived}'
                    write_report(out, summary, changes, [])
                    for key in changed_keys:
                        put_version(client, DEV_BUCKET, key, payloads[key], objects[key]['etag'])
                        summary['s3_files_written'].append(key)
                        for row in changes:
                            if row['table'] == key: row['applied'] = 'Yes'
                        write_report(out, summary, changes, [])
                    saved = client.get_object(Bucket=DEV_BUCKET, Key=KEYS[1])['Body'].read()
                    if saved != payloads[KEYS[1]]: raise ValueError('S3 seed changed before DB load')
                    seed_rows = pd.read_csv(io.BytesIO(saved), dtype=str, keep_default_na=False)
                    for row in missing_aliases(before):
                        cur.execute('INSERT INTO public.api_author_alias(author_id,name,source) VALUES (%s,%s,%s)', (row['author_id'], row['name'], row['source']))
                    for aid in NAMES:
                        new = seed_rows.loc[seed_rows.new_author_id.astype(int) == aid, 'name'].iloc[0]
                        cur.execute('UPDATE public.api_author SET name=%s WHERE new_author_id=%s AND name IS DISTINCT FROM %s', (new, aid, new))
                    after = get_state(cur)
                    verify_database(before, after)
            summary.update(mode='applied', db_commit_verified=True, total_aliases=len(after['aliases']),
                           author_ids_preserved=True, histories_preserved=len(after['histories']),
                           speech_links_preserved=len(after['speech_links']), previous_names_preserved=True)
            for row in changes: row['applied'] = 'Yes'
            write_report(out, summary, changes, [])
            summary = upload_reports(client, DEV_BUCKET, run, raw, summary, (out/'changes.csv').read_bytes(), (out/'exceptions.csv').read_bytes())
            write_report(out, summary, changes, [])
    except Exception as error:
        summary.update(mode='incomplete', error_type=type(error).__name__)
        write_report(out, summary, changes, [])
        raise
    print(json.dumps(summary, indent=2, default=str)); print('Reports:', out)
    return summary


if __name__ == '__main__': main()
