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
