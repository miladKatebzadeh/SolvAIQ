"""Fixed HTTPS contract to a deployment-owned restricted restart gateway.

No Docker socket, arbitrary tools, shell, or direct Docker mutation API.
A non-matching response is an unknown outcome, not proof of no action.
"""
import json
import time
from urllib.parse import urlsplit

import requests
from django.conf import settings
from opshub_mcp.live_config import origin
from .remediation_provider import Endpoint, ProviderError, _unique, HEX

MAX_RESPONSE=4096


def endpoint():
    try:
        url=origin(settings.OPSHUB_REMEDIATION_GATEWAY_URL)
        if urlsplit(url).path or urlsplit(url).scheme!='https':
            raise ValueError
        token=settings.OPSHUB_REMEDIATION_GATEWAY_TOKEN
        ca=settings.OPSHUB_REMEDIATION_GATEWAY_CA_FILE
        if (not isinstance(token,str) or not 1<=len(token)<=4096
                or not all(33<=ord(c)<=126 for c in token)
                or not isinstance(ca,str) or len(ca)>1024):
            raise ValueError
        return Endpoint(url,token,ca)
    except (ValueError,TypeError,AttributeError):
        raise ProviderError('Dedicated restart gateway configuration is unavailable.') from None


def submit(ep, envelope):
    """One outbound submission; never retry and never infer actual completion."""
    started=time.monotonic()
    try:
        with requests.Session() as session:
            session.trust_env=False
            with session.post(ep.url+'/v1/restart',json=envelope,
                    headers={'Authorization':'Bearer '+ep.token,'Accept':'application/json',
                        'Accept-Encoding':'identity','Idempotency-Key':envelope['request_id']},
                    allow_redirects=False,stream=True,timeout=(3,3),
                    verify=ep.ca_file or True) as response:
                if (response.status_code!=202
                        or response.headers.get('Content-Encoding','identity').lower()!='identity'
                        or not 0<=int(response.headers.get('Content-Length','0'))<=MAX_RESPONSE):
                    return 'unknown'
                body=bytearray()
                for chunk in response.iter_content(chunk_size=1024):
                    if len(body)+len(chunk)>MAX_RESPONSE or time.monotonic()-started>8:
                        return 'unknown'
                    body.extend(chunk)
                if time.monotonic()-started>8:
                    return 'unknown'
        reply=json.loads(body.decode('utf-8'),object_pairs_hook=_unique)
        if reply=={'request_id':envelope['request_id'],'status':'accepted'}:
            return 'acknowledged'
    except (requests.RequestException,ValueError,OSError,TypeError,RecursionError):
        pass
    return 'unknown'
