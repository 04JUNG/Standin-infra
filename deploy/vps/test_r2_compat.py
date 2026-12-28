import os
from pathlib import Path
import runpy
import types
import unittest
from unittest.mock import patch


class CompatTest(unittest.TestCase):
    def load(self,endpoint):
        class Session:
            def __init__(self):self.events={}
            def register(self,event,handler,**kwargs):self.events[event]=handler
        original=Session.__init__
        module=types.ModuleType('botocore.session');module.Session=Session
        package=types.ModuleType('botocore');package.session=module
        with patch.dict('sys.modules',{'botocore':package,'botocore.session':module}),patch.dict(os.environ,{'AWS_ENDPOINT_URL_S3':endpoint}):
            runpy.run_path(str(Path(__file__).parent/'r2-compat'/'sitecustomize.py'))
        return Session,original

    def test_only_r2_upload_expect_is_removed(self):
        host='a'*32+'.r2.cloudflarestorage.com'
        Session,_=self.load('https://'+host)
        handler=Session().events['before-send.s3.UploadPart']
        for prefix in ('','bucket.'):
            request=types.SimpleNamespace(url='https://'+prefix+host+'/object',headers={'Expect':'100-continue','Authorization':'dummy','Content-Length':'8'})
            handler(request)
            self.assertEqual(request.headers,{'Authorization':'dummy','Content-Length':'8'})
        for url in ('https://storage.example.invalid/x','http://'+host+'/x','https://'+host+'.invalid/x'):
            request=types.SimpleNamespace(url=url,headers={'Expect':'100-continue'})
            handler(request)
            self.assertIn('Expect',request.headers)

    def test_non_r2_deployment_keeps_sdk_unchanged(self):
        Session,original=self.load('https://storage.example.invalid')
        self.assertIs(Session.__init__,original)


if __name__=='__main__':unittest.main()
