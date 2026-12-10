"""Archive one development source/report run, without replacing existing S3 keys."""
import hashlib
import json

DEV_BUCKET='my.gov.parlimen.hsd-dataproc-bucket-dev'
PREFIX='canonical/master/author_history_parliament'


def put_new_object(client,**kwargs):
    """Use a conditional PUT even with SDK models predating IfNoneMatch."""
    if not hasattr(client,'meta') or 'IfNoneMatch' in client.meta.service_model.operation_model('PutObject').input_shape.members:
        return client.put_object(**kwargs,IfNoneMatch='*')
    # This hook inserts the same signed HTTP precondition before request signing.
    # Do not substitute HEAD-then-PUT, which has an overwrite race.
    event='before-call.s3.PutObject'
    handler_id='parliament-report-if-none-match'
    def condition(params,**unused):
        params.setdefault('headers',{})['If-None-Match']='*'
    client.meta.events.register_first(event,condition,unique_id=handler_id)
    try:return client.put_object(**kwargs)
    finally:client.meta.events.unregister(event,unique_id=handler_id)


def upload_reports(client,bucket,run_id,source_bytes,summary,changes_bytes,exceptions_bytes):
    if bucket!=DEV_BUCKET:
        raise ValueError('Report uploads currently support the development bucket only')
    if hashlib.sha256(source_bytes).hexdigest()!=summary['input_sha256']:
        raise ValueError('Source changed since preview; refusing to archive a different file')
    if not run_id or any(c not in '0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz-_' for c in run_id):
        raise ValueError('Invalid run ID')
    source_key=f'{PREFIX}/source/{run_id}/official.csv'
    report_prefix=f'{PREFIX}/reports/{run_id}'
    content=[(source_key,source_bytes,'text/csv; charset=utf-8'),
             (report_prefix+'/changes.csv',changes_bytes,'text/csv; charset=utf-8'),
             (report_prefix+'/exceptions.csv',exceptions_bytes,'text/csv; charset=utf-8')]
    artifacts=[]
    for key,body,kind in content:
        digest=hashlib.sha256(body).hexdigest()
        put_new_object(client,Bucket=bucket,Key=key,Body=body,ContentType=kind,
                       Metadata={'sha256':digest})
        # Verify uploaded bytes, not just ETag (which need not be an MD5).
        stored=client.get_object(Bucket=bucket,Key=key)['Body'].read()
        if hashlib.sha256(stored).hexdigest()!=digest:
            raise ValueError('S3 content verification failed: '+key)
        artifacts.append({'key':key,'sha256':digest,'bytes':len(body)})
    final=dict(summary)
    final['no_writes']=[v for v in summary.get('no_writes',[]) if v!='S3']
    final['environment']='development'
    final['storage']={'status':'complete','run_id':run_id,'bucket':bucket,
                      'source_uri':f's3://{bucket}/{source_key}',
                      'reports_uri':f's3://{bucket}/{report_prefix}/','artifacts':artifacts}
    body=json.dumps(final,indent=2,default=str).encode()
    key=report_prefix+'/summary.json'
    # Summary is the completion marker and is written after all other artifacts.
    put_new_object(client,Bucket=bucket,Key=key,Body=body,ContentType='application/json',
                   Metadata={'sha256':hashlib.sha256(body).hexdigest()})
    stored=client.get_object(Bucket=bucket,Key=key)['Body'].read()
    if stored!=body:raise ValueError('S3 summary verification failed')
    return final
