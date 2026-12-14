"""Official Parliament PRU evidence, independent of derived history bounds.

This module never creates history records or converts a PRU into appointment
start/end dates. All selected record IDs still belong to api_author_history.
"""
import re
import pandas as pd

from .author_history_utils import UNVERIFIED_DERIVED


def constituency_key(value):
    if value is None or pd.isna(value):
        return ''
    return ' '.join(re.sub(r'^P\.?\s*\d+\s*', '', str(value).strip().upper()).split())


def parliament_context(parliament, cycles, history, day, house):
    """Return current-PRU claims and those lacking a date-covering history row.

    Missing dated history is a storage concern, not a veto on official identity.
    """
    empty = parliament.iloc[:0].copy()
    # The source records Dewan Rakyat PRUs, not Senate membership. Keep
    # Senate and MMS matching on their existing dated history and aliases.
    if pd.isna(day) or str(house).lower() not in {
        'dr', 'kk', 'dewan-rakyat', 'kamar-khas',
    }:
        return empty, empty
    day = pd.Timestamp(day)
    starts = pd.to_datetime(cycles['start_date'])
    ends = pd.to_datetime(cycles['end_date'])
    applicable = cycles.loc[cycles['house'].eq(0) & starts.le(day) & ends.ge(day)]
    terms = set(applicable['term'].dropna().astype(int))
    if len(terms) > 1:
        raise ValueError(f'Multiple parliamentary terms cover {day.date()}')
    if not terms:
        return empty, empty
    claims = parliament.loc[parliament['term'].isin(terms) & parliament['author_id'].notna()].copy()
    starts = pd.to_datetime(history['start_date'])
    ends = pd.to_datetime(history['end_date'])
    active = history.loc[starts.le(day) & (ends.isna() | ends.ge(day))
                         & history['exec_posts'].ne(UNVERIFIED_DERIVED)]
    eligible = claims['author_id'].isin(active['new_author_id'])
    return claims, claims.loc[~eligible]


def confirmed_membership_exclusions(claims, cycles, history, day):
    """Keep confirmed within-PRU membership boundaries stronger than placeholders.

    An expired office alone does not establish that MP service ended. Nor does
    an old record from a different PRU establish inactivity in the current PRU.
    """
    if claims.empty:
        return set()
    day = pd.Timestamp(day)
    term_cycles = cycles.loc[cycles.house.eq(0) & cycles.term.isin(claims.term)]
    term_start = pd.to_datetime(term_cycles.start_date).min()
    term_end = pd.to_datetime(term_cycles.end_date).max()
    precise = history.loc[~history.exec_posts.isin(['derived_years_mentioned', UNVERIFIED_DERIVED])].copy()
    starts = pd.to_datetime(precise.start_date)
    ends = pd.to_datetime(precise.end_date)
    active = precise.loc[starts.le(day) & (ends.isna() | ends.ge(day))]
    area = precise.get('area', pd.Series('', index=precise.index)).fillna('').astype(str).str.strip()
    plain_membership = precise.exec_posts.fillna('').eq('') & precise.service_posts.fillna('').eq('') & area.ne('')
    relevant = precise.loc[plain_membership & starts.le(term_end) & (ends.isna() | ends.ge(term_start))]
    return (set(relevant.new_author_id) & set(claims.author_id)) - set(active.new_author_id)
