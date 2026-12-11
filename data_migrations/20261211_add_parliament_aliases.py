"""Add the 11 tested official Parliament aliases to development. Preview by default.

Reads an accepted test summary, validates the pinned S3 source and current dated
identity evidence, then writes aliases only. Canonical names and speech links
are never changed. Muhyiddin and Jeffrey are excluded from this batch.
"""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import uuid

import boto3
from dotenv import dotenv_values
import pandas as pd
import psycopg2

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'hansards_pipelines'),
               str(ROOT/'hansards_pipelines/hansards_pipelines/seed_data/author_history_parliament')]
from hansards_pipelines.author_matching import (
    preprocess_names_for_matching, prepare_author_name_choices, build_anchored_name_index,
    normalize_malaysian_name, _anchored_name_key,
)
from hansards_pipelines.utils.author_alias_utils import load_author_aliases
from import_members import read_official_csv, read_members, verify_official_source
from load_history import source_key
from main import snapshot, write_report
from match_authors import Matcher, PREFIXES
from update_birth_years import read_db
from psycopg2.extras import RealDictCursor
from upload_reports import DEV_BUCKET, upload_reports

HELD_IDS = {2797, 5103}


def official_name(raw):
    name = ' '.join(raw.upper().replace("'", '').replace('’', '').replace('.', ' ').split())
    prefixes = sorted(set(PREFIXES + ['UST', 'USTAZ', 'USTAZAH', 'KOMANDER']), key=len, reverse=True)
    while True:
        before = name
        for prefix in prefixes:
            if name.startswith(prefix + ' '):
                name = name[len(prefix):].strip()
                break
        if name == before:
            return name


def accepted_proposals(report):
    if (report.get('operation') != 'test_safe_official_aliases'
            or report.get('mode') != 'preview_only'
            or report.get('environment') != 'development'
            or not isinstance(report.get('source_probes_total'), int)
            or report.get('source_probes_total', 0) <= 0
            or report.get('regression_speeches') != 0
            or report.get('existing_matches_changed') != 0
            or report.get('collision_count') != 0
            or report.get('source_probes_passed') != report.get('source_probes_total')):
        raise ValueError('A completed successful alias test report is required')
    rows = report['evidence']['proposals']
    ids = {r['author_id'] for r in rows}
    if len(rows) != 11 or len(ids) != 11 or ids & HELD_IDS:
        raise ValueError('Only the approved 11-author alias batch is supported')
    return rows


def plan_aliases(proposals, db, aliases, indexed):
    authors = {r['new_author_id']: r for r in db['authors']}
    matcher = Matcher(db['authors'], db['histories'], db['areas'], db['cycles'], db['official'])
    source_rows = dict(indexed)
    stored = {}
    for row in db['official']:
        stored.setdefault(source_key(row['source_row']), set()).add(row['author_id'])
    for row in proposals:
        aid = row['author_id']
        if aid in HELD_IDS or aid not in authors or authors[aid]['name'] != row['current_name']:
            raise ValueError('Canonical identity changed or excluded author requested')
        by_term = {}
        for line in row['source_rows']:
            raw = source_rows[line]
            if official_name(raw['YbName']) != row['alias'] or stored.get(source_key(raw)) != {aid}:
                raise ValueError('Official source or stored membership differs from tested alias')
            by_term.setdefault(int(raw['Pru']), []).append(raw)
        if set(by_term) != set(row['terms']):
            raise ValueError('Official terms differ from tested proposal')
        for members in by_term.values():
            owner, _, candidates = matcher.match_person(members)
            proof = next((r for r in candidates if r['author_id'] == aid), {})
            if owner != aid or not proof.get('birth_agrees') or not proof.get('history_ids'):
                raise ValueError('Alias no longer has independent birth/dated constituency support')
    all_aliases = pd.concat([aliases, pd.DataFrame([
        dict(author_id=r['author_id'], name=r['alias'], source='parlimen') for r in proposals])], ignore_index=True)
    canonical = preprocess_names_for_matching(pd.DataFrame(db['authors']), 'name', 'name_norm')
    canonical['name_up'] = canonical['name_norm'].str.upper()
    choices = prepare_author_name_choices(canonical, all_aliases)
    index = build_anchored_name_index(choices)
    existing = {(int(r.author_id), r.name.strip().lower()) for r in aliases.itertuples()}
    plans = []
    for row in proposals:
        key = _anchored_name_key(normalize_malaysian_name(row['alias']))
        if index.get(key) != {row['author_id']}:
            raise ValueError('Alias has competing current name owners')
        if (row['author_id'], row['alias'].lower()) not in existing:
            plans.append(dict(author_id=row['author_id'], name=row['alias'], source='parlimen'))
    return plans


def read_state(conn):
    with conn.cursor(cursor_factory=RealDictCursor) as cursor:
        db = read_db(cursor)
    return db, load_author_aliases(conn)


def main(argv=None):
    parser = argparse.ArgumentParser(__doc__)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--env-file', type=Path, default=Path('.env'))
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args(argv)
    env = dotenv_values(args.env_file)
    if args.env_file.name != '.env' or env.get('S3_DATAPROC_BUCKET') != DEV_BUCKET:
        parser.error('Development .env only; production disabled')
    report = json.loads(args.report.read_text())
    proposals = accepted_proposals(report)
    client = boto3.client('s3', region_name=env.get('AWS_REGION') or 'ap-southeast-5')
    raw, source = read_official_csv(client, DEV_BUCKET, report['source_input']['key'])
    if source['sha256'] != report['input_sha256']:
        raise ValueError('Official source differs from accepted tests')
    indexed, _ = read_members(raw)
    with psycopg2.connect(env['HANSARD_DB_URL'], connect_timeout=10) as conn:
        conn.set_session(readonly=True, isolation_level='REPEATABLE READ')
        db, aliases = read_state(conn)
    expected = snapshot(db)
    plans = plan_aliases(proposals, db, aliases, indexed)
    changes = [dict(table='api_author_alias', record_id=r['author_id'], field='name',
                    old_value=None, new_value=r['name'], source='parlimen', applied='No') for r in plans]
    held = report['evidence']['held']
    run = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:8]
    out = ROOT/'hansards_pipelines/hansards_pipelines/seed_data/author_history_parliament/outputs'/run
    out.mkdir(parents=True)
    summary = dict(run_id=run, environment='development', operation='add_tested_parliament_aliases',
                   mode='preview_only', source_input=source, input_sha256=source['sha256'],
                   accepted_test_run=report['run_id'], proposed_aliases=len(plans),
                   evidence=dict(proposals=proposals, held=held),
                   no_writes=['api_author', 'api_author_alias', 'api_author_history', 'api_author_history_parliament', 'S3'])
    write_report(out, summary, changes, held)
    try:
        if args.apply:
            verify_official_source(client, source)
            with psycopg2.connect(env['HANSARD_DB_URL'], connect_timeout=10) as conn:
                with conn.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout='10s'")
                    cursor.execute("SET LOCAL statement_timeout='60s'")
                    cursor.execute('LOCK TABLE public.api_author_alias IN SHARE ROW EXCLUSIVE MODE')
                    cursor.execute('LOCK TABLE public.api_author, public.api_author_history, public.api_author_history_parliament, public.api_area, public.api_parliamentary_cycle IN SHARE MODE')
                current, current_aliases = read_state(conn)
                if snapshot(current) != expected or not current_aliases.equals(aliases):
                    raise ValueError('Identity data or aliases changed since preview; rerun')
                with conn.cursor() as cursor:
                    for row in plans:
                        cursor.execute('INSERT INTO public.api_author_alias(author_id,name,source) VALUES (%s,%s,%s)',
                                       (row['author_id'], row['name'], row['source']))
                after, after_aliases = read_state(conn)
                if snapshot(after) != expected or plan_aliases(proposals, after, after_aliases, indexed):
                    raise ValueError('Alias verification failed or unrelated identity data changed')
                old_keys = {(r.author_id, r.name): (r.source, r.updated_at) for r in aliases.itertuples()}
                saved_keys = {(r.author_id, r.name): (r.source, r.updated_at) for r in after_aliases.itertuples()}
                if any(saved_keys.get(k) != value for k, value in old_keys.items()) or len(after_aliases) != len(aliases) + len(plans):
                    raise ValueError('Existing alias rows changed unexpectedly')
            for row in changes:
                row['applied'] = 'Yes'
            summary.update(mode='applied', aliases_verified=True, total_aliases=len(after_aliases),
                           no_writes=['api_author', 'api_author_history', 'api_author_history_parliament'])
            write_report(out, summary, changes, held)
            summary = upload_reports(client, DEV_BUCKET, run, raw, summary,
                                     (out/'changes.csv').read_bytes(), (out/'exceptions.csv').read_bytes())
            write_report(out, summary, changes, held)
    except Exception as error:
        summary.update(mode='incomplete', error_type=type(error).__name__)
        write_report(out, summary, changes, held)
        raise
    print(json.dumps({k: v for k, v in summary.items() if k != 'evidence'}, indent=2))
    print('Reports:', out)
    return summary


if __name__ == '__main__':
    main()
