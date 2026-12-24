"""Upload failures precede the paid create boundary. Only use local HTTP or fake I/O."""
import base64
from io import BytesIO
import json
from pathlib import Path
import ssl
import sys
import threading
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
import urllib.error
import urllib.request

import pytest
from PIL import Image
from local_app import engine as app, worker
from local_app.config import Settings
from local_app.server import Handler
from tests_local.fakes import FixturePlanner
import render

pytestmark=pytest.mark.transport
BASE='https://kieai.redpandaai.co'


@pytest.fixture
def engine(tmp_path):
    settings=Settings(tmp_path/'state',tmp_path/'test.env')
    settings.update({'output_dir':str(tmp_path),'kie_api_key':'test-private','simulation':False})
    settings.receipt_service=''
    e=app.Engine(settings,start=False,planner=FixturePlanner())
    try:yield e
    finally:e.close()


def stub_upload(monkeypatch,replies,proxy=''):
    calls=[]
    monkeypatch.setattr(urllib.request,'getproxies',lambda:{'https':proxy} if proxy else {})
    def opener(*handlers):
        direct=any(isinstance(h,urllib.request.ProxyHandler) and h.proxies=={} for h in handlers)
        def send(req,*,timeout):
            assert req.method=='POST' and req.full_url.endswith('/api/file-base64-upload')
            calls.append(('direct' if direct else 'system',req))
            answer=replies[min(len(calls)-1,len(replies)-1)]
            if isinstance(answer,Exception):raise answer
            if type(answer) is int:
                raise urllib.error.HTTPError(req.full_url,answer,'test-private',{},BytesIO(b'{"msg":"test-private"}'))
            return BytesIO(json.dumps(answer).encode())
        return SimpleNamespace(open=send)
    monkeypatch.setattr(urllib.request,'build_opener',opener)
    monkeypatch.setattr(urllib.request,'urlopen',opener().open)
    monkeypatch.setattr(render.time,'sleep',lambda _:None)
    return calls


OK={'code':200,'data':{'downloadUrl':'https://cdn.invalid/temporary.png'}}


@pytest.mark.parametrize('reply,reason,attempts',[
    (401,'upload_auth',1),(403,'upload_forbidden',1),(413,'upload_size',1),(415,'upload_format',1),
    (302,'upload_redirect',1),(429,'upload_limit',3),({'code':403,'msg':'test-private'},'upload_forbidden',1),
    ({'code':503},'upload_service',3),({'code':200,'data':{}},'upload_response',3),
    (TimeoutError('test-private'),'upload_timeout',3),
    (urllib.error.URLError(ssl.SSLCertVerificationError('test-private')),'upload_tls',1),
])
def test_upload_failure_reaches_image_without_exposing_provider_or_scheduling_create(engine,monkeypatch,reply,reason,attempts):
    calls=stub_upload(monkeypatch,[reply],'http://127.0.0.1:7890')
    e=engine
    t=e.task(e.create(dict(channel='信息流',pids=['weibo-current-single-1280x720'],t1='学习挑战',
        t2='找准薄弱点',cta='立即体验',sets=1,ip='none',font='none',noLogo=True),'offline-upload-only')['id'])
    r=t['rounds'][0];s=r['slots'][0]
    e.plan_round(t,r,(t['id'],r['id']))
    assert r['planning_status']=='done'
    def run(command,**kwargs):
        monkeypatch.setenv('KIE_API_KEY','test-private')
        monkeypatch.setattr(sys,'argv',command[-2:])
        assert worker.main()==1
        return SimpleNamespace(communicate=lambda:(b'',b''))
    monkeypatch.setattr(app.subprocess,'Popen',run)
    s.update(state='generating',stage='uploading')
    e.generate(t,r,s,(t['id'],r['id'],s['id']))
    card=e.view_task(t['id'])['rounds'][0]['slots'][0]
    assert card['state']=='failed' and card['reason_code']==reason
    assert card['att']==1 and card['kie_recovery_action'] is None
    assert '未提交生图' in card['msg'] and '参考图 1' in card['msg']
    assert len(calls)==attempts and calls[0][0]=='direct'
    out=Path(s['output'])
    assert not render.task_state_path(out).exists()
    assert not (e.settings.state_dir/'reference-upload-cache.json').exists()
    assert 'test-private' not in out.with_suffix('.job.result.json').read_text()
    assert 'test-private' not in card['msg'] and 'cdn.invalid' not in card['msg']


@pytest.mark.parametrize('endpoint,proxy,routes',[
    (BASE,'http://127.0.0.1:7890',['direct','system']),
    (BASE,'http://[::1]:7890',['direct','system']),
    (BASE,'http://company.invalid:8080',['system','system']),
    ('https://kieai.redpandaai.co.example.invalid','http://localhost:7890',['system','system']),
])
def test_upload_retry_is_scoped_to_one_reference(monkeypatch,tmp_path,endpoint,proxy,routes):
    calls=stub_upload(monkeypatch,[ConnectionResetError(),OK],proxy)
    image=tmp_path/'sample.png';Image.new('RGB',(64,64),'white').save(image)
    cache={}
    for _ in range(2):
        assert render.upload_references(endpoint,'offline',[image],3,cache)==[OK['data']['downloadUrl']]
    assert [x[0] for x in calls]==routes
    assert calls[0][1].data==calls[1][1].data


def test_upload_cancelled_before_retry_never_sends_again(monkeypatch,tmp_path):
    calls=stub_upload(monkeypatch,[{'code':500},OK])
    image=tmp_path/'sample.png';Image.new('RGB',(64,64),'white').save(image)
    def check():
        if calls:raise RuntimeError('onion_stopped')
    with pytest.raises(RuntimeError,match='onion_stopped'):
        render.upload_references(BASE,'offline',[image],3,{},before_send=check)
    assert len(calls)==1


def test_oversize_file_fails_before_network(tmp_path,monkeypatch):
    path=tmp_path/'big.png'
    with path.open('wb') as file:file.truncate(10*1024*1024+1)
    calls=stub_upload(monkeypatch,[OK])
    with pytest.raises(render.UploadError) as caught:
        render.upload_references(BASE,'offline',[path],3,{})
    assert caught.value.reason_code=='upload_size' and not calls


def test_upload_diagnostic_only_posts_a_fresh_png_and_leaves_settings_unchanged(engine,monkeypatch):
    srv=ThreadingHTTPServer(('127.0.0.1',0),Handler);srv.engine=engine
    runner=threading.Thread(target=srv.serve_forever,daemon=True);runner.start()
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    calls=stub_upload(monkeypatch,[OK,403])
    saved=engine.settings.env_file.read_bytes()
    def post(data):
        req=urllib.request.Request('http://127.0.0.1:%s/api/settings/test-upload'%srv.server_port,
            data=json.dumps(data).encode(),headers={'Content-Type':'application/json','X-Onion-Request':'1'})
        with opener.open(req,timeout=4) as response:return json.load(response)
    try:
        assert post({'kie_upload_base_url':'https://other.invalid'})['upload_status']=='failed'
        assert not calls
        reply=post({})
        assert reply['upload_status']=='connected'
        denied=post({'kie_upload_base_url':'https://other.invalid','kie_api_key':'offline-edited'})
        assert denied['upload_status']=='failed' and '403' in denied['message_zh']
        assert len(calls)==2
        assert calls[0][1].full_url==BASE+'/api/file-base64-upload'
        assert calls[1][1].full_url=='https://other.invalid/api/file-base64-upload'
        assert calls[1][1].get_header('Authorization')=='Bearer offline-edited'
        for _,req in calls:
            body=json.loads(req.data)
            assert body['uploadPath']=='onion-ad/references'
            with Image.open(BytesIO(base64.b64decode(body['base64Data'].split(',')[1]))) as png:
                assert png.format=='PNG' and png.size==(32,32)
        assert all(x not in str((reply,denied)) for x in ['test-private','offline-edited','temporary.png'])
        assert not engine.tasks and engine.settings.env_file.read_bytes()==saved
        assert not (engine.settings.state_dir/'reference-upload-cache.json').exists()
    finally:srv.shutdown();srv.server_close();runner.join(3)


def test_upload_cache_cannot_cross_keys_or_endpoints(monkeypatch,tmp_path):
    calls=stub_upload(monkeypatch,[OK])
    image=tmp_path/'logo.png'
    Image.new('RGB',(32,32),'white').save(image)
    cache={}
    for endpoint,key in [(BASE,'one'),(BASE,'one'),(BASE,'two'),('https://other.invalid','two')]:
        render.upload_references(endpoint,key,[image],1,cache)
    assert len(calls)==len(cache)==3
    assert all('one' not in k and 'two' not in k for k in cache)


def test_retrying_upload_restarts_only_without_create_evidence(engine):
    e=engine
    t=e.task(e.create(dict(channel='信息流',pids=['weibo-current-single-1280x720'],t1='练习',t2='今日计划',
        cta='立即体验',sets=1,ip='none',font='none',noLogo=True),'upload-recovery')['id'])
    s=t['rounds'][0]['slots'][0]
    out=Path(s['output'])
    app.atomic(out.with_suffix('.progress.json'),{'stage':'upload_retry'})
    s['state']='generating'
    e.recover_task(t)
    assert s['state']=='queued' and not s['resume']
    app.atomic(render.task_state_path(out),{'status':'waiting','task_id':'original'})
    s['state']='generating'
    e.recover_task(t)
    assert s['state']=='queued' and s['resume']
