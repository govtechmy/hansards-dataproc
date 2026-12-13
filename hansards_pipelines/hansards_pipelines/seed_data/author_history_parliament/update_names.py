"""Plan official display names after independent name/PRU identity validation."""
from collections import defaultdict
import re

from import_members import build_preview
from load_history import source_key
from match_authors import PREFIXES, clean, name_key


# User-selected spellings must agree with the latest official identity key.
PREFERRED_NAMES={4901:'WAN AZIZAH DR WAN ISMAIL',4420:'MOHD SUHAIMI BIN HAJI ABDULLAH'}

DISPLAY_PREFIXES=sorted(set(PREFIXES)|{'HAJJAH','UST','USTAZ','USTAZAH','KOMANDER','(DR)'},key=len,reverse=True)

def official_name(value):
    """Remove leading honorifics; retain real name parts, BIN/ANAK, and @."""
    name=' '.join(clean(value).upper().replace('’', "'").replace('.', ' ').split())
    while name:
        previous=name
        for title in DISPLAY_PREFIXES:
            pattern=re.escape(title).replace('DATO', "DATO'?")
            match=re.match(pattern+r'(?=\s|$)',name)
            if match:
                name=name[match.end():].strip()
                break
        if name==previous:break
    name=re.sub(r'\s*\((?:B|BERSARA|RETIRED)\)\s*$','',name)
    return ' '.join(re.sub(r'\s*@\s*',' @ ',name).split())


def plan_names(indexed,db,audit=None):
    audit=build_preview(indexed,db) if audit is None else audit
    authors={r['new_author_id']:r for r in db['authors']}
    identity={i:r for r in audit['identities'] for i in r['source_rows']}
    stored=defaultdict(set)
    for row in db['official']:
        if row['author_id'] is not None:stored[source_key(row['source_row'])].add(row['author_id'])
    claims=defaultdict(list);blocked=defaultdict(set);issues=[]
    for i,raw in indexed:
        match=identity[i];aid=match['author_id'];saved=stored[source_key(raw)]
        candidate=next((c for c in match['candidates'] if c['author_id']==aid),None)
        if (aid is None or saved!={aid} or not candidate or not candidate['dated_history_ids']
                or match['status'] not in {'matched_name_pru','matched_membership_pru'}):
            for old in saved:blocked[old].add('identity_not_independently_validated')
            continue
        name=official_name(raw['YbName'])
        if len(name.split())<2:
            blocked[aid].add('invalid_official_name')
            continue
        claims[aid].append(dict(source_row=i,term=int(raw['Pru']),name=name,
            history_ids=candidate['dated_history_ids'],identity_status=match['status']))
    for issue in audit['exceptions']:
        if issue['issue']=='cross_term_author_id_conflict':
            for aid in issue['detail']['candidate_author_ids']:blocked[aid].add('cross_term_author_id_conflict')
    plans=[]
    for aid,rows in claims.items():
        latest=max(r['term'] for r in rows)
        latest_rows=[r for r in rows if r['term']==latest]
        names={r['name'] for r in latest_rows}
        alternatives=set(names)
        preferred=PREFERRED_NAMES.get(aid)
        if preferred and any(name_key(preferred)==name_key(name) for name in names):names={preferred}
        if len(names)>1:
            current=official_name(authors[aid]['name'])
            if current in names:
                names={current}
            else:
                known={official_name(a['name']) for a in db.get('aliases',[]) if a['author_id']==aid}
                supported=names & known
                if len(supported)==1:names=supported
                else:blocked[aid].add('conflicting_latest_parliament_names')
        if blocked[aid]:
            issues.append(dict(record_id=aid,issue='; '.join(sorted(blocked[aid])),source_rows=[r['source_row'] for r in rows],detail=sorted(names)))
            continue
        desired=next(iter(names));old=authors[aid]['name']
        official_alternatives=sorted(alternatives-{desired}) if preferred==desired else []
        known_aliases={(a['author_id'],a['name'].strip().lower()) for a in db.get('aliases',[])}
        missing_alternatives=[name for name in official_alternatives if (aid,name.strip().lower()) not in known_aliases]
        if desired!=old or missing_alternatives:
            plans.append(dict(table='api_author',record_id=aid,name=old,field='name',old_value=old,new_value=desired,
                applied='No',reason='User-selected name consistent with Parliament identity' if preferred==desired else 'Latest Parliament term name; independently matched name and dated PRU history',
                evidence=[r for r in latest_rows if r['name']==desired] or [r for r in latest_rows if name_key(r['name'])==name_key(desired)],
                parliament_aliases=official_alternatives))
    # Include blocked identities even when none of their rows qualified.
    for aid,reasons in blocked.items():
        if aid not in claims:issues.append(dict(record_id=aid,issue='; '.join(sorted(reasons))))
    # Do not introduce competing identities through a new canonical spelling.
    aliases=db.get('aliases',[])
    while True:
        projected={aid:r['name'] for aid,r in authors.items()}
        projected.update({r['record_id']:r['new_value'] for r in plans})
        owners=defaultdict(set)
        for aid,name in projected.items():owners[name_key(name)].add(aid)
        for row in aliases:owners[name_key(row['name'])].add(row['author_id'])
        collisions=[r for r in plans if r['old_value']!=r['new_value'] and owners[name_key(r['new_value'])]!={r['record_id']}]
        if not collisions:break
        for row in collisions:
            issues.append(dict(record_id=row['record_id'],issue='competing_official_name_owner',detail=sorted(owners[name_key(row['new_value'])])))
        rejected={r['record_id'] for r in collisions}
        plans=[r for r in plans if r['record_id'] not in rejected]
    return plans,issues
