import hashlib
import io
import json
from pathlib import Path
import sys
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from upload_reports import DEV_BUCKET,upload_reports,put_new_object

class FakeS3:
    def __init__(self):self.objects={};self.calls=[]
    def put_object(self,**kw):
        assert kw['Bucket']==DEV_BUCKET and kw['IfNoneMatch']=='*'
        if kw['Key'] in self.objects:raise RuntimeError('PreconditionFailed')
        self.calls.append(kw['Key']);self.objects[kw['Key']]=kw['Body']
    def get_object(self,**kw):return {'Body':io.BytesIO(self.objects[kw['Key']])}

class UploadTests(unittest.TestCase):
    source=b'YbName,Kawasan\nTest,Test\n'
    def summary(self):return {'mode':'preview_only','input_sha256':hashlib.sha256(self.source).hexdigest(),'no_writes':['api_author','api_author_history','api_author_history_parliament','S3']}
    def test_paths_integrity_and_summary_written_last(self):
        s=FakeS3();r=upload_reports(s,DEV_BUCKET,'run-1',self.source,self.summary(),b'changes\n',b'exceptions\n')
        self.assertEqual(len(s.calls),4)
        self.assertTrue(s.calls[0].endswith('/source/run-1/official.csv'))
        self.assertTrue(s.calls[-1].endswith('/reports/run-1/summary.json'))
        self.assertEqual(json.loads(s.objects[s.calls[-1]])['mode'],'preview_only')
        self.assertNotIn('S3',r['no_writes']);self.assertEqual(r['environment'],'development')
    def test_wrong_bucket_rejected_before_writes(self):
        s=FakeS3()
        with self.assertRaises(ValueError):upload_reports(s,'not-development','run-1',self.source,self.summary(),b'',b'')
        self.assertEqual(s.calls,[])
    def test_changed_source_rejected_before_writes(self):
        s=FakeS3()
        with self.assertRaises(ValueError):upload_reports(s,DEV_BUCKET,'run-1',b'different',self.summary(),b'',b'')
        self.assertEqual(s.calls,[])
    def test_existing_run_cannot_be_overwritten(self):
        s=FakeS3();upload_reports(s,DEV_BUCKET,'run-1',self.source,self.summary(),b'',b'')
        with self.assertRaises(RuntimeError):upload_reports(s,DEV_BUCKET,'run-1',self.source,self.summary(),b'',b'')
        self.assertEqual(len(s.calls),4)
    def test_failed_upload_does_not_publish_completion_summary(self):
        s=FakeS3();original=s.put_object
        def fail(**kw):
            if kw['Key'].endswith('/exceptions.csv'):raise RuntimeError('network failure')
            original(**kw)
        s.put_object=fail
        with self.assertRaises(RuntimeError):upload_reports(s,DEV_BUCKET,'run-1',self.source,self.summary(),b'',b'')
        self.assertFalse(any(k.endswith('/summary.json') for k in s.objects))

    def test_legacy_sdk_uses_http_precondition_and_cleans_up_hook(self):
        from types import SimpleNamespace
        class Events:
            handler=None
            def register_first(self,event,handler,unique_id):self.handler=handler
            def unregister(self,event,unique_id):self.handler=None
        events=Events()
        class Legacy:
            meta=SimpleNamespace(events=events,service_model=SimpleNamespace(operation_model=lambda name:SimpleNamespace(input_shape=SimpleNamespace(members={}))))
            def put_object(self,**kwargs):
                self.params={'headers':{}}
                events.handler(self.params)
                self.kwargs=kwargs
        client=Legacy();put_new_object(client,Bucket=DEV_BUCKET,Key='test',Body=b'test')
        self.assertEqual(client.params['headers']['If-None-Match'],'*')
        self.assertNotIn('IfNoneMatch',client.kwargs)
        self.assertIsNone(events.handler)
