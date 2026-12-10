"""Plan one stored record per source row. No database writes or apply mode."""
from collections import Counter
import json
from match_authors import clean

FIELDS=('author_id','name','birth_date','term','area_id','constituency_name','role','source_row','source_occurrence')

def source_key(payload):
    return json.dumps(payload,sort_keys=True,ensure_ascii=False,separators=(',',':'))

def record_key(row):
    return source_key(row['source_row']),row['source_occurrence']

def prepare_history(rows,existing):
    occurrences=Counter();plan=[];issues=[]
    existing_map={record_key(r):r for r in existing};present=set()
    for incoming in rows:
        row=dict(incoming)
        content=source_key(row['source_row']);occurrences[content]+=1
        row['source_occurrence']=occurrences[content]
        key=record_key(row);present.add(key);old=existing_map.get(key)
        if old:
            # A later ambiguous matching pass must not erase a resolved mapping.
            for field in ['author_id','area_id']:
                if row[field] is None:row[field]=old[field]
                elif old[field] is not None and row[field]!=old[field]:
                    issues.append({'source_rows':row['source_rows'],'issue':'existing_mapping_conflict',
                                   'existing_id':old['id'],'field':field,'current':old[field],'candidate':row[field]})
                    row[field]=old[field]
        changes={f:{'current':old[f],'proposed':row[f]} for f in FIELDS
                 if old and (source_key(old[f])!=source_key(row[f]) if f=='source_row' else clean(old[f])!=clean(row[f]))}
        row.update(action='insert' if old is None else 'update' if changes else 'unchanged',
                   existing_id=old['id'] if old else None,changes=changes)
        plan.append(row)
    for key,row in existing_map.items():
        if key not in present:
            issues.append({'issue':'existing_record_absent_from_input','existing_id':row['id'],
                           'author_id':row['author_id'],'detail':'Retain; changed source content is a new claim, not an inferred replacement.'})
    return plan,issues


def apply_history(conn, rows, expected_existing, *, schema='public', table='api_author_history_parliament'):
    """Apply only official source rows in the caller's transaction.

    Lock and verify the preview snapshot before writing. Caller commits only
    after verification succeeds; exceptions must roll back the transaction.
    The schema/table arguments support isolated integration tests, not CLI routing.
    """
    from psycopg2 import sql
    from psycopg2.extras import Json, RealDictCursor
    target=sql.Identifier(schema,table)
    def snapshot(records):
        return {record_key(r):(r['id'],tuple(source_key(r[f]) if f=='source_row' else clean(r[f]) for f in FIELDS)) for r in records}
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute("SET LOCAL lock_timeout='10s'")
        cur.execute("SET LOCAL statement_timeout='60s'")
        cur.execute(sql.SQL('LOCK TABLE {} IN SHARE ROW EXCLUSIVE MODE').format(target))
        cur.execute(sql.SQL('SELECT * FROM {} ORDER BY id').format(target))
        before=[dict(r) for r in cur.fetchall()]
        if snapshot(before)!=snapshot(expected_existing):
            raise ValueError('Official table changed since preview; rerun before applying')
        plan,_=prepare_history(rows,before)
        counts=Counter()
        mutable=FIELDS[:7]
        for r in plan:
            action=r['action'];counts[action]+=1
            if action=='unchanged':continue
            if action=='insert':
                values=[Json(r[f]) if f=='source_row' else r[f] for f in FIELDS]
                cur.execute(sql.SQL('INSERT INTO {} ({}) VALUES ({}) RETURNING id').format(
                    target,sql.SQL(',').join(map(sql.Identifier,FIELDS)),sql.SQL(',').join(sql.Placeholder() for _ in FIELDS)),values)
            else:
                cur.execute(sql.SQL('UPDATE {} SET {} WHERE id=%s RETURNING id').format(
                    target,sql.SQL(',').join(sql.SQL('{}=%s').format(sql.Identifier(f)) for f in mutable)),
                    [r[f] for f in mutable]+[r['existing_id']])
            if cur.fetchone() is None:raise ValueError('Expected official record was not written')
        cur.execute(sql.SQL('SELECT * FROM {} ORDER BY id').format(target))
        after=[dict(r) for r in cur.fetchall()]
        replay,_=prepare_history(rows,after)
        if len(replay)!=len(rows) or any(r['action']!='unchanged' for r in replay):
            raise ValueError('Stored official records failed identical-rerun verification')
        old_times={r['id']:r['updated_at'] for r in before}
        unchanged_ids={r['existing_id'] for r in plan if r['action']=='unchanged'}
        if any(r['updated_at']!=old_times[r['id']] for r in after if r['id'] in unchanged_ids):
            raise ValueError('Unchanged record timestamp was altered')
        keys={record_key(r) for r in rows}
        stored=[r for r in after if record_key(r) in keys]
        return {'actions':dict(counts),'stored_input_rows':len(stored),'total_official_rows':len(after),
                'resolved_rows':sum(r['author_id'] is not None for r in stored),
                'unresolved_rows':sum(r['author_id'] is None for r in stored),
                'identical_rerun':'verified against stored rows before commit',
                'unchanged_timestamps':'verified'}


def describe_changes(rows, *, applied=False):
    """One changes.csv format; applied is true only after transaction commit."""
    changes=[]
    for row in rows:
        if row['action']=='unchanged':continue
        diffs=row['changes'] if row['action']=='update' else {
            'record':{'current':None,'proposed':{k:row[k] for k in FIELDS[:7]}}}
        for field,values in diffs.items():
            changes.append({'table':'api_author_history_parliament','record_id':row['existing_id'],
                            'source_rows':row['source_rows'],'field':field,
                            'old_value':values['current'],'new_value':values['proposed'],
                            'applied':'Yes' if applied else 'No'})
    return changes
