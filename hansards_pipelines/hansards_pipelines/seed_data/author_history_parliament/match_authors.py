"""Resolve source identities and historical areas without modifying data."""
from collections import defaultdict
from datetime import date
from difflib import SequenceMatcher
from functools import lru_cache
import re

AREA_ALIASES={'PETRAJAYA':'PETRA JAYA','IPOH TIMUR':'IPOH TIMOR','KULIM BANDAR BAHARU':'KULIM-BANDAR BAHARU'}
# Prefixes only: do not strip genuine name components throughout a person's name.
PREFIXES=sorted(['YANG BERHORMAT','YAB','YB','SENATOR','SEN','DATO SERI','DATO SRI',
 'DATUK SERI PANGLIMA','DATUK SERI','DATUK','DATO','SERI','SRI','TAN SRI','TUN',
 'TUAN','PUAN','HAJI','HAJAH','HJ','HJH','DR','PROF','TS','IR','UTAMA','INDERA',
 'WIRA','PANGLIMA','AMAR','DATIN PADUKA','DATIN','PADUKA','MEJAR JENERAL','MEJAR','JENERAL','LAKSAMANA PERTAMA','LAKSAMANA','KAPTEN','KAPT'],key=len,reverse=True)

def clean(value):
    return '' if value is None or str(value).strip() in {'','\\N'} else str(value).strip()

@lru_cache(maxsize=20000)
def name_key(value):
    s=re.sub(r"[.’]",' ',clean(value).upper()).replace("'", "")
    s=' '.join(s.split())
    while True:
        old=s
        for p in PREFIXES:
            if s==p:s='';break
            if s.startswith(p+' '):s=s[len(p):].strip();break
        if old==s:break
    s=re.sub(r'\((?:B|BERSARA|RETIRED)\)',' ',s)
    s=re.sub(r'\b(?:BIN|BINTI|IBNI|ANAK|BT|HAJI|HAJAH|HAJJAH|HJ|HJH|DATO|DATUK|DR)\b',' ',s)
    s=re.sub(r'\bTAN SRI\b',' ',s)
    return ' '.join(re.findall(r'[^\W\d_]+',s))

def name_variants(value):
    # @ introduces aliases. Retain the whole name as well as each alias segment.
    variants = {k for k in [name_key(value),*(name_key(s) for s in str(value).split('@'))] if k}
    # A/L and A/P introduce a patronymic. Keep the full name and allow the
    # preceding personal name only when it contains at least two components.
    for segment in str(value).split('@'):
        personal = name_key(re.split(r'\s+A\s*/\s*[LP]\s+', segment, maxsplit=1, flags=re.I)[0])
        if len(personal.split()) >= 2:
            variants.add(personal)
    return variants

@lru_cache(maxsize=20000)
def short_name_matches(left, right):
    """Require at least two substantial name parts, in their original order.

    Allow omitted parts and one repeated-letter spelling difference (Dollah/Dolah).
    This is only a name check; the caller must require DOB and dated membership.
    """
    shorter, longer = sorted((left.split(), right.split()), key=len)
    if len(shorter) < 2 or sum(len(part) >= 3 for part in shorter) < 2:
        return False
    position = 0
    exact = 0
    spelling = 0
    for part in shorter:
        for i in range(position, len(longer)):
            other = longer[i]
            if part == other:
                exact += 1
                break
            if (not spelling and min(len(part), len(other)) >= 5
                    and re.sub(r'(.)\1+', r'\1', part) == re.sub(r'(.)\1+', r'\1', other)):
                spelling += 1
                break
        else:
            return False
        position = i + 1
    return exact >= 1


def area_key(value):
    s=re.sub(r'^P\.?\s*\d+\s*','',clean(value).upper())
    return AREA_ALIASES.get(s,s)

def as_date(value):
    return value if isinstance(value,date) else date.fromisoformat(str(value)[:10]) if clean(value) else None

def overlaps(history,cycles,*,include_derived=False):
    marker=history.get('exec_posts')
    if marker=='unverified_derived_years_mentioned' or (marker=='derived_years_mentioned' and not include_derived):return False
    try:start,end=as_date(history.get('start_date')),as_date(history.get('end_date'))
    except ValueError:return False
    return bool(start and (not end or end>=start) and any(start<=c['end_date'] and (end is None or end>=c['start_date']) for c in cycles))

class Matcher:
    def __init__(self,authors,histories,areas,cycles,official_history=(),aliases=()):
        self.authors=authors;self.histories=defaultdict(list);self.areas=defaultdict(list);self.cycles=defaultdict(list)
        self.official=defaultdict(list)
        by_id={a['new_author_id']:a for a in authors}
        for a in authors:a['_keys']=name_variants(a['name'])
        for alias in aliases:
            if alias['author_id'] not in by_id:raise ValueError('Alias references an unknown author')
            by_id[alias['author_id']]['_keys'].update(name_variants(alias['name']))
        for h in histories:self.histories[h['author_id']].append(h)
        for a in areas:
            if a['type']=='parlimen':self.areas[area_key(a['name'])].append(a)
        for c in cycles:
            if c['house']==0 and c['start_date'] and c['end_date']:
                self.cycles[int(c['term'])].append(dict(c,start_date=as_date(c['start_date']),end_date=as_date(c['end_date'])))
        for h in official_history:
            if h['author_id'] is not None:self.official[h['author_id']].append(h)

    def candidates(self,rows):
        keys=set().union(*(name_variants(r['YbName']) for r in rows))
        first_dates=[c['start_date'] for r in rows for c in self.cycles[int(r['Pru'])]]
        birth_years=set()
        for r in rows:
            try:birth=as_date(r['TahunKehaliran'])
            except ValueError:continue
            if birth and (not first_dates or birth<min(first_dates)):birth_years.add(birth.year)
        result=[]
        for a in self.authors:
            exact=bool(keys & a['_keys'])
            spacing=any(x.replace(' ','')==y.replace(' ','') for x in keys for y in a['_keys'])
            short_name=any(short_name_matches(x,y) for x in keys for y in a['_keys'])
            score=max((SequenceMatcher(None,x,y).ratio() for x in keys for y in a['_keys']),default=0)
            history_ids=set();official_ids=set();temporal_ids=set();dated_ids=set();supported_terms=set()
            for r in rows:
                term=int(r['Pru'])
                relevant=[h for h in self.histories[a['new_author_id']] if overlaps(h,self.cycles[term],include_derived=True)]
                temporal_ids.update(h['record_id'] for h in relevant)
                dated_ids.update(h['record_id'] for h in relevant if h.get('exec_posts')!='derived_years_mentioned')
                if relevant:supported_terms.add(term)
                aids={a['id'] for a in self.areas[area_key(r['Kawasan'])]}
                history_ids.update(h['record_id'] for h in self.histories[a['new_author_id']] if h['area_id'] in aids and overlaps(h,self.cycles[int(r['Pru'])]))
                official_ids.update(h['id'] for h in self.official[a['new_author_id']] if h['term']==int(r['Pru']) and area_key(h['constituency_name'])==area_key(r['Kawasan']))
            birth_agrees=len(birth_years)==1 and a['birth_year'] in birth_years
            if exact or spacing or short_name or score>=.65:
                result.append({'author_id':a['new_author_id'],'name':a['name'],'exact':exact,'spacing':spacing,'score':round(score,4),
                               'short_name':short_name,'birth_agrees':birth_agrees,'history_ids':sorted(history_ids),'official_ids':sorted(official_ids),
                               'temporal_history_ids':sorted(temporal_ids),'dated_history_ids':sorted(dated_ids),
                               'supported_terms':sorted(supported_terms),
                               'temporal_valid':supported_terms=={int(r['Pru']) for r in rows}})
        return sorted(result,key=lambda c:(c['exact'],c['spacing'],bool(c['history_ids'] or c['official_ids']),c['birth_agrees'],c['score']),reverse=True)

    def match_person(self,rows):
        cs=self.candidates(rows)
        all_exact=[c for c in cs if c['exact'] or c['spacing']]
        exact=[c for c in all_exact if c['temporal_valid']]
        if len(exact)==1:
            c=exact[0]
            if len(all_exact)>1 and not c['dated_history_ids']:
                return None,'ambiguous',cs[:5]
            return c['author_id'],('matched_name_pru' if c['dated_history_ids'] else 'matched_name_pru_derived'),cs[:5]
        if len(exact)>1:
            supported=[c for c in exact if c['history_ids']]
            if len(supported)==1:return supported[0]['author_id'],'matched_membership_pru',cs[:5]
            return None,'ambiguous',cs[:5]
        if all_exact:
            # An inactive exact-name duplicate must not hide a separately
            # corroborated name variant. Stored official mappings are not proof.
            alternatives=[c for c in cs if c['temporal_valid'] and c['birth_agrees']
                          and c['history_ids'] and (c['short_name'] or c['score']>=.78)]
            if len(alternatives)==1:
                return alternatives[0]['author_id'],'matched_membership_pru',cs[:5]
            return None,'no_pru_overlap',cs[:5]
        eligible=[c for c in cs if c['temporal_valid']]
        supported=[c for c in eligible if c['short_name'] and c['birth_agrees'] and c['history_ids']]
        if len(supported)==1:return supported[0]['author_id'],'matched_membership_pru',cs[:5]
        if len(supported)>1:return None,'ambiguous',cs[:5]
        supported=[c for c in eligible if c['history_ids'] and c['score']>=.78]
        if len(supported)==1:return supported[0]['author_id'],'matched_membership_pru',cs[:5]
        supported=[c for c in eligible if c['birth_agrees'] and c['score']>=.92]
        if len(supported)==1:return supported[0]['author_id'],'matched_name_birth_pru',cs[:5]
        return None,('new_author_candidate' if not cs else 'no_pru_overlap' if not eligible else 'ambiguous'),cs[:5]

    def match_area(self,row,author_id):
        candidates=self.areas[area_key(row['Kawasan'])]
        if len(candidates)==1:return candidates[0]['id'],'matched_unique_area'
        ids={a['id'] for a in candidates}
        supported={h['area_id'] for h in self.histories[author_id] if h['area_id'] in ids and overlaps(h,self.cycles[int(row['Pru'])])}
        supported.update(h['area_id'] for h in self.official[author_id] if h['term']==int(row['Pru']) and h['area_id'] in ids)
        if len(supported)==1:return next(iter(supported)),'matched_history_area'
        return None,'ambiguous_area' if candidates else 'unknown_area'
