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
