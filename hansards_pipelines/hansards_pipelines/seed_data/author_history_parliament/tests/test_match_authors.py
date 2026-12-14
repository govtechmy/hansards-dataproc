import sys
from datetime import date
from pathlib import Path
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from match_authors import Matcher,name_key

class MatchTests(unittest.TestCase):
    def matcher(self,authors=None,histories=None,areas=None):
        return Matcher(authors or [{'new_author_id':1,'name':'AHMAD BIN ALI','birth_year':1970}],histories or [],
            areas or [{'id':10,'name':'P.001 Test','type':'parlimen'}],
            [{'house':0,'term':14,'start_date':date(2018,7,16),'end_date':date(2022,10,7)}])
    def row(self,name='YB Dato Ahmad bin Ali',birth='1970-01-01',area='Test'):
        return {'YbName':name,'TahunKehaliran':birth,'Kawasan':area,'Pru':'14','jawatan':'AHLI DEWAN'}
    def history(self,aid=1,area=10,start='2018-05-09',end=None,marker=None):
        return {'record_id':99,'author_id':aid,'area_id':area,'start_date':start,'end_date':end,'exec_posts':marker}
    def test_constituency_not_required_for_unique_name(self):
        self.assertEqual(self.matcher(histories=[self.history(area=999)]).match_person([self.row(area='Unknown')])[0],1)
    def test_title_punctuation_and_military_titles(self):
        self.assertEqual(name_key('YB Sen.Tuan Liew Chin Tong'),'LIEW CHIN TONG')
        self.assertEqual(name_key('YB Mejar Jeneral Dato Seri Jamil Khir Baharom'),'JAMIL KHIR BAHAROM')
        self.assertEqual(name_key('YB Datin Paduka Dr. Tan Yee Kew'),'TAN YEE KEW')
        self.assertEqual(name_key('YB Dato Dr.Haji Ismail'),'ISMAIL')

    def test_genuine_name_component_not_stripped(self):
        self.assertIn('RAJA',name_key('YB Dato Raja Ahmad'))
    def test_duplicate_names_use_unique_membership_support(self):
        aa=[{'new_author_id':i,'name':'AHMAD ALI','birth_year':1970} for i in [1,2]]
        self.assertEqual(self.matcher(aa,[self.history()]).match_person([self.row()])[0],1)
        self.assertIsNone(self.matcher(aa).match_person([self.row()])[0])
    def test_birth_conflict_does_not_block_strong_identity(self):
        self.assertEqual(self.matcher(histories=[self.history()]).match_person([self.row(birth='1971-01-01')])[0],1)
    def test_derived_history_cannot_disambiguate_duplicate(self):
        aa=[{'new_author_id':i,'name':'AHMAD ALI','birth_year':1970} for i in [1,2]]
        self.assertIsNone(self.matcher(aa,[self.history(marker='derived_years_mentioned')]).match_person([self.row()])[0])
    def test_historical_area_ids_need_supported_period(self):
        ar=[{'id':i,'name':'P.001 Test','type':'parlimen'} for i in [10,11]]
        self.assertEqual(self.matcher(histories=[self.history()],areas=ar).match_area(self.row(),1)[0],10)
        self.assertIsNone(self.matcher(areas=ar).match_area(self.row(),1)[0])
    def test_supported_existing_official_alias_reused(self):
        m=self.matcher();m.official[1]=[{'id':7,'author_id':1,'term':14,'area_id':10,'constituency_name':'Test'}]
        self.assertEqual(m.match_area(self.row(),1)[0],10)
    def test_missing_person_is_only_a_candidate_no_id_allocated(self):
        aid,status,_=self.matcher().match_person([self.row(name='ZEBRA QUILL')])
        self.assertIsNone(aid);self.assertEqual(status,'new_author_candidate')

    def test_unique_name_without_history_remains_unresolved(self):
        aid,status,_=self.matcher().match_person([self.row()])
        self.assertIsNone(aid);self.assertEqual(status,'no_pru_overlap')
    def test_nonoverlapping_history_rejected_even_for_exact_name(self):
        self.assertIsNone(self.matcher(histories=[self.history(start='2022-11-19')]).match_person([self.row()])[0])
    def test_missing_cycle_rejected(self):
        m=self.matcher(histories=[self.history()]);m.cycles.clear()
        self.assertIsNone(m.match_person([self.row()])[0])
    def test_unverified_derived_rejected(self):
        m=self.matcher(histories=[self.history(marker='unverified_derived_years_mentioned')])
        self.assertIsNone(m.match_person([self.row()])[0])
    def test_verified_derived_temporal_fallback_is_labelled(self):
        m=self.matcher(histories=[self.history(area=-111,marker='derived_years_mentioned')])
        aid,status,_=m.match_person([self.row()])
        self.assertEqual(aid,1);self.assertEqual(status,'matched_name_pru_derived')
    def test_stored_official_link_cannot_validate_itself(self):
        m=self.matcher()
        m.official[1]=[{'id':7,'author_id':1,'term':14,'area_id':10,'constituency_name':'Test'}]
        self.assertIsNone(m.match_person([self.row()])[0])
    def test_each_requested_term_needs_support(self):
        m=self.matcher(histories=[self.history(start='2018-05-09',end='2020-01-01')])
        self.assertIsNone(m.match_person([self.row(),dict(self.row(),Pru='15')])[0])

class ShortNameTests(unittest.TestCase):
    matcher = MatchTests.matcher
    row = MatchTests.row
    history = MatchTests.history
    pairs = [('Mustapha Mohd Yunus Sakmud', 'MUSTAPHA SAKMUD'),
             ('Wahab Dollah', 'ABDUL WAHAB BIN HAJI DOLAH'),
             ('Christina Liew Chin Jin', 'LIEW CHIN JIN'),
             ('Mohd Radzi Md Jidin', 'RADZI JIDIN')]

    def make_matcher(self, canonical, **history):
        return self.matcher([{'new_author_id': 1, 'name': canonical, 'birth_year': 1970}],
                            [self.history(**history)])

    def test_four_real_name_variations_need_birth_and_dated_membership(self):
        for source, canonical in self.pairs:
            with self.subTest(source=source):
                aid, status, candidates = self.make_matcher(canonical).match_person([self.row(name=source)])
                self.assertEqual(aid, 1)
                self.assertEqual(status, 'matched_membership_pru')
                self.assertTrue(candidates[0]['short_name'])
                self.assertTrue(candidates[0]['birth_agrees'])
                self.assertTrue(candidates[0]['history_ids'])

    def test_short_name_does_not_match_without_birthday(self):
        for source, canonical in self.pairs:
            for birth in ('', '1971-01-01'):
                with self.subTest(source=source, birth=birth):
                    self.assertIsNone(self.make_matcher(canonical).match_person([self.row(name=source, birth=birth)])[0])

    def test_short_name_requires_constituency_membership(self):
        for source, canonical in self.pairs:
            self.assertIsNone(self.make_matcher(canonical).match_person([self.row(name=source, area='Unknown')])[0])

    def test_derived_and_nonoverlapping_history_cannot_support_short_names(self):
        for source, canonical in self.pairs:
            for history in ({'marker': 'derived_years_mentioned'},
                            {'marker': 'unverified_derived_years_mentioned'},
                            {'start': '2023-01-01'}):
                with self.subTest(source=source, history=history):
                    self.assertIsNone(self.make_matcher(canonical, **history).match_person([self.row(name=source)])[0])

    def test_two_qualifying_people_remain_ambiguous(self):
        aa = [{'new_author_id': i, 'name': 'RADZI JIDIN', 'birth_year': 1970} for i in (1, 2)]
        matcher = self.matcher(aa, [self.history(aid=1), dict(self.history(aid=2), record_id=100)])
        self.assertIsNone(matcher.match_person([self.row(name='Mohd Radzi Md Jidin')])[0])

    def test_name_parts_do_not_allow_arbitrary_substitutions_or_reordering(self):
        from match_authors import short_name_matches
        for left, right in [('Wahab Dollah', 'Wahab Dollam'), ('Radzi Jidin', 'Jidin Radzi'),
                            ('Ali', 'Ali Ahmad'), ('M Ali', 'Mohd M Ali'),
                            ('Wahabb Dollah', 'Wahab Dolah')]:
            with self.subTest(left=left, right=right):
                self.assertFalse(short_name_matches(left.upper(), right.upper()))


class RetainedIdentityTests(MatchTests):
    def test_inactive_exact_name_does_not_hide_supported_variant(self):
        authors = [dict(new_author_id=1, name='MUJAHID YUSOF', birth_year=1970),
                   dict(new_author_id=2, name='MUJAHID YUSOF RAWA', birth_year=1970)]
        histories = [self.history(aid=1, start='2023-01-01'),
                     dict(self.history(aid=2), record_id=100)]
        aid, status, _ = self.matcher(authors, histories).match_person([self.row(name='MUJAHID YUSOF')])
        self.assertEqual((aid, status), (2, 'matched_membership_pru'))

    def test_variant_fallback_needs_birth_and_dated_constituency(self):
        authors = [dict(new_author_id=1, name='MUJAHID YUSOF', birth_year=1970),
                   dict(new_author_id=2, name='MUJAHID YUSOF RAWA', birth_year=1970)]
        for birth, area, marker in [('', 10, None), ('1971-01-01', 10, None),
                                    ('1970-01-01', 999, None),
                                    ('1970-01-01', 10, 'derived_years_mentioned')]:
            with self.subTest(birth=birth, area=area, marker=marker):
                histories = [self.history(aid=1, start='2023-01-01'),
                             dict(self.history(aid=2, area=area, marker=marker), record_id=100)]
                self.assertIsNone(self.matcher(authors, histories).match_person([
                    self.row(name='MUJAHID YUSOF', birth=birth)])[0])

    def test_two_supported_variants_remain_unresolved(self):
        authors = [dict(new_author_id=1, name='MUJAHID YUSOF', birth_year=1970),
                   dict(new_author_id=2, name='MUJAHID YUSOF RAWA', birth_year=1970),
                   dict(new_author_id=3, name='MUJAHID YUSOF AHMAD', birth_year=1970)]
        histories = [self.history(aid=1, start='2023-01-01'),
                     dict(self.history(aid=2), record_id=100),
                     dict(self.history(aid=3), record_id=101)]
        self.assertIsNone(self.matcher(authors, histories).match_person([
            self.row(name='MUJAHID YUSOF')])[0])

    def test_patronymic_variant_keeps_full_name_and_avoids_single_name(self):
        from match_authors import name_variants
        keys = name_variants('M. KULASEGARAN A/L V. MURUGESON')
        self.assertIn('M KULASEGARAN', keys)
        self.assertIn('M KULASEGARAN A L V MURUGESON', keys)
        self.assertNotIn('ALI', name_variants('ALI A/P AHMAD'))

    def test_dated_membership_disambiguates_kulasegaran(self):
        authors = [dict(new_author_id=1, name='M KULA SEGARAN', birth_year=1970),
                   dict(new_author_id=2, name='M. KULASEGARAN A/L V. MURUGESON', birth_year=1970)]
        histories = [self.history(aid=1, marker='derived_years_mentioned'),
                     dict(self.history(aid=2), record_id=100)]
        self.assertEqual(self.matcher(authors, histories).match_person([
            self.row(name='M. KULASEGARAN')])[:2], (2, 'matched_membership_pru'))


class LinkMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import importlib.util
        path = Path(__file__).resolve().parents[5]/'data_migrations/20261214_correct_parliament_links.py'
        spec = importlib.util.spec_from_file_location('correct_parliament_links_test', path)
        cls.migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.migration)

    def fixture(self):
        db = dict(authors=[], histories=[], areas=[dict(id=10, name='P.001 Test', type='parlimen')],
                  cycles=[dict(house=0, term=term, start_date=date(year, 1, 1), end_date=date(year+4, 12, 31))
                          for term, year in [(13, 2013), (14, 2018), (15, 2023)]],
                  official=[], aliases=[])
        names = [(21627, 'M KULA SEGARAN'), (3383, 'M. KULASEGARAN A/L V. MURUGESON'),
                 (21772, 'ABD LATIFF AHMAD'), (3512, 'ABDUL LATIFF BIN AHMAD'),
                 (21023, 'MUJAHID YUSOF'), (2990, 'MUJAHID YUSOF RAWA')]
        db['authors'] = [dict(new_author_id=aid, name=name, birth_year=1970) for aid, name in names]
        for old, target, terms in self.migration.CORRECTIONS:
            db['histories'].append(dict(author_id=target, record_id=target, area_id=10,
                                        start_date='2013-01-01', end_date=None, exec_posts=None))
            for term, count in terms.items():
                for i in range(count):
                    raw = dict(YbName=dict(names)[old], Pru=str(term), Kawasan='Test',
                               TahunKehaliran='1970-01-01', jawatan=f'Role {i}')
                    db['official'].append(dict(id=len(db['official'])+1, author_id=old, term=term,
                                               source_row=raw, area_id=10, constituency_name='Test'))
        indexed = [(i, row['source_row']) for i, row in enumerate(db['official'], 2)]
        return db, indexed

    def test_fourteen_links_and_identical_rerun_without_mutating_references(self):
        from copy import deepcopy
        db, indexed = self.fixture()
        before = deepcopy(db)
        changes = self.migration.plan_links(db, indexed)
        self.assertEqual(db, before)
        self.assertEqual(len(changes), 14)
        updates = {row['record_id']: row['new_value'] for row in changes}
        for row in db['official']:
            row['author_id'] = updates[row['id']]
        self.assertEqual(self.migration.plan_links(db, indexed), [])

    def test_missing_source_claim_or_dated_history_blocks_migration(self):
        db, indexed = self.fixture()
        with self.assertRaises(ValueError):
            self.migration.plan_links(db, indexed[:-1])
        db['histories'] = []
        with self.assertRaises(ValueError):
            self.migration.plan_links(db, indexed)


    def test_existing_target_claims_are_not_included_in_correction(self):
        from copy import deepcopy
        db, indexed = self.fixture()
        extra = deepcopy(next(row for row in db['official'] if row['author_id'] == 21023))
        extra.update(id=100, author_id=2990)
        extra['source_row']['YbName'] = 'MUJAHID YUSOF RAWA'
        db['official'].append(extra)
        indexed.append((100, extra['source_row']))
        changes = self.migration.plan_links(db, indexed)
        self.assertEqual(len(changes), 14)
        self.assertNotIn(100, {row['record_id'] for row in changes})


import importlib.util
import json
from pathlib import Path
import unittest

import pandas as pd

CONSOLIDATION_PATH = Path(__file__).resolve().parents[5]/'data_migrations/20261214_consolidate_parliament_authors.py'
spec = importlib.util.spec_from_file_location('consolidate_parliament_authors_test', CONSOLIDATION_PATH)
consolidation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(consolidation)


class ConsolidationTests(unittest.TestCase):
    def profiles(self):
        return [dict(new_author_id=aid, name=name, birth_year=str(consolidation.BIRTHS[consolidation.PAIRS.get(aid, aid)]),
                     sex='m', ethnicity='indian' if aid in (3383, 21627) else 'bumiputera')
                for aid, name in consolidation.ORIGINAL_NAMES.items()]

    def test_embedded_ids_change_without_changing_history_ids_or_original_labels(self):
        before = {'speeches': [dict(author_id=21627, speaker='Tuan M. Kulasegaran', speaker_id=3443,
                                    speech='The number 21627 is part of this speech.'),
                               dict(author_id='21023', author='Mujahid', index=21023),
                               dict(speaker=21772, author='Abd Latiff'),
                               dict(author_id=999, speaker_id=21627)]}
        raw = json.dumps(before)
        revised, counts = consolidation.patch_json(raw)
        expected = json.loads(raw)
        expected['speeches'][0]['author_id'] = 3383
        expected['speeches'][1]['author_id'] = '2990'
        expected['speeches'][2]['speaker'] = 3512
        self.assertEqual(json.loads(revised), expected)
        self.assertEqual(dict(counts), {21627: 1, 21023: 1, 21772: 1})
        self.assertEqual(consolidation.patch_json(revised), (revised, {}))

    def test_double_encoded_json_is_preserved(self):
        raw = json.dumps(json.dumps([dict(new_author_id=21023)]))
        revised, counts = consolidation.patch_json(raw)
        self.assertIsInstance(json.loads(revised), str)
        self.assertEqual(json.loads(json.loads(revised)), [dict(new_author_id=2990)])

    def test_csv_consolidation_is_repeatable_and_preserves_history_record_ids(self):
        authors = pd.DataFrame(self.profiles()).astype(str)
        revised = consolidation.patch_csv(authors, consolidation.KEYS[0])
        self.assertEqual(set(revised.new_author_id.astype(int)), set(consolidation.NAMES))
        self.assertEqual(revised.set_index(revised.new_author_id.astype(int)).name.to_dict(), consolidation.NAMES)
        pd.testing.assert_frame_equal(revised, consolidation.patch_csv(revised, consolidation.KEYS[0]))
        history = pd.DataFrame([dict(record_id=str(rid), author_id=str(aid), author_name='Previous',
                                     start_date='2000-01-01', end_date='2012-12-31', exec_posts='derived_years_mentioned')
                                for aid, records in consolidation.OLD_HISTORIES.items() for rid in records])
        updated = consolidation.patch_csv(history, consolidation.KEYS[2])
        self.assertEqual(list(history.record_id), list(updated.record_id))
        for field in ('start_date', 'end_date', 'exec_posts'):
            self.assertEqual(list(history[field]), list(updated[field]))
        self.assertEqual(set(updated.author_id.astype(int)), set(consolidation.NAMES))
        pd.testing.assert_frame_equal(updated, consolidation.patch_csv(updated, consolidation.KEYS[2]))

    def test_unexpected_birth_or_history_blocks_consolidation(self):
        authors = self.profiles()
        authors[0]['birth_year'] = '1900'
        with self.assertRaises(ValueError):
            consolidation.validate_profiles(authors)
        history = pd.DataFrame([dict(record_id='999', author_id='21023')])
        with self.assertRaises(ValueError):
            consolidation.patch_csv(history, consolidation.KEYS[2])

    def test_previous_names_remain_aliases(self):
        state = dict(authors=self.profiles(), aliases=[], official=[])
        aliases = consolidation.expected_aliases(state)
        self.assertEqual(set(aliases), {(2990, 'MUJAHID BIN YUSOF'),
                                      (3383, 'M KULA SEGARAN'), (3383, 'M. KULASEGARAN A/L V. MURUGESON'),
                                      (3512, 'ABD LATIFF AHMAD'), (3512, 'ABDUL LATIFF BIN AHMAD')})
        state['aliases'] = [dict(author_id=aid, name=name) for aid, name in aliases]
        self.assertEqual(consolidation.expected_aliases(state), [])
