"""Correct nine verified Jeffrey speech links in development; preview by default.

Preserves speech IDs, text and all unrelated links. Backs up the database
preimage before atomically updating speech/history links, matching sitting JSON
IDs and the official-name alias. Does not rename or merge either author.
"""
import argparse
from collections import Counter, defaultdict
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
from hansards_pipelines.author_matching import (preprocess_names_for_matching, prepare_author_name_choices,
                                                build_anchored_name_index, normalize_malaysian_name, _anchored_name_key)
from import_members import read_official_csv, find_latest_official_csv, read_members, verify_official_source
from load_history import source_key
from main import write_report
from match_authors import name_key
from upload_reports import DEV_BUCKET, put_new_object, upload_reports

SITTING = 26753
DAY = '2022-12-19'
AUTHOR = 5103
OLD_AUTHOR = 3978
HISTORY = 2132
OLD_HISTORY = 1880
INDICES = {1149, 1154, 1165, 1167, 1170, 1172, 1174, 1210, 1212}
LABEL = 'Datuk Seri Panglima Gapari bin Katingan @ Geofrey Kitingan [Keningau]'
ALIAS = 'GAPARI BIN KATINGAN @ GEOFFREY KITINGAN'
TABULATED = 'tabulated/dewanrakyat/19122022/result.csv'


def text_key(value):
    return ' '.join(str(value).split())


def decode(raw):
    value = json.loads(raw)
    double = isinstance(value, str)
    return (json.loads(value) if double else value), double


def leaves(value):
    if isinstance(value, dict):
        if 'speech' in value and 'index' in value:
            yield value
        else:
            for child in value.values(): yield from leaves(child)
    elif isinstance(value, list):
        for child in value: yield from leaves(child)


def plan_targets(sitting, speeches, source_rows):
    if sitting['filename'] != 'dr_2022-12-19' or str(sitting['date'])[:10] != DAY:
        raise ValueError('Unexpected sitting identity')
    value, double = decode(sitting['speech_data'])
    matched = [row for row in leaves(value) if row.get('author') == LABEL]
    if len(matched) != 9 or {int(row['index']) for row in matched} != INDICES:
        raise ValueError('Speaker labels or indices differ from verified nine rows')
    json_rows = {int(row['index']): row for row in matched}
    by_index = defaultdict(list)
    for row in speeches: by_index[int(row['index'])].append(row)
    targets = []
    for index in sorted(INDICES):
        if len(by_index[index]) != 1: raise ValueError('Missing or duplicate speech index')
        row = by_index[index][0]; leaf = json_rows[index]
        if row['speaker_id'] not in {OLD_HISTORY, HISTORY} or leaf.get('author_id') not in {OLD_AUTHOR, AUTHOR, str(OLD_AUTHOR), str(AUTHOR)}:
            raise ValueError('Unexpected current owner requires separate review')
        if row['speech'] != leaf['speech']: raise ValueError('Speech text disagrees with sitting JSON')
        targets.append(row)
    source = [row for row in source_rows if str(row.get('author', '')).strip() == LABEL]
    if len(source) != 9 or Counter(text_key(r['speech']) for r in source) != Counter(text_key(r['speech']) for r in targets):
        raise ValueError('Original S3 CSV does not confirm the same nine speech passages')
    replacements = 0
    for leaf in matched:
        if str(leaf['author_id']) == str(OLD_AUTHOR):
            leaf['author_id'] = str(AUTHOR) if isinstance(leaf['author_id'], str) else AUTHOR
            replacements += 1
    if replacements:
        revised = json.dumps(value, ensure_ascii=False)
        if double: revised = json.dumps(revised, ensure_ascii=False)
    else:
        revised = sitting['speech_data']
    return targets, revised, replacements


def get_state(cur):
    state = {}
    cur.execute('SELECT new_author_id,name,birth_year FROM public.api_author ORDER BY new_author_id')
    state['all_authors'] = [dict(r) for r in cur.fetchall()]
    cur.execute('SELECT * FROM public.api_author WHERE new_author_id=ANY(%s) ORDER BY new_author_id', ([AUTHOR, OLD_AUTHOR],))
    state['profiles'] = [dict(r) for r in cur.fetchall()]
    profiles = {row['new_author_id']: row for row in state['profiles']}
    if (set(profiles) != {AUTHOR, OLD_AUTHOR} or profiles[OLD_AUTHOR]['name'] != 'ANYI NGAU'
            or name_key(profiles[AUTHOR]['name']) not in {name_key('JEFFREY G. KITINGAN'), name_key(ALIAS)}
            or profiles[AUTHOR]['birth_year'] != 1947):
        raise ValueError('Unexpected Jeffrey or Anyi identity')
    cur.execute('SELECT h.*,ar.name AS area_name FROM public.api_author_history h LEFT JOIN public.api_area ar ON ar.id=h.area_id WHERE h.author_id=ANY(%s) ORDER BY h.record_id', ([AUTHOR, OLD_AUTHOR],))
    state['histories'] = [dict(r) for r in cur.fetchall()]
    eligible = [h for h in state['histories'] if h['author_id'] == AUTHOR and h['area_name'] == 'P.180 Keningau'
                and h.get('exec_posts') not in {'derived_years_mentioned', 'unverified_derived_years_mentioned'}
                and h['start_date'] and str(h['start_date']) <= DAY and (not h['end_date'] or str(h['end_date']) >= DAY)]
    old = next((h for h in state['histories'] if h['record_id'] == OLD_HISTORY), None)
    if [h['record_id'] for h in eligible] != [HISTORY] or not old or old['author_id'] != OLD_AUTHOR:
        raise ValueError('Expected dated Keningau/Baram histories changed')
    cur.execute('SELECT * FROM public.api_author_history_parliament WHERE author_id=%s ORDER BY id', (AUTHOR,))
    state['official'] = [dict(r) for r in cur.fetchall()]
    if not any(r['term'] == 15 and r['constituency_name'].strip().upper() == 'KENINGAU'
               and name_key(r['name']) == name_key(ALIAS) and str(r['birth_date']) == '1947-10-22' for r in state['official']):
        raise ValueError('Official Parliament evidence no longer agrees')
    cur.execute('SELECT * FROM public.api_parliamentary_cycle WHERE house=0 AND term=15 AND start_date<=%s AND end_date>=%s ORDER BY cycle_id', (DAY, DAY))
    state['cycles'] = [dict(r) for r in cur.fetchall()]
    if not state['cycles']: raise ValueError('Sitting date is not supported by PRU 15')
    cur.execute('SELECT * FROM public.api_author_alias ORDER BY id')
    state['aliases'] = [dict(r) for r in cur.fetchall()]
    cur.execute('SELECT * FROM public.api_sitting WHERE sitting_id=%s', (SITTING,))
    row = cur.fetchone()
    if row is None: raise ValueError('Sitting is missing')
    state['sitting'] = dict(row)
    cur.execute('SELECT * FROM public.api_speech WHERE sitting_id=%s ORDER BY speech_id', (SITTING,))
    state['speeches'] = [dict(r) for r in cur.fetchall()]
    return state


def has_alias(state):
    return any(r['author_id'] == AUTHOR and r['name'].strip().lower() == ALIAS.lower() for r in state['aliases'])


def validate_alias_owners(state):
    authors = preprocess_names_for_matching(pd.DataFrame(state['all_authors']), 'name', 'name_norm')
    authors['name_up'] = authors.name_norm.str.upper()
    aliases = pd.DataFrame(state['aliases'] + [dict(author_id=AUTHOR, name=ALIAS)])
    choices = prepare_author_name_choices(authors, aliases)
    owners = build_anchored_name_index(choices).get(_anchored_name_key(normalize_malaysian_name(ALIAS)))
    if owners != {AUTHOR}: raise ValueError('Official alias has competing name owners')


def verify_after(before, after, targets, revised):
    for field in ['all_authors', 'profiles', 'histories', 'official', 'cycles']:
        if before[field] != after[field]: raise ValueError('Unrelated identity or history data changed')
    wanted = {r['speech_id'] for r in targets}
    old_rows = {r['speech_id']: r for r in before['speeches']}
    new_rows = {r['speech_id']: r for r in after['speeches']}
    if old_rows.keys() != new_rows.keys(): raise ValueError('Speech IDs changed')
    for sid, row in old_rows.items():
        expected = dict(row)
        if sid in wanted: expected['speaker_id'] = HISTORY
        got = new_rows[sid]
        ignored = {'updated_at'} if sid in wanted else set()
        if any(got[k] != v for k, v in expected.items() if k not in ignored):
            raise ValueError('Unexpected speech field change')
    if after['sitting']['speech_data'] != revised: raise ValueError('Sitting JSON verification failed')
    for key, value in before['sitting'].items():
        if key not in {'speech_data', 'updated_at'} and after['sitting'][key] != value:
            raise ValueError('Unrelated sitting metadata changed')
    old_aliases = {r['id']: r for r in before['aliases']}
    new_aliases = {r['id']: r for r in after['aliases']}
    if any(new_aliases.get(aid) != row for aid, row in old_aliases.items()) or not has_alias(after):
        raise ValueError('Alias verification failed')
    if len(after['aliases']) != len(before['aliases']) + int(not has_alias(before)):
        raise ValueError('Unintended alias additions')


def main(argv=None):
    parser = argparse.ArgumentParser(__doc__)
    parser.add_argument('--env-file', type=Path, default=Path('.env'))
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args(argv)
    env = dotenv_values(args.env_file)
    if args.env_file.name != '.env' or env.get('S3_DATAPROC_BUCKET') != DEV_BUCKET:
        parser.error('Development .env only; production disabled')
    client = boto3.client('s3', region_name=env.get('AWS_REGION') or 'ap-southeast-5')
    official_key = find_latest_official_csv(client, DEV_BUCKET)
    raw_official, official = read_official_csv(client, DEV_BUCKET, official_key)
    obj = client.get_object(Bucket=DEV_BUCKET, Key=TABULATED); raw_tabulated = obj['Body'].read()
    tabulated = dict(bucket=DEV_BUCKET, key=TABULATED, etag=obj['ETag'], sha256=hashlib.sha256(raw_tabulated).hexdigest())
    source_rows = pd.read_csv(io.BytesIO(raw_tabulated), keep_default_na=False).to_dict('records')
    official_rows, _ = read_members(raw_official)
    claims = {source_key(r) for _, r in official_rows}
    with psycopg2.connect(env['HANSARD_DB_URL'], connect_timeout=10) as conn:
        conn.set_session(readonly=True, isolation_level='REPEATABLE READ')
        with conn.cursor(cursor_factory=RealDictCursor) as cur: before = get_state(cur)
    if any(source_key(r['source_row']) not in claims for r in before['official']):
        raise ValueError('Stored Parliament claims are absent from current official S3 input')
    validate_alias_owners(before)
    targets, revised, replacements = plan_targets(before['sitting'], before['speeches'], source_rows)
    changes = [dict(table='api_speech', record_id=r['speech_id'], field='speaker_id', old_value=r['speaker_id'], new_value=HISTORY, applied='No') for r in targets if r['speaker_id'] != HISTORY]
    if replacements: changes.append(dict(table='api_sitting', record_id=SITTING, field='embedded_author_id', old_value=OLD_AUTHOR, new_value=AUTHOR, references=replacements, applied='No'))
    if not has_alias(before): changes.append(dict(table='api_author_alias', record_id=AUTHOR, field='name', old_value=None, new_value=ALIAS, source='parlimen', applied='No'))
    run = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:8]
    out = ROOT/'hansards_pipelines/hansards_pipelines/seed_data/author_history_parliament/outputs'/run
    out.mkdir(parents=True)
    summary = dict(mode='preview_only', operation='correct_jeffrey_links', environment='development', run_id=run,
                   source_input=official, input_sha256=official['sha256'], speech_source=tabulated,
                   target_author_id=AUTHOR, target_history_id=HISTORY, speech_rows_to_update=sum(r['speaker_id'] != HISTORY for r in targets),
                   json_references_to_update=replacements, alias_to_insert=not has_alias(before), db_commit_verified=False,
                   evidence=dict(targets=[dict(speech_id=r['speech_id'], index=r['index'], label=LABEL, normalized_text_sha256=hashlib.sha256(text_key(r['speech']).encode()).hexdigest()) for r in targets]))
    write_report(out, summary, changes, [])
    try:
        if args.apply:
            verify_official_source(client, official); verify_official_source(client, tabulated)
            with psycopg2.connect(env['HANSARD_DB_URL'], connect_timeout=10) as conn:
                conn.set_session(isolation_level='REPEATABLE READ')
                with conn.cursor(cursor_factory=RealDictCursor) as cur:
                    cur.execute("SET LOCAL lock_timeout='10s'"); cur.execute("SET LOCAL statement_timeout='90s'")
                    cur.execute('LOCK TABLE public.api_author,public.api_author_history,public.api_author_alias,public.api_author_history_parliament,public.api_area,public.api_parliamentary_cycle,public.api_speech,public.api_sitting IN SHARE ROW EXCLUSIVE MODE')
                    current = get_state(cur)
                    if current != before: raise ValueError('Database changed since preview; rerun')
                    backup = gzip.compress(json.dumps(before, default=str).encode())
                    backup_key = f'canonical/master/archived/{run.split("-", 1)[0]}/jeffrey_links_database.json.gz'
                    put_new_object(client, Bucket=DEV_BUCKET, Key=backup_key, Body=backup, ContentType='application/gzip')
                    if client.get_object(Bucket=DEV_BUCKET, Key=backup_key)['Body'].read() != backup:
                        raise ValueError('Database preimage backup verification failed')
                    summary['database_backup_uri'] = f's3://{DEV_BUCKET}/{backup_key}'
                    write_report(out, summary, changes, [])
                    if not has_alias(before):
                        cur.execute('INSERT INTO public.api_author_alias(author_id,name,source) VALUES (%s,%s,%s)', (AUTHOR, ALIAS, 'parlimen'))
                    for row in targets:
                        if row['speaker_id'] == HISTORY: continue
                        cur.execute('UPDATE public.api_speech SET speaker_id=%s WHERE speech_id=%s AND sitting_id=%s AND speaker_id=%s', (HISTORY, row['speech_id'], SITTING, OLD_HISTORY))
                        if cur.rowcount != 1: raise ValueError('Speech link changed during apply')
                    if replacements:
                        cur.execute('UPDATE public.api_sitting SET speech_data=%s WHERE sitting_id=%s AND speech_data=%s', (revised, SITTING, before['sitting']['speech_data']))
                        if cur.rowcount != 1: raise ValueError('Sitting JSON changed during apply')
                    after = get_state(cur)
                    verify_after(before, after, targets, revised)
                    _, _, remaining = plan_targets(after['sitting'], after['speeches'], source_rows)
                    if remaining or any(r['speaker_id'] != HISTORY for r in after['speeches'] if int(r['index']) in INDICES):
                        raise ValueError('Identical rerun would still require corrections')
            summary.update(mode='applied', db_commit_verified=True, total_aliases=len(after['aliases']),
                           speech_ids_and_text_preserved=True, unrelated_sitting_rows_preserved=len(before['speeches']) - len(targets),
                           canonical_names_unchanged=True, identical_rerun_verified=True)
            for row in changes: row['applied'] = 'Yes'
            write_report(out, summary, changes, [])
            summary = upload_reports(client, DEV_BUCKET, run, raw_official, summary,
                                     (out/'changes.csv').read_bytes(), (out/'exceptions.csv').read_bytes())
            write_report(out, summary, changes, [])
    except Exception as error:
        summary.update(mode='incomplete', error_type=type(error).__name__)
        write_report(out, summary, changes, [])
        raise
    print(json.dumps(summary, indent=2, default=str)); print('Reports:', out)
    return summary


if __name__ == '__main__': main()
