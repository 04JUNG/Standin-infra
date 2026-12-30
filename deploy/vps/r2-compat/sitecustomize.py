"""Limit the measured Expect/continue workaround to the configured R2 endpoint.

Loaded by Python's standard site hook through the deployment's PYTHONPATH.
No credentials, signatures, payloads, checksums, or TLS checks are changed.
"""
import os
from urllib.parse import urlsplit

endpoint = urlsplit(os.environ.get('AWS_ENDPOINT_URL_S3', ''))
if endpoint.scheme == 'https' and (endpoint.hostname or '').endswith('.r2.cloudflarestorage.com'):
    try:
        import botocore.session
    except ImportError:
        pass  # Auxiliary model interpreters do not necessarily include botocore.
    else:
        original_init = botocore.session.Session.__init__

        def remove_r2_expect(request, **kwargs):
            target = urlsplit(request.url)
            host = target.hostname or ''
            if target.scheme == 'https' and (host == endpoint.hostname or host.endswith('.' + endpoint.hostname)):
                request.headers.pop('Expect', None)

        def session_init(self, *args, **kwargs):
            original_init(self, *args, **kwargs)
            self.register('before-send.s3.PutObject', remove_r2_expect, unique_id='standin-r2-put')
            self.register('before-send.s3.UploadPart', remove_r2_expect, unique_id='standin-r2-part')

        botocore.session.Session.__init__ = session_init
