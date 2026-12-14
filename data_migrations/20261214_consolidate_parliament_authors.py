"""Consolidate three Parliament-backed duplicate identities in DEVELOPMENT only.

Preview by default. Preserve history/speech IDs, history dates and original
speaker labels. Archive canonical CSVs and the database preimage before writes.
"""
import argparse
from collections import Counter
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
from psycopg2 import sql
from psycopg2.extras import RealDictCursor

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT/'hansards_pipelines/hansards_pipelines/seed_data/author_history_parliament'
sys.path[:0] = [str(ROOT/'hansards_pipelines'), str(MODULE)]
from import_members import read_members, read_official_csv, find_latest_official_csv, verify_official_source
from load_history import source_key
from main import write_report
from sync_authors import put_version
from update_names import official_name
from upload_reports import DEV_BUCKET, put_new_object, upload_reports

PAIRS = {21023: 2990, 21627: 3383, 21772: 3512}
NAMES = {2990: 'MUJAHID BIN YUSOF RAWA', 3383: 'M KULASEGARAN', 3512: 'ABD LATIFF BIN AHMAD'}
ORIGINAL_NAMES = {2990: 'MUJAHID BIN YUSOF RAWA', 3383: 'M. KULASEGARAN A/L V. MURUGESON',
                  3512: 'ABDUL LATIFF BIN AHMAD', 21023: 'MUJAHID BIN YUSOF',
                  21627: 'M KULA SEGARAN', 21772: 'ABD LATIFF AHMAD'}
BIRTHS = {2990: 1964, 3383: 1957, 3512: 1958}
OLD_HISTORIES = {21023: {2276, 4949}, 21627: {3443, 5327}, 21772: {3588, 5472, 7146}}
IDS = sorted(set(PAIRS) | set(PAIRS.values()))
KEYS = ['canonical/master/author.csv', 'canonical/seed/author.csv',
        'canonical/master/author_history.csv', 'canonical/seed/author_history.csv']
JSON_PATTERN = r'"(author_id|speaker|new_author_id)"\s*:\s*"?(21023|21627|21772)(\.0)?("?\s*[,}])'


def id_pattern(old):
    return r'((?:\\?")(?:author_id|speaker|new_author_id)(?:\\?")\s*:\s*(?:\\?")?)'+str(old)+r'(\.0)?((?:\\?")?\s*[,}])'



def validate_profiles(profiles):
    by_id = {int(r['new_author_id']): r for r in profiles}
    for old, keep in PAIRS.items():
        if keep not in by_id:
            raise ValueError(f'Missing retained author {keep}')
        for aid in (old, keep):
            row = by_id.get(aid)
            if row is None:
                continue
            if row['name'] not in {ORIGINAL_NAMES[aid], NAMES[keep]} or int(float(row['birth_year'])) != BIRTHS[keep]:
                raise ValueError(f'Unexpected identity for {aid}')
            if any(row[field] != by_id[keep][field] for field in ('sex', 'ethnicity')):
                raise ValueError(f'Conflicting profile attributes for {aid}')


def patch_csv(frame, key):
    result = frame.copy()
    id_col = 'new_author_id' if key.endswith('/author.csv') else 'record_id'
    if result[id_col].duplicated().any():
        raise ValueError('Duplicate canonical CSV IDs')
    if id_col == 'new_author_id':
        validate_profiles(result[result.new_author_id.astype(int).isin(IDS)].to_dict('records'))
        result = result[~result.new_author_id.astype(int).isin(PAIRS)].copy()
        for keep, name in NAMES.items():
            result.loc[result.new_author_id.astype(int).eq(keep), 'name'] = name
    else:
        for old, keep in PAIRS.items():
            mask = result.author_id.astype(int).eq(old)
            if not set(result.loc[mask, 'record_id'].astype(int)).issubset(OLD_HISTORIES[old]):
                raise ValueError('Unexpected retiring-author history in CSV')
            result.loc[mask, 'author_id'] = str(keep)
        if 'author_name' in result:
            for keep, name in NAMES.items():
                result.loc[result.author_id.astype(int).eq(keep), 'author_name'] = name
    return result


def patch_json(raw):
    value = json.loads(raw)
    double = isinstance(value, str)
    if double:
        value = json.loads(value)
    replacements = Counter()
    def walk(node):
        if isinstance(node, dict):
            for key, child in list(node.items()):
                if key in {'author_id', 'speaker', 'new_author_id'} and not isinstance(child, (dict, list, bool)):
                    matched = next((old for old in PAIRS if str(child) in {str(old), f'{old}.0'}), None)
                    if matched is not None:
                        node[key] = str(PAIRS[matched]) if isinstance(child, str) else PAIRS[matched]
                        replacements[matched] += 1
                else:
                    walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)
    walk(value)
    if not replacements:
        return raw, replacements
    result = raw
    for old, keep in PAIRS.items():
        result, count = re.subn(id_pattern(old), lambda match: match[1]+str(keep)+match[3], result)
        if count != replacements[old]:
            raise ValueError('Raw ID replacement would alter a non-reference value')
    parsed = json.loads(result)
    if double:
        parsed = json.loads(parsed)
    if parsed != value:
        raise ValueError('Raw ID replacement differs from the verified JSON transformation')
    return result, replacements


def get_state(cur):
    state = {}
    queries = {
        'authors': ('SELECT * FROM public.api_author WHERE new_author_id=ANY(%s) ORDER BY new_author_id', (IDS,)),
        'histories': ('SELECT * FROM public.api_author_history WHERE author_id=ANY(%s) ORDER BY record_id', (IDS,)),
        'official': ('SELECT * FROM public.api_author_history_parliament WHERE author_id=ANY(%s) ORDER BY id', (IDS,)),
        'aliases': ('SELECT * FROM public.api_author_alias ORDER BY id', None),
        'attendance': ('SELECT * FROM public.api_attendance WHERE author_id=ANY(%s) ORDER BY author_id', (IDS,)),
        'speech_links': ('SELECT p.speech_id,p.speaker_id FROM public.api_speech p JOIN public.api_author_history h ON h.record_id=p.speaker_id WHERE h.author_id=ANY(%s) ORDER BY p.speech_id', (IDS,)),
        'counts': ('SELECT (SELECT count(*) FROM public.api_author) AS authors,(SELECT count(*) FROM public.api_author_history) AS histories,(SELECT count(*) FROM public.api_speech) AS speeches,(SELECT count(*) FROM public.api_sitting) AS sittings', None),
    }
    for key, (query, params) in queries.items():
        cur.execute(query, params)
        state[key] = [dict(row) for row in cur.fetchall()]
    validate_profiles(state['authors'])
    for old in PAIRS:
        owned = {row['record_id'] for row in state['histories'] if row['author_id'] == old}
        if owned and owned != OLD_HISTORIES[old]:
            raise ValueError(f'Unreviewed history references for {old}')
    if any(row['author_id'] in PAIRS for row in state['official']):
        raise ValueError('Run the Parliament link correction first')
    if state['attendance'] or any(row['author_id'] in PAIRS for row in state['aliases']):
        raise ValueError('Unreviewed attendance/alias references; stop before consolidation')
    # Detect references even where older tables have no declared foreign keys.
    cur.execute("SELECT table_schema AS schema,table_name AS table,column_name AS column FROM information_schema.columns WHERE table_schema='public' AND column_name IN ('author_id','new_author_id') UNION SELECT n.nspname,t.relname,a.attname FROM pg_constraint c JOIN pg_class t ON t.oid=c.conrelid JOIN pg_namespace n ON n.oid=t.relnamespace JOIN pg_attribute a ON a.attrelid=t.oid AND a.attnum=ANY(c.conkey) WHERE c.contype='f' AND c.confrelid='public.api_author'::regclass ORDER BY 1,2,3")
    references = [dict(row) for row in cur.fetchall()]
    for ref in references:
        if (ref['schema'], ref['table'], ref['column']) in {
            ('public', 'api_author', 'new_author_id'), ('public', 'api_author_history', 'author_id')}:
            continue
        cur.execute(sql.SQL('SELECT count(*) AS n FROM {}.{} WHERE {}=ANY(%s)').format(
            sql.Identifier(ref['schema']), sql.Identifier(ref['table']), sql.Identifier(ref['column'])), (list(PAIRS),))
        if cur.fetchone()['n']:
            raise ValueError(f'Unreviewed reference in {ref["table"]}.{ref["column"]}')
    state['references'] = references
    cur.execute("SELECT sitting_id,filename,speech_data FROM public.api_sitting WHERE replace(speech_data,chr(92),'') ~ %s ORDER BY sitting_id", (JSON_PATTERN,))
    state['sittings'] = []
    for row in cur.fetchall():
        revised, counts = patch_json(row['speech_data'])
        if counts:
            state['sittings'].append(dict(row, revised=revised, replacements=dict(counts)))
    return state


def expected_aliases(state):
    desired = {(PAIRS.get(r['new_author_id'], r['new_author_id']), r['name']) for r in state['authors']}
    for r in state['official']:
        name = official_name(r['name'])
        if len(name.split()) >= 2:
            desired.add((r['author_id'], name))
    known = {(r['author_id'], r['name'].strip().lower()) for r in state['aliases']}
    return sorted((aid, name) for aid, name in desired if name != NAMES[aid] and (aid, name.strip().lower()) not in known)


def validate_source(state, indexed):
    claims = Counter(source_key(r) for _, r in indexed)
    stored = Counter(source_key(r['source_row']) for r in state['official'])
    if any(count > claims[key] for key, count in stored.items()):
        raise ValueError('Stored Parliament claims missing from current official CSV')
    for keep, name in NAMES.items():
        rows = [r for r in state['official'] if r['author_id'] == keep]
        if not rows or {r['birth_date'].year for r in rows if r['birth_date']} != {BIRTHS[keep]}:
            raise ValueError('Official birth evidence differs')
        latest = max(r['term'] for r in rows)
        if name not in {official_name(r['name']) for r in rows if r['term'] == latest}:
            raise ValueError('Selected display name absent from latest official PRU')


def describe_changes(before, frames, revised):
    changes = []
    for key in KEYS:
        if not frames[key].equals(revised[key]):
            changes.append(dict(table=key, record_id='', field='canonical_rows', old_value=len(frames[key]), new_value=len(revised[key]), applied='No'))
    for row in before['authors']:
        aid = row['new_author_id']
        if aid in PAIRS:
            changes.append(dict(table='api_author', record_id=aid, field='author_record', old_value=row, new_value=None, applied='No'))
        elif row['name'] != NAMES[aid]:
            changes.append(dict(table='api_author', record_id=aid, field='name', old_value=row['name'], new_value=NAMES[aid], applied='No'))
    for row in before['histories']:
        if row['author_id'] in PAIRS:
            changes.append(dict(table='api_author_history', record_id=row['record_id'], field='author_id', old_value=row['author_id'], new_value=PAIRS[row['author_id']], applied='No'))
    for aid, name in expected_aliases(before):
        changes.append(dict(table='api_author_alias', record_id=aid, field='name', old_value=None, new_value=name, applied='No'))
    for row in before['sittings']:
        changes.append(dict(table='api_sitting', record_id=row['sitting_id'], field='embedded_author_ids', old_value=row['replacements'], new_value={old: PAIRS[old] for old in row['replacements']}, applied='No'))
    return changes


def apply_database(cur, before):
    for aid, name in expected_aliases(before):
        cur.execute('INSERT INTO public.api_author_alias(author_id,name,source) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING', (aid, name, 'previous_author_name'))
    for old, keep in PAIRS.items():
        cur.execute('UPDATE public.api_author_history SET author_id=%s WHERE author_id=%s', (keep, old))
    for keep, name in NAMES.items():
        cur.execute('UPDATE public.api_author SET name=%s WHERE new_author_id=%s AND name IS DISTINCT FROM %s', (name, keep, name))
    if before['sittings']:
        expression = 'speech_data'
        params = []
        for old, keep in PAIRS.items():
            expression = f"regexp_replace({expression},%s,%s,'g')"
            params.extend([id_pattern(old), r'\1'+str(keep)+r'\3'])
        params.append([row['sitting_id'] for row in before['sittings']])
        cur.execute(f'UPDATE public.api_sitting SET speech_data={expression} WHERE sitting_id=ANY(%s) RETURNING sitting_id,md5(speech_data) AS digest', params)
        hashes = {r['sitting_id']: r['digest'] for r in cur.fetchall()}
        expected_hashes = {r['sitting_id']: hashlib.md5(r['revised'].encode()).hexdigest() for r in before['sittings']}
        if hashes != expected_hashes:
            raise ValueError('Server-side embedded ID update differs from verified JSON patch')
    cur.execute('DELETE FROM public.api_author WHERE new_author_id=ANY(%s)', (list(PAIRS),))
    after = get_state(cur)
    if after['sittings'] or set(r['new_author_id'] for r in after['authors']) != set(NAMES):
        raise ValueError('Duplicate identity references remain')
    for key in ('official', 'attendance', 'speech_links', 'references'):
        if before[key] != after[key]:
            raise ValueError(f'Unexpected {key} changes')
    histories = {r['record_id']: r for r in after['histories']}
    for row in before['histories']:
        expected = dict(row, author_id=PAIRS.get(row['author_id'], row['author_id']))
        got = histories[row['record_id']]
        excluded = {'updated_at'} if row['author_id'] in PAIRS else set()
        if any(got[k] != v for k, v in expected.items() if k not in excluded):
            raise ValueError('History ID, date, role or marker changed')
    if len(histories) != len(before['histories']):
        raise ValueError('History row count changed')
    for old in before['authors']:
        if old['new_author_id'] in PAIRS:
            continue
        got = next(r for r in after['authors'] if r['new_author_id'] == old['new_author_id'])
        expected = dict(old, name=NAMES[old['new_author_id']])
        excluded = {'updated_at'} if old['name'] != expected['name'] else set()
        if any(got[k] != v for k, v in expected.items() if k not in excluded):
            raise ValueError('Unexpected retained profile changes')
    aliases = {r['id']: r for r in after['aliases']}
    if any(aliases.get(r['id']) != r for r in before['aliases']) or expected_aliases(after):
        raise ValueError('Alias preservation verification failed')
    if len(after['aliases']) != len(before['aliases']) + len(expected_aliases(before)):
        raise ValueError('Unexpected alias count')
    expected_counts = dict(before['counts'][0])
    expected_counts['authors'] -= sum(r['new_author_id'] in PAIRS for r in before['authors'])
    if after['counts'] != [expected_counts]:
        raise ValueError('Unexpected global row count change')
    return dict(author_count=expected_counts['authors'], histories_preserved=len(histories),
                speech_links_preserved=len(after['speech_links']), aliases_added=len(expected_aliases(before)),
                sitting_json_records=len(before['sittings']))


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
    indexed, _ = read_members(raw)
    objects = {}; frames = {}; revised = {}
    for key in KEYS:
        obj = client.get_object(Bucket=DEV_BUCKET, Key=key)
        objects[key] = dict(body=obj['Body'].read(), etag=obj['ETag'])
        frames[key] = pd.read_csv(io.BytesIO(objects[key]['body']), dtype=str, keep_default_na=False)
        revised[key] = patch_csv(frames[key], key)
    # Assert the patches preserve the established master-to-seed transformations.
    from hansards_pipelines.seed_data.author.handle_duplicate_author import check_duplicate_ids, normalize_names, deduplicate
    from hansards_pipelines.seed_data.author_history.prepare_seed_author_history import prepare_seed_data
    master = revised[KEYS[0]].copy(); check_duplicate_ids(master)
    master['_normalized_name'] = normalize_names(master)
    generated = deduplicate(master).drop(columns='_normalized_name')
    pd.testing.assert_frame_equal(generated.reset_index(drop=True), revised[KEYS[1]].reset_index(drop=True))
    pd.testing.assert_frame_equal(prepare_seed_data(revised[KEYS[2]]).reset_index(drop=True), revised[KEYS[3]].reset_index(drop=True))
    payloads = {key: frame.to_csv(index=False).encode() for key, frame in revised.items()}
    changed = [key for key in KEYS if not frames[key].equals(revised[key])]
    with psycopg2.connect(env['HANSARD_DB_URL'], connect_timeout=10) as conn:
        conn.set_session(readonly=True, isolation_level='REPEATABLE READ')
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SET LOCAL statement_timeout='180s'")
            before = get_state(cur)
    validate_source(before, indexed)
    run = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+uuid.uuid4().hex[:8]
    out = MODULE/'outputs'/run; out.mkdir(parents=True)
    changes = describe_changes(before, frames, revised)
    summary = dict(run_id=run, operation='consolidate_parliament_authors', environment='development', mode='preview_only',
                   source_input=source, input_sha256=source['sha256'], canonical_authors=NAMES, retired_author_ids=list(PAIRS),
                   archives={}, s3_files_written=[], db_commit_verified=False,
                   histories_to_move=sum(r['author_id'] in PAIRS for r in before['histories']),
                   speech_links_preserved=len(before['speech_links']), aliases_to_add=len(expected_aliases(before)),
                   sitting_json_records=len(before['sittings']))
    write_report(out, summary, changes, [])
    try:
        if args.apply and changes:
            with psycopg2.connect(env['HANSARD_DB_URL'], connect_timeout=10) as conn:
                conn.set_session(isolation_level='REPEATABLE READ')
                with conn.cursor(cursor_factory=RealDictCursor) as cur:
                    cur.execute("SET LOCAL lock_timeout='10s'"); cur.execute("SET LOCAL statement_timeout='180s'")
                    cur.execute('LOCK TABLE public.api_author,public.api_author_history,public.api_author_history_parliament,public.api_author_alias,public.api_attendance,public.api_sitting,public.api_speech IN SHARE ROW EXCLUSIVE MODE')
                    if get_state(cur) != before:
                        raise ValueError('Database changed since preview; rerun')
                    verify_official_source(client, source)
                    stamp = run.split('-', 1)[0]
                    # Back up original values; proposed JSON copies are not
                    # needed for restoration and would double the archive.
                    backup_state = dict(before, sittings=[{k: v for k, v in row.items() if k != 'revised'} for row in before['sittings']])
                    backup = gzip.compress(json.dumps(backup_state, default=str).encode())
                    backup_key = f'canonical/master/archived/{stamp}/parliament_authors_database.json.gz'
                    put_new_object(client, Bucket=DEV_BUCKET, Key=backup_key, Body=backup, ContentType='application/gzip')
                    if client.get_object(Bucket=DEV_BUCKET, Key=backup_key)['Body'].read() != backup:
                        raise ValueError('Database backup verification failed')
                    summary['database_backup_uri'] = f's3://{DEV_BUCKET}/{backup_key}'
                    write_report(out, summary, changes, [])
                    print('Database backup verified.', flush=True)
                    for key in changed:
                        parent, filename = key.rsplit('/', 1)
                        archive = f'{parent}/archived/{stamp}/{filename}'
                        put_new_object(client, Bucket=DEV_BUCKET, Key=archive, Body=objects[key]['body'], ContentType='text/csv')
                        if client.get_object(Bucket=DEV_BUCKET, Key=archive)['Body'].read() != objects[key]['body']:
                            raise ValueError('CSV archive verification failed')
                        summary['archives'][key] = f's3://{DEV_BUCKET}/{archive}'
                    write_report(out, summary, changes, [])
                    for key in changed:
                        put_version(client, DEV_BUCKET, key, payloads[key], objects[key]['etag'])
                        summary['s3_files_written'].append(key)
                        for row in changes:
                            if row['table'] == key: row['applied'] = 'Yes'
                        write_report(out, summary, changes, [])
                    for key in KEYS:
                        expected = payloads[key] if key in changed else objects[key]['body']
                        if client.get_object(Bucket=DEV_BUCKET, Key=key)['Body'].read() != expected:
                            raise ValueError('Canonical S3 data changed before database load')
                    print('Canonical CSVs verified; applying database consolidation.', flush=True)
                    summary['application'] = apply_database(cur, before)
            summary.update(mode='applied', db_commit_verified=True)
            for row in changes: row['applied'] = 'Yes'
            write_report(out, summary, changes, [])
            summary = upload_reports(client, DEV_BUCKET, run, raw, summary,
                                     (out/'changes.csv').read_bytes(), (out/'exceptions.csv').read_bytes())
    except Exception as error:
        summary.update(mode='incomplete', error_type=type(error).__name__)
        write_report(out, summary, changes, [])
        raise
    write_report(out, summary, changes, [])
    print(json.dumps(summary, indent=2, default=str)); print('Reports:', out)
    return summary


if __name__ == '__main__':
    main()
