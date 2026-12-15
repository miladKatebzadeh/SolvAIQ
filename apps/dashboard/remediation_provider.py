"""Dedicated read-only Docker inspection client. No mutation method exists."""
from dataclasses import dataclass, field
import json
import re
import time
from datetime import datetime
from urllib.parse import urlsplit

import requests
from django.conf import settings
from opshub_mcp.live_config import origin

MAX_BYTES = 1024 * 1024
MAX_SECONDS = 8
HEX = re.compile(r'[a-f0-9]{64}\Z')
STATES = ('created','running','paused','restarting','removing','exited','dead')


class ProviderError(ValueError):
    pass


@dataclass(frozen=True)
class Endpoint:
    url: str
    token: str = field(repr=False)
    ca_file: str = ''


def endpoint():
    try:
        url=origin(settings.OPSHUB_REMEDIATION_PREFLIGHT_URL)
        parsed=urlsplit(url)
        if parsed.path or parsed.scheme!='https':
            raise ValueError
        token=settings.OPSHUB_REMEDIATION_PREFLIGHT_TOKEN
        ca=settings.OPSHUB_REMEDIATION_PREFLIGHT_CA_FILE
        if (not isinstance(token,str) or not 1<=len(token)<=4096
                or not all(33<=ord(c)<=126 for c in token)
                or not isinstance(ca,str) or len(ca)>1024):
            raise ValueError
        return Endpoint(url,token,ca)
    except (ValueError,TypeError,AttributeError):
        raise ProviderError('Dedicated HTTPS inspection configuration is unavailable.') from None


def _unique(pairs):
    obj={}
    for key,value in pairs:
        if key in obj:
            raise ValueError
        obj[key]=value
    return obj


def _get(ep,cid):
    if not isinstance(cid,str) or not HEX.fullmatch(cid):
        raise ProviderError('Invalid exact container identity.')
    started=time.monotonic()
    try:
        with requests.Session() as session:
            session.trust_env=False
            with session.get(ep.url+'/containers/'+cid+'/json',
                    headers={'Accept':'application/json','Accept-Encoding':'identity',
                             'Authorization':'Bearer '+ep.token},
                    allow_redirects=False,stream=True,timeout=(3,3),
                    verify=ep.ca_file or True) as response:
                if (response.status_code!=200
                        or response.headers.get('Content-Encoding','identity').lower()!='identity'):
                    raise ValueError
                length=int(response.headers.get('Content-Length','0'))
                if not 0<=length<=MAX_BYTES:
                    raise ValueError
                body=bytearray()
                for chunk in response.iter_content(chunk_size=8192):
                    if time.monotonic()-started>MAX_SECONDS or len(body)+len(chunk)>MAX_BYTES:
                        raise ValueError
                    body.extend(chunk)
                if time.monotonic()-started>MAX_SECONDS:
                    raise ValueError
        data=json.loads(body.decode('utf-8'),object_pairs_hook=_unique)
        if not isinstance(data,dict):
            raise ValueError
        return data
    except (requests.RequestException,ValueError,OSError,RecursionError,TypeError):
        raise ProviderError('Read-only inspection unavailable or invalid.') from None


def inspect(ep,target):
    cid=target['container_id']
    data=_get(ep,cid)
    try:
        if data['Id']!=cid or data['Name']!='/'+target['resource']:
            raise ValueError
        labels=data['Config']['Labels']
        if (labels['com.opshub.environment']!=target['environment']
                or labels['com.opshub.remediation']!='enabled'):
            raise ValueError
        state=data['State']
        status=state['Status']
        running=state['Running']
        paused=state['Paused']
        restarting=state['Restarting']
        if (status not in STATES or any(type(v) is not bool for v in (running,paused,restarting))
                or status not in ('running','exited')
                or paused or restarting or state['OOMKilled'] is not False
                or running!=(status=='running')):
            raise ValueError
        count=data['RestartCount']
        if type(count) is not int or not 0<=count<2**31:
            raise ValueError
        # Preserve a strict provider lifetime marker for later gateway comparison.
        started=state.get('StartedAt')
        if (not isinstance(started,str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?Z',started)):
            raise ValueError
        datetime.fromisoformat(started.replace('Z','+00:00'))
        # Deliberately project only known enumerations and scalar facts.
        health=state.get('Health')
        health_status=health['Status'] if health is not None else None
        if health_status not in (None,'starting','healthy','unhealthy'):
            raise ValueError
        return {'status':status,'running':running,'restart_count':count,
            'health':health_status,'started_at':started,'identity_matched':True,'environment_label_matched':True,
            'opt_in_label_matched':True,'execution_authorized':False}
    except (KeyError,TypeError,ValueError,AttributeError):
        raise ProviderError('Live identity, labels or container state did not match.') from None
