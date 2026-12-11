"""Alternative names keep author identity, service dates and collisions separate."""
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock
import pandas as pd
import pytest

from hansards_pipelines.author_matching import (
    build_anchored_name_index, perform_author_matching, preprocess_names_for_matching,
)
from hansards_pipelines.utils.author_alias_utils import load_author_aliases


def frames():
    authors = pd.DataFrame([dict(new_author_id=4907, name='MOHD RADZI BIN MD JIDIN')])
    history = pd.DataFrame([dict(record_id=2100, new_author_id=4907, area='Putrajaya',
                                 exec_posts=None, service_posts=None,
                                 start_date='2022-11-19', end_date=None)])
    aliases = pd.DataFrame([dict(author_id=4907, name='RADZI JIDIN', source='previous_author_name')])
    return authors, history, aliases


def match(labels, authors, history, aliases, day='2023-03-01', **kwargs):
    frame = pd.DataFrame([dict(index=i, author=label, speech='', date=pd.Timestamp(day),
                               house='DR', is_annotation=False) for i, label in enumerate(labels)])
    out, _ = perform_author_matching(frame, authors, history,
        SimpleNamespace(log=logging.getLogger('alias-tests')), author_alias_df=aliases,
        log_unmatched=False, **kwargs)
    return out['author_id'].tolist()


@pytest.mark.parametrize('label', ['Radzi Jidin', 'Radzi bin Jidin', 'Mohd Radzi bin Md Jidin',
    'Menteri Pendidikan [Dr. Radzi bin Jidin]'])
def test_old_and_official_names_resolve_to_same_existing_id(label):
    authors, history, aliases = frames()
    author_before = authors.copy(deep=True)
    alias_before = aliases.copy(deep=True)
    assert match([label], authors, history, aliases) == [4907]
    pd.testing.assert_frame_equal(authors, author_before)
    pd.testing.assert_frame_equal(aliases, alias_before)


def test_alias_does_not_supply_dates_or_validate_unverified_derived_history():
    authors, history, aliases = frames()
    assert pd.isna(match(['Radzi Jidin'], authors, history, aliases, day='2010-01-01')[0])
    history['exec_posts'] = 'unverified_derived_years_mentioned'
    assert pd.isna(match(['Radzi Jidin'], authors, history, aliases)[0])


def test_same_alias_for_two_active_authors_stays_ambiguous():
    authors, history, aliases = frames()
    authors.loc[1] = [9999, 'OTHER PERSON']
    history.loc[1] = [999, 9999, 'Other area', None, None, '2022-11-19', None]
    aliases.loc[1] = [9999, 'RADZI JIDIN', 'parlimen']
    assert pd.isna(match(['Radzi Jidin'], authors, history, aliases)[0])
    history.loc[1, 'end_date'] = '2022-12-01'
    assert match(['Radzi Jidin'], authors, history, aliases) == [4907]


def test_alias_cannot_overrule_another_active_canonical_owner():
    authors, history, aliases = frames()
    authors.loc[1] = [9999, 'RADZI JIDIN']
    history.loc[1] = [999, 9999, 'Other area', None, None, '2022-11-19', None]
    assert pd.isna(match(['Radzi Jidin'], authors, history, aliases)[0])


def test_same_owner_duplicate_aliases_do_not_create_an_ambiguity():
    authors, history, aliases = frames()
    aliases = pd.concat([aliases, aliases], ignore_index=True)
    assert match(['Radzi Jidin'], authors, history, aliases) == [4907]


def test_one_word_alias_collision_stays_ambiguous():
    authors, history, aliases = frames()
    authors.loc[1] = [9999, 'OTHER PERSON']
    history.loc[1] = [999, 9999, 'Other area', None, None, '2022-11-19', None]
    aliases['name'] = 'RADZI'
    aliases.loc[1] = [9999, 'RADZI', 'parlimen']
    assert pd.isna(match(['Radzi'], authors, history, aliases)[0])


def test_canonical_only_cached_index_does_not_hide_aliases():
    authors, history, aliases = frames()
    authors = preprocess_names_for_matching(authors, 'name', 'name_norm')
    authors['name_up'] = authors['name_norm'].str.upper()
    assert match(['Radzi Jidin'], authors, history, aliases, authors_preprocessed=True,
                 name_index=build_anchored_name_index(authors)) == [4907]


@pytest.mark.parametrize('bad', [dict(author_id=999, name='RADZI JIDIN'), dict(author_id=4907, name=' ')])
def test_invalid_alias_input_is_rejected(bad):
    authors, history, _ = frames()
    with pytest.raises(ValueError):
        match(['Radzi Jidin'], authors, history, pd.DataFrame([bad]))


def test_absent_alias_table_allows_schema_first_rollout():
    conn = MagicMock()
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = (None,)
    result = load_author_aliases(conn)
    assert result.empty
    assert cursor.execute.call_count == 1


def test_alias_loader_preserves_all_owners_of_shared_spelling():
    conn = MagicMock()
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = ('api_author_alias',)
    cursor.fetchall.return_value = [(1, 'SAME NAME', 'parlimen', None),
                                    (2, 'SAME NAME', 'previous_author_name', None)]
    result = load_author_aliases(conn)
    assert result.author_id.tolist() == [1, 2]

@pytest.mark.parametrize('old,official', [
    ('LIEW CHIN JIN', 'CHRISTINA LIEW CHIN JIN'),
    ('ABDUL WAHAB BIN HAJI DOLAH', 'WAHAB BIN HAJI DOLLAH'),
    ('RADZI JIDIN', 'MOHD RADZI BIN MD JIDIN'),
    ('MUSTAPHA SAKMUD', 'MUSTAPHA @ MOHD YUNUS BIN SAKMUD'),
])
def test_each_proposed_official_name_keeps_the_previous_name_matchable(old, official):
    authors, history, aliases = frames()
    authors.loc[0, 'name'] = official
    aliases.loc[0, 'name'] = old
    assert match([old, official], authors, history, aliases) == [4907, 4907]


def test_alias_query_errors_are_not_silently_ignored():
    conn = MagicMock()
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = ('api_author_alias',)
    cursor.fetchall.side_effect = RuntimeError('query failed')
    with pytest.raises(RuntimeError, match='query failed'):
        load_author_aliases(conn)


def test_alias_reader_uses_a_read_only_transaction():
    from unittest.mock import patch
    from hansards_pipelines.utils.author_alias_utils import read_author_aliases
    conn = MagicMock()
    conn.__enter__.return_value = conn
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = (None,)
    with patch('psycopg.connect', return_value=conn):
        assert read_author_aliases('unused').empty
    assert conn.execute.call_args_list[0].args == ('SET TRANSACTION READ ONLY',)
