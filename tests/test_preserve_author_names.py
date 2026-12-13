import importlib.util
from pathlib import Path
import pytest
import pandas as pd
from unittest.mock import patch

path = Path(__file__).resolve().parents[1]/'data_migrations/20261211_preserve_author_names.py'
spec = importlib.util.spec_from_file_location('preserve_author_names', path)
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)


def authors():
    return [dict(new_author_id=aid, name=names[0]) for aid, names in migration.NAMES.items()]


def test_four_aliases_preserve_current_names_without_renaming():
    original = authors()
    plans = migration.plan_aliases(original, [])
    assert len(plans) == 4
    assert all(row['source'] == 'previous_author_name' for row in plans)
    assert original == authors()
    assert migration.plan_aliases(original, plans) == []


def test_unknown_or_missing_identity_blocks_insertion():
    changed = authors()
    changed[0]['name'] = 'DIFFERENT PERSON'
    with pytest.raises(ValueError):
        migration.plan_aliases(changed, [])
    with pytest.raises(ValueError):
        migration.plan_aliases(authors()[1:], [])


def test_rerun_after_official_name_adoption_still_preserves_previous_names():
    renamed = [dict(new_author_id=aid, name=names[1]) for aid, names in migration.NAMES.items()]
    plans = migration.plan_aliases(renamed, [])
    assert {row['name'] for row in plans} == {names[0] for names in migration.NAMES.values()}
    existing = [dict(row, name=' '+row['name'].lower()+' ') for row in plans]
    assert migration.plan_aliases(renamed, existing) == []


# Accepted official alias batch, separate from the four preserved old names.
ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('add_parliament_aliases', ROOT/'data_migrations/20261211_add_parliament_aliases.py')
add_migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(add_migration)


def accepted_report():
    return dict(operation='test_safe_official_aliases', mode='preview_only', environment='development',
                regression_speeches=0, existing_matches_changed=0, collision_count=0,
                source_probes_passed=17, source_probes_total=17,
                evidence={'proposals': [{'author_id': i} for i in range(1, 12)]})


def test_accept_only_successful_eleven_author_batch():
    assert len(add_migration.accepted_proposals(accepted_report())) == 11
    for field, value in [('regression_speeches', 1), ('collision_count', 1),
                          ('source_probes_passed', 16), ('source_probes_total', 0),
                          ('environment', 'production'), ('mode', 'running')]:
        report = accepted_report()
        report[field] = value
        with pytest.raises(ValueError):
            add_migration.accepted_proposals(report)
    report = accepted_report()
    report['evidence']['proposals'][0]['author_id'] = 2797
    with pytest.raises(ValueError):
        add_migration.accepted_proposals(report)


def inputs():
    raw = dict(YbName='Ahmad Ali', TahunKehaliran='1970-01-01', Kawasan='Test', Pru='14', jawatan='AHLI DEWAN')
    indexed = [(2, raw)]
    db = dict(authors=[dict(new_author_id=1, name='AHMAD ALI', birth_year=1970)],
              histories=[dict(record_id=10, author_id=1, area_id=20, start_date='2018-05-09', end_date='2022-10-10', exec_posts=None)],
              areas=[dict(id=20, name='Test', type='parlimen')],
              cycles=[dict(house=0, term=14, start_date='2018-07-16', end_date='2022-10-07')],
              official=[dict(id=30, author_id=1, term=14, constituency_name='Test', source_row=raw, source_occurrence=1)])
    aliases = pd.DataFrame(columns=['author_id', 'name', 'source', 'updated_at'])
    proposal = dict(author_id=1, current_name='AHMAD ALI', alias='AHMAD ALI', source_rows=[2], terms=[14])
    return [proposal], db, aliases, indexed


def test_plan_is_repeatable_and_uses_official_source_provenance():
    proposals, db, aliases, indexed = inputs()
    planned = add_migration.plan_aliases(proposals, db, aliases, indexed)
    assert planned == [dict(author_id=1, name='AHMAD ALI', source='parlimen')]
    assert add_migration.plan_aliases(proposals, db, pd.DataFrame(planned), indexed) == []


def test_reject_changed_canonical_name_or_unsupported_membership():
    for change in ('name', 'dates', 'birth', 'official_link'):
        proposals, db, aliases, indexed = inputs()
        if change == 'name': db['authors'][0]['name'] = 'SOMEONE ELSE'
        elif change == 'dates': db['histories'][0]['start_date'] = '2023-01-01'
        elif change == 'birth': db['authors'][0]['birth_year'] = 1960
        else: db['official'][0]['author_id'] = None
        with pytest.raises(ValueError):
            add_migration.plan_aliases(proposals, db, aliases, indexed)


def test_reject_conflicting_duplicate_source_owners():
    proposals, db, aliases, indexed = inputs()
    db['official'].append(dict(db['official'][0], id=31, author_id=2, source_occurrence=2))
    with pytest.raises(ValueError):
        add_migration.plan_aliases(proposals, db, aliases, indexed)


def test_reject_changed_alias_text_or_existing_name_collision():
    proposals, db, aliases, indexed = inputs()
    proposals[0]['alias'] = 'DIFFERENT NAME'
    with pytest.raises(ValueError):
        add_migration.plan_aliases(proposals, db, aliases, indexed)
    proposals, db, aliases, indexed = inputs()
    db['authors'].append(dict(new_author_id=2, name='OTHER PERSON', birth_year=1980))
    aliases = pd.DataFrame([dict(author_id=2, name='AHMAD ALI', source='parlimen')])
    with pytest.raises(ValueError):
        add_migration.plan_aliases(proposals, db, aliases, indexed)


def test_reject_production_before_creating_clients():
    with patch.object(add_migration, 'dotenv_values', return_value={'S3_DATAPROC_BUCKET': 'production'}), patch.object(add_migration.boto3, 'client') as client:
        with pytest.raises(SystemExit):
            add_migration.main(['--env-file', '.env.prod', '--report', 'unused.json'])
        client.assert_not_called()


# Muhyiddin consolidation with Parliament's canonical spelling.
mu_spec = importlib.util.spec_from_file_location('consolidate_muhyiddin', ROOT/'data_migrations/20261211_consolidate_muhyiddin.py')
mu_migration = importlib.util.module_from_spec(mu_spec)
mu_spec.loader.exec_module(mu_migration)


def mu_author_frame():
    return pd.DataFrame([
        dict(new_author_id='2797', name=mu_migration.PREVIOUS_NAMES[0], birth_year='1947.0', ethnicity='bumiputera', sex='m'),
        dict(new_author_id='21414', name=mu_migration.PREVIOUS_NAMES[1], birth_year='1947.0', ethnicity='bumiputera', sex='m'),
        dict(new_author_id='7', name='OTHER PERSON', birth_year='1970', ethnicity='unknown', sex='m'),
    ])


def test_mu_csv_uses_official_name_and_preserves_unrelated_authors():
    before = mu_author_frame()
    after = mu_migration.patch_csv(before, 'canonical/master/author.csv')
    assert set(after.new_author_id) == {'2797', '7'}
    assert after.loc[after.new_author_id == '2797', 'name'].iloc[0] == mu_migration.NAME
    assert after.loc[after.new_author_id == '7'].iloc[0].to_dict() == before.loc[2].to_dict()
    pd.testing.assert_frame_equal(mu_migration.patch_csv(after, 'canonical/master/author.csv'), after)
    changes = mu_migration.describe_csv_changes(before, after, 'canonical/master/author.csv')
    assert {(r['record_id'], r['field']) for r in changes} == {('2797', 'name'), ('21414', 'author_record')}


def test_mu_csv_history_preserves_dates_markers_and_record_ids():
    before = pd.DataFrame([
        dict(record_id='3230', author_id='21414', author_name='MAHIADDIN MD YASSIN', start_date='2023-01-01', end_date='2026-12-31', exec_posts='derived_years_mentioned'),
        dict(record_id='1271', author_id='2797', author_name='MUHYIDDIN BIN MOHD. YASSIN', start_date='2022-11-19', end_date='', exec_posts=''),
        dict(record_id='9', author_id='7', author_name='OTHER PERSON', start_date='2010-01-01', end_date='', exec_posts=''),
    ])
    after = mu_migration.patch_csv(before, 'canonical/master/author_history.csv')
    assert after.loc[0, 'author_id'] == '2797'
    assert after.loc[0, 'author_name'] == mu_migration.NAME
    pd.testing.assert_frame_equal(after[['record_id', 'start_date', 'end_date', 'exec_posts']], before[['record_id', 'start_date', 'end_date', 'exec_posts']])
    assert after.loc[2].to_dict() == before.loc[2].to_dict()
    before.loc[0, 'record_id'] = '3231'
    with pytest.raises(ValueError):
        mu_migration.patch_csv(before, 'canonical/master/author_history.csv')


def test_mu_rejects_unexpected_profile():
    before = mu_author_frame()
    before.loc[1, 'birth_year'] = '1950'
    with pytest.raises(ValueError):
        mu_migration.patch_csv(before, 'canonical/master/author.csv')


def test_mu_json_changes_only_named_person_reference_and_supports_double_encoding():
    import json
    value = [{'author': 'Tan Sri Mahiaddin bin Md Yassin [Pagoh]', 'author_id': '21414', 'speech': '21414 remains in the original text', 'index': 1},
             {'author': 'Other person', 'author_id': 7, 'speech': 'Unchanged', 'index': 2}]
    raw = json.dumps(json.dumps(value))
    revised, count = mu_migration.patch_json(raw)
    result = json.loads(json.loads(revised))
    assert count == 1 and result[0]['author_id'] == '2797'
    assert result[0]['speech'] == value[0]['speech'] and result[1] == value[1]
    assert mu_migration.patch_json(revised) == (revised, 0)
    value[0]['author'] = 'Other person [Pagoh]'
    with pytest.raises(ValueError):
        mu_migration.patch_json(json.dumps(value))


def test_mu_rejects_production_before_creating_clients():
    with patch.object(mu_migration, 'dotenv_values', return_value={'S3_DATAPROC_BUCKET': 'production'}), patch.object(mu_migration.boto3, 'client') as client:
        with pytest.raises(SystemExit):
            mu_migration.main(['--env-file', '.env.prod', '--apply'])
        client.assert_not_called()


jeff_spec = importlib.util.spec_from_file_location(
    'correct_jeffrey_links', path.parent/'20261213_correct_jeffrey_links.py')
jeff_migration = importlib.util.module_from_spec(jeff_spec)
jeff_spec.loader.exec_module(jeff_migration)


def jeff_fixture(double=False):
    import json
    j = jeff_migration
    rows = [dict(index=i, author=j.LABEL, author_id=str(j.OLD_AUTHOR), speech=f'Original passage {i}')
            for i in sorted(j.INDICES)]
    rows.append(dict(index=1, author='Another person', author_id=7, speech='Leave this unchanged'))
    speeches = [dict(speech_id=100+n, index=r['index'], speaker_id=j.OLD_HISTORY if n < 9 else 77,
                     speech=r['speech']) for n, r in enumerate(rows)]
    raw = json.dumps(rows)
    sitting = dict(filename='dr_2022-12-19', date=j.DAY, speech_data=json.dumps(raw) if double else raw)
    return sitting, speeches, rows[:9]


@pytest.mark.parametrize('double', [False, True])
def test_jeffrey_preserves_text_ids_other_people_and_reruns(double):
    import copy
    j = jeff_migration
    sitting, speeches, source = jeff_fixture(double)
    original = copy.deepcopy((sitting, speeches, source))
    targets, revised, count = j.plan_targets(sitting, speeches, source)
    assert count == len(targets) == 9
    assert (sitting, speeches, source) == original
    result, encoded_twice = j.decode(revised)
    assert encoded_twice == double
    assert result[-1]['author_id'] == 7
    for old, new in zip(j.decode(sitting['speech_data'])[0], result):
        expected = dict(old)
        if old['index'] in j.INDICES:
            expected['author_id'] = str(j.AUTHOR)
        assert new == expected
    sitting['speech_data'] = revised
    for row in speeches:
        if row['index'] in j.INDICES:
            row['speaker_id'] = j.HISTORY
    assert j.plan_targets(sitting, speeches, source)[1:] == (revised, 0)


@pytest.mark.parametrize('problem', ['source_text', 'owner', 'duplicate_index', 'missing_label'])
def test_jeffrey_blocks_changed_evidence(problem):
    import json
    j = jeff_migration
    sitting, speeches, source = jeff_fixture()
    if problem == 'source_text': source[0]['speech'] = 'Different source passage'
    elif problem == 'owner': speeches[0]['speaker_id'] = 99
    elif problem == 'duplicate_index': speeches.append(dict(speeches[0]))
    else:
        value, _ = j.decode(sitting['speech_data'])
        value[0]['author'] = 'Different person'
        sitting['speech_data'] = json.dumps(value)
    with pytest.raises(ValueError):
        j.plan_targets(sitting, speeches, source)


def test_jeffrey_rejects_production_before_creating_clients():
    with patch.object(jeff_migration, 'dotenv_values', return_value={'S3_DATAPROC_BUCKET': 'production'}), patch.object(jeff_migration.boto3, 'client') as client:
        with pytest.raises(SystemExit):
            jeff_migration.main(['--env-file', '.env.prod', '--apply'])
        client.assert_not_called()


adopt_spec = importlib.util.spec_from_file_location(
    'adopt_parliament_names', path.parent/'20261213_adopt_parliament_names.py')
adopt_migration = importlib.util.module_from_spec(adopt_spec)
adopt_spec.loader.exec_module(adopt_migration)


def test_adopt_names_preserves_ids_attributes_and_reruns():
    m = adopt_migration
    frame = pd.DataFrame([dict(new_author_id=str(aid), name=old, birth_year='1947.0', sex='m')
                          for aid,(old,new) in m.NAMES.items()] +
                         [dict(new_author_id='99', name='UNRELATED', birth_year='', sex='f')])
    result = m.patch_csv(frame, m.KEYS[0])
    pd.testing.assert_frame_equal(result.drop(columns='name'), frame.drop(columns='name'))
    assert result.iloc[-1].to_dict() == frame.iloc[-1].to_dict()
    assert result.name.tolist()[:-1] == [names[1] for names in m.NAMES.values()]
    pd.testing.assert_frame_equal(m.patch_csv(result, m.KEYS[0]), result)
    frame.loc[0, 'name'] = 'SOMEONE ELSE'
    with pytest.raises(ValueError): m.patch_csv(frame, m.KEYS[0])


def test_adopt_history_only_updates_helper_labels():
    m = adopt_migration
    frame = pd.DataFrame([dict(record_id=str(i), author_id=str(aid), author_name=old,
                              start_date='2000-01-01', end_date='', exec_posts='derived_years_mentioned')
                          for i,(aid,(old,new)) in enumerate(m.NAMES.items())])
    result = m.patch_csv(frame, m.KEYS[2])
    pd.testing.assert_frame_equal(result.drop(columns='author_name'), frame.drop(columns='author_name'))
    seed = frame.drop(columns='author_name')
    pd.testing.assert_frame_equal(m.patch_csv(seed, m.KEYS[3]), seed)


def test_adopt_keeps_previous_names_as_aliases_and_rejects_production():
    m = adopt_migration
    aliases = m.missing_aliases({'aliases':[]})
    assert len(aliases) == 5
    assert m.missing_aliases({'aliases':aliases}) == []
    assert all(r['source'] == 'previous_author_name' for r in aliases)
    with patch.object(m, 'dotenv_values', return_value={'S3_DATAPROC_BUCKET':'production'}), patch.object(m.boto3,'client') as client:
        with pytest.raises(SystemExit): m.main(['--env-file','.env.prod','--apply'])
        client.assert_not_called()


def test_adopt_database_verification_blocks_unrelated_changes():
    from copy import deepcopy
    from datetime import datetime,timezone,timedelta
    m = adopt_migration
    now = datetime.now(timezone.utc)
    before = dict(authors=[dict(new_author_id=aid,name=old,birth_year=1947,updated_at=now)
                           for aid,(old,new) in m.NAMES.items()],
                  aliases=[], histories=[dict(record_id=1,author_id=5103)],
                  official=[],speech_links=[dict(speech_id=7,speaker_id=1)])
    after = deepcopy(before)
    for row in after['authors']:
        row.update(name=m.NAMES[row['new_author_id']][1], updated_at=now+timedelta(seconds=1))
    after['aliases'] = [dict(r,id=i) for i,r in enumerate(m.missing_aliases(before))]
    m.verify_database(before,after)
    for field,change in [('speech_links',dict(speech_id=7,speaker_id=2)),
                         ('histories',dict(record_id=1,author_id=999))]:
        bad = deepcopy(after); bad[field]=[change]
        with pytest.raises(ValueError): m.verify_database(before,bad)
    after['authors'][0]['birth_year']=1900
    with pytest.raises(ValueError): m.verify_database(before,after)


jeffery_spec = importlib.util.spec_from_file_location(
    'add_jeffery_alias', path.parent/'20261213_add_jeffery_alias.py')
jeffery_migration = importlib.util.module_from_spec(jeffery_spec)
jeffery_spec.loader.exec_module(jeffery_migration)


def test_jeffery_alias_rerun_recognizes_existing_spelling():
    m=jeffery_migration
    assert m.needed({'aliases':[]})
    assert not m.needed({'aliases':[dict(author_id=5103,name=' jeffery kitingan ')]})
    assert m.needed({'aliases':[dict(author_id=999,name='JEFFERY KITINGAN')]})


def test_jeffery_alias_migration_blocks_production_before_clients():
    m=jeffery_migration
    with patch.object(m,'dotenv_values',return_value={'S3_DATAPROC_BUCKET':'production'}),patch.object(m.boto3,'client') as client:
        with pytest.raises(SystemExit):m.main(['--env-file','.env.prod','--apply'])
        client.assert_not_called()


suhaimi_spec=importlib.util.spec_from_file_location('consolidate_suhaimi',path.parent/'20261213_consolidate_suhaimi.py')
suhaimi_migration=importlib.util.module_from_spec(suhaimi_spec)
suhaimi_spec.loader.exec_module(suhaimi_migration)


def test_suhaimi_consolidation_requires_exact_audited_profiles():
    m=suhaimi_migration
    rows=[dict(new_author_id=m.KEEP,name=m.NAME,birth_year=1955,sex='m',ethnicity='bumiputera'),
          dict(new_author_id=m.OLD,name=m.ALIAS,birth_year=1955,sex='m',ethnicity='bumiputera')]
    m.validate_profiles(rows)
    m.validate_profiles([dict(rows[0],birth_year=1958)])
    with pytest.raises(ValueError):m.validate_profiles([rows[0],dict(rows[1],name='DIFFERENT PERSON')])
    with pytest.raises(ValueError):m.validate_profiles([rows[0],dict(rows[1],birth_year=1960)])
    with pytest.raises(ValueError):m.validate_profiles([rows[1]])


def test_suhaimi_migration_blocks_production_before_reading_source():
    m=suhaimi_migration
    with patch.object(m,'dotenv_values',return_value={'S3_DATAPROC_BUCKET':'production'}),patch.object(m.boto3,'client') as client:
        with pytest.raises(SystemExit):m.main(['--env-file','.env.prod','--apply'])
        client.assert_not_called()
