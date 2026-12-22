"""Per-request callback mailbox. Never forward KIE authorization or image inputs."""
import hashlib
import json
import re
import secrets
import time
from urllib import request, error, parse
from http.client import HTTPException

DEFAULT_SERVICE='https://onion-receipts-8825fe78.haihai-ai.workers.dev'
TICKET=re.compile(r'([0-9a-f]{64})\.([0-9]{10})\.[0-9a-f]{64}')
DELAYS=(15,30,60,90,120)


def service_for(api,configured):
    # Explicitly custom KIE gateways must not send anything to the team service.
    if api.rstrip('/').lower() not in ('https://api.kie.ai','https://api.kie.ai:443'):return ''
    return configured.rstrip('/')


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self,*args):return None


def exchange(base,route,payload):
    try:
        origin=parse.urlsplit(base)
        if (origin.scheme!='https' or not origin.hostname or origin.path or origin.query or
                origin.fragment or origin.username or origin.password):return {}
        req=request.Request(base+'/v1/'+route,json.dumps(payload).encode(),
                            {'Content-Type':'application/json','Accept':'application/json',
                             'User-Agent':'OnionAdWorkbench/1.0 (KIE receipt client)'},method='POST')
        with request.build_opener(_NoRedirect()).open(req,timeout=6) as response:
            data=json.loads(response.read(4096))
        return data if isinstance(data,dict) else {}
    except (OSError,ValueError,HTTPException,error.URLError):
        return {}


def prepare(base):
    if not base:return None
    secret=secrets.token_hex(32)
    public_id=hashlib.sha256(secret.encode()).hexdigest()
    value=exchange(base,'ticket',{'id':public_id}).get('ticket')
    match=TICKET.fullmatch(value) if isinstance(value,str) else None
    if not match or match[1]!=public_id:return None
    return {'service':base,'ticket':value,'secret':secret}


def callback_url(box):
    return box['service']+'/v1/callback/'+box['ticket']


def wait_delay(state,attempt,service):
    box=state.get('mailbox')
    if (not service or not isinstance(box,dict) or box.get('service')!=service or
            state.get('task_id') or state.get('status') not in ('submitting','submit_uncertain') or
            not state.get('submission_signature')):return None
    ticket=box.get('ticket')
    match=TICKET.fullmatch(ticket) if isinstance(ticket,str) else None
    secret=box.get('secret')
    if not match or not isinstance(secret,str) or not re.fullmatch('[0-9a-f]{64}',secret):return None
    if hashlib.sha256(secret.encode()).hexdigest()!=match[1]:return None
    remaining=int(match[2])-time.time()
    if remaining<=0:return None
    return min(DELAYS[attempt] if 0<=attempt<len(DELAYS) else 300,remaining)


def lookup(box,service):
    if service and box.get('service')==service:
        value=exchange(service,'lookup',{'ticket':box['ticket'],'secret':box['secret']}).get('task_id')
        if isinstance(value,str) and re.fullmatch(r'[A-Za-z0-9._:-]{1,200}',value):return value
    return None
