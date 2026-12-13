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


@pytest.mark.parametrize('label', ['Puan Christina Liew Chin Jin [Tawau]',
                                  'Puan Sri Christina Liew Chin Jin [Tawau]'])
def test_puan_title_matches_christina_with_dated_history(label):
    authors = pd.DataFrame([dict(new_author_id=3204, name='CHRISTINA LIEW CHIN JIN')])
    history = pd.DataFrame([dict(record_id=1333, new_author_id=3204, area='P.190 Tawau',
        exec_posts=None, service_posts=None, start_date='2018-05-09', end_date='2022-10-10')])
    aliases = pd.DataFrame(columns=['author_id','name','source'])
    assert match([label],authors,history,aliases,day='2018-11-27') == [3204]
    assert pd.isna(match([label],authors,history,aliases,day='2010-01-01')[0])


def test_verified_jeffery_spelling_alias_keeps_canonical_name_and_dates():
    authors = pd.DataFrame([dict(new_author_id=5103,name='GAPARI BIN KATINGAN @ GEOFFREY KITINGAN')])
    history = pd.DataFrame([dict(record_id=2131,new_author_id=5103,area='P.180 Keningau',
        exec_posts=None,service_posts=None,start_date='2018-05-09',end_date='2022-10-10')])
    aliases = pd.DataFrame([dict(author_id=5103,name='JEFFERY KITINGAN',source='hansard')])
    label='Datuk Dr. Jeffery Kitingan [Keningau]'
    assert match([label],authors,history,aliases,day='2019-03-18') == [5103]
    assert pd.isna(match([label],authors,history,aliases,day='2010-01-01')[0])
    authors.loc[1] = [9999,'OTHER PERSON']
    history.loc[1] = [999,9999,'Other area',None,None,'2018-05-09','2022-10-10']
    aliases.loc[1] = [9999,'JEFFERY KITINGAN','hansard']
    assert pd.isna(match([label],authors,history,aliases,day='2019-03-18')[0])


def test_puan_title_does_not_remove_letters_inside_names():
    from hansards_pipelines.author_matching import normalize_malaysian_name
    assert normalize_malaysian_name('PUAN SRI CHRISTINA LIEW') == 'CHRISTINA LIEW'
    assert normalize_malaysian_name('SAPUAN BIN ALI') == 'SAPUAN BIN ALI'


@pytest.mark.parametrize('name', ['Dr. Haji Mohd. Puan Zarkashi', 'Tuan Tony Puan Kiam Wee'])
def test_puan_inside_a_person_name_is_preserved(name):
    from hansards_pipelines.author_matching import normalize_malaysian_name
    assert 'PUAN' in normalize_malaysian_name(name).split()


def test_puan_prefix_is_preserved_when_title_removal_is_disabled():
    from hansards_pipelines.author_matching import normalize_malaysian_name
    assert normalize_malaysian_name('Puan Christina Liew',remove_titles=False)=='PUAN CHRISTINA LIEW'


@pytest.mark.parametrize('title', ['Puan', 'Tuan', 'Cik', 'Encik', "Enche'"])
def test_forms_of_address_are_removed_before_person_names(title):
    from hansards_pipelines.author_matching import normalize_malaysian_name
    assert normalize_malaysian_name(f'{title} Christina Liew Chin Jin') == 'CHRISTINA LIEW CHIN JIN'


@pytest.mark.parametrize('title',['Puan','Tuan','Cik','Encik','Enche'])
def test_forms_of_address_inside_names_are_preserved(title):
    from hansards_pipelines.author_matching import normalize_malaysian_name
    assert normalize_malaysian_name(f'ALI {title} AHMAD') == f'ALI {title.upper()} AHMAD'


@pytest.mark.parametrize('prefix',['YB Datuk Dr. Encik','Puan Encik','Tuan Haji','Dr. Encik'])
def test_stacked_titles_and_forms_of_address(prefix):
    from hansards_pipelines.author_matching import normalize_malaysian_name
    assert normalize_malaysian_name(f'{prefix} Ali Ahmad') == 'ALI AHMAD'


def test_other_titles_inside_full_names_keep_existing_handling():
    from hansards_pipelines.author_matching import normalize_malaysian_name
    assert normalize_malaysian_name('Najib bin Tun Haji Abdul Razak') == 'NAJIB BIN ABDUL RAZAK'


@pytest.mark.parametrize(('label','expected'),[
    ('Dato Mohamed Najib bin Tuan Haji Abdul Razak','MOHAMED NAJIB BIN ABDUL RAZAK'),
    ('Tuan-Tuan Goh Kheng Huat','GOH KHENG HUAT'),
    ('Tuan–Tuan Goh Kheng Huat','GOH KHENG HUAT'),
    ('Tuan—Tuan Goh Kheng Huat','GOH KHENG HUAT'),
    ('Ali bin Tuan Ahmad','ALI BIN TUAN AHMAD'),
    ('Tuan Ibrahim Tuan Man','IBRAHIM TUAN MAN'),
])
def test_historical_compound_titles_without_removing_name_words(label,expected):
    from hansards_pipelines.author_matching import normalize_malaysian_name
    assert normalize_malaysian_name(label)==expected


@pytest.mark.parametrize('label', ['Tuan Pengerusi ([Tuan Ong Tee Keat)',
                                  'Tuan Pengerusi( (Tuan Ong Tee Keat)'])
def test_historical_office_label_with_unmatched_name_brackets(label):
    authors=pd.DataFrame([dict(new_author_id=2119,name='ONG TEE KEAT')])
    history=pd.DataFrame([dict(record_id=1,new_author_id=2119,area='Ampang Jaya',
        exec_posts=None,service_posts=None,start_date='1986-01-01',end_date='1999-12-31')])
    aliases=pd.DataFrame(columns=['author_id','name','source'])
    assert match([label],authors,history,aliases,day='1992-12-03')==[2119]
    assert pd.isna(match([label],authors,history,aliases,day='1980-01-01')[0])


def test_unmatched_name_bracket_repair_preserves_balanced_notes():
    from hansards_pipelines.author_matching import normalize_malaysian_name
    assert normalize_malaysian_name('[Tuan Ong Tee Keat')=='ONG TEE KEAT'
    assert normalize_malaysian_name('(Tuan Ong Tee Keat')=='ONG TEE KEAT'
    assert normalize_malaysian_name('(Tuan Ong Tee Keat)')==''
    assert normalize_malaysian_name('[Tuan Ong Tee Keat',remove_titles=False)=='[TUAN ONG TEE KEAT'
