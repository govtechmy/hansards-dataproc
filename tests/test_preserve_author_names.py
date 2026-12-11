import importlib.util
from pathlib import Path
import pytest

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
