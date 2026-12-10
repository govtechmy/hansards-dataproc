import hashlib
import io
from pathlib import Path
import sys
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from import_members import find_latest_official_csv,read_official_csv,verify_official_source,read_members
from upload_reports import DEV_BUCKET,PREFIX

class SourceS3:
    def __init__(self):
        self.old=PREFIX+'/source/old/official.csv';self.new=PREFIX+'/source/new/official.csv'
        self.body=b'YbName,Kawasan,TahunKehaliran,Pru,jawatan\nAhmad,Test,1970-01-01,14,AHLI DEWAN\n'
        self.etag='version-1';self.requested=[]
    def get_paginator(self,name):return self
    def paginate(self,**kw):
        assert kw['Bucket']==DEV_BUCKET
        yield {'Contents':[{'Key':self.old,'LastModified':1,'Size':50}]}
        yield {'Contents':[{'Key':self.new,'LastModified':2,'Size':50},{'Key':PREFIX+'/source/ignored.txt','LastModified':3,'Size':50}]}
    def get_object(self,**kw):
        self.requested.append(kw['Key']);return {'Body':io.BytesIO(self.body),'ETag':self.etag}
    def head_object(self,**kw):return {'ETag':self.etag}

class SourceTests(unittest.TestCase):
    def test_default_reads_newest_s3_official_across_pages(self):
        s=SourceS3();key=find_latest_official_csv(s,DEV_BUCKET);raw,meta=read_official_csv(s,DEV_BUCKET,key)
        self.assertEqual(s.requested,[s.new]);self.assertEqual(meta['sha256'],hashlib.sha256(raw).hexdigest())
        rows,issues=read_members(raw);self.assertEqual(len(rows),1);self.assertEqual(issues,[])
    def test_explicit_key_pins_source(self):
        s=SourceS3();read_official_csv(s,DEV_BUCKET,s.old)
        self.assertEqual(s.requested,[s.old])
    def test_wrong_bucket_rejected(self):
        with self.assertRaises(ValueError):find_latest_official_csv(SourceS3(),'production')
    def test_local_filename_not_accepted_as_source_key(self):
        with self.assertRaises(ValueError):read_official_csv(SourceS3(),DEV_BUCKET,'data/local.csv')
    def test_changed_s3_version_blocks_application(self):
        s=SourceS3();_,meta=read_official_csv(s,DEV_BUCKET,s.new)
        verify_official_source(s,meta);s.etag='version-2'
        with self.assertRaises(ValueError):verify_official_source(s,meta)

    def test_reader_uses_supplied_client_without_creating_credentials(self):
        from unittest.mock import patch
        s=SourceS3()
        with patch('boto3.client',side_effect=AssertionError('reader must not create clients')):
            read_official_csv(s,DEV_BUCKET,s.new)
        self.assertEqual(s.requested,[s.new])
