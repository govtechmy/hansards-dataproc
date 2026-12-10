import sys
from pathlib import Path
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from load_history import prepare_history,describe_changes
from import_members import build_preview

class LoadTests(unittest.TestCase):
    def row(self,**kw):
        r=dict(author_id=1,name='Ahmad',birth_date='1970-01-01',term=14,area_id=10,
               constituency_name='Test',role=None,source_rows=[2],
               source_row={'YbName':'Ahmad','TahunKehaliran':'1970-01-01','Kawasan':'Test','Pru':'14','jawatan':'\\N'})
        r.update(kw);return r
    def existing(self,r,id=7):return dict(r,id=id,source_occurrence=1)
    def test_identical_rerun_is_unchanged(self):
        plan,_=prepare_history([self.row()],[self.existing(self.row())]);self.assertEqual(plan[0]['action'],'unchanged')
    def test_later_author_resolution_updates_same_source_record(self):
        plan,_=prepare_history([self.row()],[self.existing(self.row(author_id=None))])
        self.assertEqual(plan[0]['action'],'update');self.assertEqual(plan[0]['existing_id'],7)
    def test_identical_source_duplicates_are_preserved_and_rerunnable(self):
        rows=[self.row(),self.row(source_rows=[3])]
        plan,_=prepare_history(rows,[])
        self.assertEqual([r['source_occurrence'] for r in plan],[1,2])
        replay,_=prepare_history(rows,[dict(r,id=i+1) for i,r in enumerate(plan)])
        self.assertEqual([r['action'] for r in replay],['unchanged','unchanged'])
    def test_source_variants_not_combined_even_with_same_mapping(self):
        other=self.row(name='YB Ahmad',source_row=dict(self.row()['source_row'],YbName='YB Ahmad'))
        self.assertEqual(len(prepare_history([self.row(),other],[])[0]),2)
    def test_unresolved_rows_are_stored_without_author(self):
        plan,_=prepare_history([self.row(author_id=None)],[])
        self.assertEqual(plan[0]['action'],'insert');self.assertIsNone(plan[0]['author_id'])
    def test_later_ambiguity_does_not_clear_mapping(self):
        plan,_=prepare_history([self.row(author_id=None,area_id=None)],[self.existing(self.row())])
        self.assertEqual(plan[0]['author_id'],1);self.assertEqual(plan[0]['area_id'],10)
    def test_conflicting_existing_mapping_is_held(self):
        plan,issues=prepare_history([self.row(author_id=2)],[self.existing(self.row())])
        self.assertEqual(plan[0]['author_id'],1);self.assertEqual(issues[0]['issue'],'existing_mapping_conflict')
    def test_reordering_distinct_rows_does_not_duplicate(self):
        a=self.row();b=self.row(source_row=dict(a['source_row'],jawatan='MENTERI TEST'),role='MENTERI TEST')
        old=[dict(r,id=i+1) for i,r in enumerate(prepare_history([a,b],[])[0])]
        self.assertTrue(all(r['action']=='unchanged' for r in prepare_history([b,a],old)[0]))
    def test_source_correction_is_new_claim_old_record_retained(self):
        old=self.existing(self.row());r=self.row(source_row=dict(self.row()['source_row'],TahunKehaliran='1971-01-01'),birth_date='1971-01-01')
        plan,issues=prepare_history([r],[old])
        self.assertEqual(plan[0]['action'],'insert');self.assertEqual(issues[0]['issue'],'existing_record_absent_from_input')
    def test_absent_duplicate_is_not_deleted(self):
        old=[dict(r,id=i+1) for i,r in enumerate(prepare_history([self.row(),self.row()],[])[0])]
        plan,issues=prepare_history([self.row()],old)
        self.assertEqual(len(plan),1);self.assertEqual(len(issues),1)
    def test_impossible_birth_raw_value_preserved(self):
        db={'authors':[{'new_author_id':1,'name':'AHMAD ALI','birth_year':1970}],'histories':[],
            'areas':[{'id':10,'name':'Test','type':'parlimen'}],
            'cycles':[{'house':0,'term':14,'start_date':'2018-07-16','end_date':'2022-10-07'}],'official':[]}
        raw={'YbName':'Ahmad Ali','TahunKehaliran':'2021-08-18','Kawasan':'Test','Pru':'14','jawatan':'AHLI DEWAN'}
        result=build_preview([(2,raw)],db)
        self.assertEqual(result['rows'][0]['source_row'],raw)
        self.assertIsNone(result['rows'][0]['birth_date'])
    def test_unmatched_identity_still_produces_source_row(self):
        db={'authors':[],'histories':[],'areas':[],'cycles':[],'official':[]}
        raw={'YbName':'Ahmad Ali','TahunKehaliran':'1970-01-01','Kawasan':'Test','Pru':'14','jawatan':'AHLI DEWAN'}
        result=build_preview([(2,raw)],db)
        self.assertEqual(len(result['rows']),1);self.assertIsNone(result['rows'][0]['author_id'])

    def test_audit_does_not_clear_stored_mapping(self):
        raw={'YbName':'Ahmad Ali','TahunKehaliran':'1970-01-01','Kawasan':'Test','Pru':'14','jawatan':'AHLI DEWAN'}
        old=self.existing(self.row(name='Ahmad Ali',role='AHLI DEWAN',source_row=raw))
        db={'authors':[{'new_author_id':1,'name':'AHMAD ALI','birth_year':1970}],'histories':[],
            'areas':[{'id':10,'name':'Test','type':'parlimen'}],
            'cycles':[{'house':0,'term':14,'start_date':'2018-07-16','end_date':'2022-10-07'}],'official':[old]}
        r=build_preview([(2,raw)],db)
        self.assertEqual(r['rows'][0]['author_id'],1)
        self.assertIsNone(r['mapping_audit'][0]['validated_author_id'])
        self.assertEqual(r['validation'][0],{'resolved':0,'unresolved':1})
    def test_different_author_ids_across_terms_are_flagged(self):
        raw={'YbName':'Ahmad Ali','TahunKehaliran':'1970-01-01','Kawasan':'Test','Pru':'14','jawatan':'AHLI DEWAN'}
        db={'authors':[{'new_author_id':i,'name':'AHMAD ALI','birth_year':1970} for i in [1,2]],
            'histories':[{'record_id':11,'author_id':1,'area_id':10,'start_date':'2018-05-09','end_date':'2022-10-10','exec_posts':None},
                         {'record_id':12,'author_id':2,'area_id':10,'start_date':'2022-11-19','end_date':None,'exec_posts':None}],
            'areas':[{'id':10,'name':'Test','type':'parlimen'}],
            'cycles':[{'house':0,'term':14,'start_date':'2018-07-16','end_date':'2022-10-07'},
                      {'house':0,'term':15,'start_date':'2022-12-19','end_date':'2026-12-08'}], 'official':[]}
        r=build_preview([(2,raw),(3,dict(raw,Pru='15'))],db)
        self.assertTrue(any(x['issue']=='cross_term_author_id_conflict' for x in r['exceptions']))

    def test_changes_report_uses_one_format_before_and_after_commit(self):
        rows=prepare_history([self.row()],[self.existing(self.row(author_id=None))])[0]
        preview=describe_changes(rows)
        committed=describe_changes(rows,applied=True)
        self.assertEqual(preview[0]['old_value'],None)
        self.assertEqual(preview[0]['new_value'],1)
        self.assertEqual(preview[0]['applied'],'No')
        self.assertEqual(committed[0]['applied'],'Yes')
        self.assertEqual({k:v for k,v in preview[0].items() if k!='applied'},
                         {k:v for k,v in committed[0].items() if k!='applied'})
    def test_unchanged_records_not_reported_as_changes(self):
        rows=prepare_history([self.row()],[self.existing(self.row())])[0]
        self.assertEqual(describe_changes(rows,applied=True),[])
