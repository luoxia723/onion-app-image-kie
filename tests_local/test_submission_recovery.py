"""Exercise paid-request boundaries with real rounds and isolated worker receipts."""
import json
from pathlib import Path
import time
from types import SimpleNamespace

from PIL import Image
import pytest

from local_app import engine as app
from local_app.config import Settings, UserError
from tests_local.fakes import FixturePlanner


@pytest.fixture
def engine(tmp_path):
    settings=Settings(tmp_path/'state',tmp_path/'offline.env')
    settings.update(dict(output_dir=str(tmp_path),kie_api_key='offline-token',simulation=False))
    e=app.Engine(settings,start=False,planner=FixturePlanner())
    try:yield e
    finally:e.close()


def planned(e,n=1):
    data=dict(channel='信息流',pids=['cpa-current-single-690x360'],t1='学习挑战',t2='找准薄弱点',
              cta='立即体验',sets=n,ip='none',font='none',noLogo=False)
    t=e.task(e.create(data,'recovery-'+str(n))['id'])
    r=t['rounds'][0]
    while r['planning_status']=='queued':
        e.plan_round(t,r,(t['id'],r['id']))
    assert r['planning_status']=='done'
    return t,r,r['slots'][0]


def journal(s,**fields):
    path=app.render.task_state_path(Path(s['output']))
    app.atomic(path,fields)
    return path


def until(e,condition):
    deadline=time.monotonic()+6
    while time.monotonic()<deadline:
        e.dispatch_tick()
        with e.lock:
            if condition():return
        time.sleep(.015)
    pytest.fail('queue failed to converge')


@pytest.mark.parametrize('phase',['query','local'])
def test_stop_keeps_accepted_work_without_creating_a_new_version(engine,monkeypatch,phase):
    e=engine;t,r,s=planned(e)
    jobs=[];local_calls=[]
    def worker(command,**kwargs):
        job_path=Path(command[-1]);job=json.loads(job_path.read_text())
        slot=job['slot'];out=Path(slot['output'])
        jobs.append((slot['att'],job['query_only']))
        if phase=='query' and len(jobs)==1:
            state=dict(task_id='accepted',status='poll_timeout')
            result=dict(ok=False,state=state,reason='timeout')
        else:
            Image.new('RGB',(690,360),'white').save(out)
            state=dict(task_id='accepted',status='downloaded',sha256=app.digest(out))
            result=dict(ok=True,state=state,source=str(out))
        journal(slot,**state)
        app.atomic(job_path.with_suffix('.result.json'),result)
        return SimpleNamespace(communicate=lambda:(b'',b''))
    original=e.materialize_image
    def materialize(*args):
        local_calls.append(1)
        if phase=='local' and len(local_calls)==1:raise OSError('temporary local failure')
        return original(*args)
    monkeypatch.setattr(e,'materialize_image',materialize)
    monkeypatch.setattr(app.subprocess,'Popen',worker)
    until(e,lambda:not e.running and s.get('stage') in ('query_retry','processing_retry'))
    e.mutate(t['id'],'stop',{})
    assert s['state']=='queued' and r['stopped']
    with pytest.raises(UserError):
        e.mutate(t['id'],'regenerate',{'image_id':s['id']})
    s['retry_after']=0
    until(e,lambda:s['state']=='done')
    assert s['att']==1 and jobs==([(1,False),(1,True)] if phase=='query' else [(1,False)])


@pytest.mark.parametrize('phase',['query','local','uncertain','missing'])
def test_repair_previous_stopped_slot_uses_existing_evidence(engine,phase):
    e=engine;t,r,s=planned(e)
    r['stopped']=True
    s.update(state='stopped',provider_task_ids=['original'])
    if phase=='local':
        Image.new('RGB',(690,360),'white').save(s['output'])
        s['local_result_sha256']=app.digest(s['output'])
    if phase in ('local','query'):journal(s,status='waiting',task_id='original')
    if phase=='uncertain':journal(s,status='submit_uncertain')
    with pytest.raises(UserError):
        e.mutate(t['id'],'regenerate',{'image_id':s['id']})
    args={'placement_id':s['pid'],'set':1}
    if phase in ('uncertain','missing'):
        with pytest.raises(UserError):e.mutate(t['id'],'repair-set',args)
    else:
        e.mutate(t['id'],'repair-set',args)
        assert s['state']=='queued'
        assert bool(s.get('resume'))==(phase=='query')
    assert s['att']==1


def test_corrupt_bytes_do_not_quarantine_the_round(engine):
    e=engine;t,r,s=planned(e,2)
    path=journal(s,status='waiting',task_id='known')
    path.write_bytes(b'\xff\xfe')
    s['state']='generating'
    e.recover()
    assert t['id'] in e.tasks
    cards=e.view_task(t['id'])['rounds'][0]['slots']
    assert cards[0]['kie_recovery_action']=='blocked' and cards[1]['state']=='queued'
    assert not e.db.execute('select count(*) from quarantined_tasks').fetchone()[0]


@pytest.mark.parametrize('manual',[True,False])
def test_identical_requests_cannot_share_one_task_number(engine,monkeypatch,manual):
    e=engine;t,r,a=planned(e,2);b=r['slots'][1]
    b['prompt']=a['prompt']
    payload={'model':r['image_model'],'input':dict(prompt=a['prompt'],aspect_ratio='2:1',resolution='1K')}
    stamp=time.time()
    for s in (a,b):
        s.update(state='failed',reason_code='unknown')
        journal(s,status='submit_uncertain',submitted_at=stamp,submission_signature=app.render.submission_signature(payload['model'],payload['input']))
    def read(req,*args,**kw):
        assert req.method=='GET'
        return {'data':dict(taskId='unique',state='waiting',createTime=stamp*1000,param=payload)}
    monkeypatch.setattr(app.render,'request_json',read)
    def attach(s):
        e.attach_kie_receipt(t['id'],dict(image_id=s['id'],expected_att=1,task_id='unique'))
    if manual:attach(a)
    else:
        a.update(state='done',provider_task_ids=['unique'])
        journal(a,task_id='unique',status='downloaded')
    with pytest.raises(UserError,match='另一张'):attach(b)
    assert b['state']=='failed' and e.image_kie_recovery(b)=='reconcile'


def test_three_unconfirmed_submissions_hold_only_new_creates(engine,monkeypatch):
    e=engine;t,r,first=planned(e,11);calls=[]
    def worker(command,**kwargs):
        path=Path(command[-1]);job=json.loads(path.read_text());s=job['slot']
        calls.append((s['set'],job['query_only']))
        if job['query_only']:
            state=dict(task_id='existing',status='fail')
            result=dict(ok=False,state=state,reason='no_image')
        else:
            state=dict(status='submit_uncertain',submitted_at=1234567890,transport_error='ConnectionResetError')
            result=dict(ok=False,state=state,reason='unknown')
        journal(s,**state)
        app.atomic(path.with_suffix('.result.json'),result)
        return SimpleNamespace(communicate=lambda:(b'',b''))
    monkeypatch.setattr(app.subprocess,'Popen',worker)
    until(e,lambda:len(calls)>=3 and not e.running)
    assert len(calls)==3
    assert r['submission_paused'] and e.task_summary(t)['category']=='attention'
    assert e.queue_status()['paused']==8
    card=e.view_task(t['id'])['rounds'][0]['slots'][0]
    assert card['kie_submitted_at']==1234567890 and card['kie_issue']=='提交连接中断'
    assert 'prompt' not in card
    s=r['slots'][0];journal(s,status='waiting',task_id='existing')
    e.mutate(t['id'],'resume',dict(image_id=s['id'],expected_att=1))
    until(e,lambda:len(calls)>=4 and not e.running)
    assert len(calls)==4 and calls[-1][1] and r['submission_paused']
    e.mutate(t['id'],'continue',{})
    until(e,lambda:len(calls)>=7 and not e.running)
    assert r['submission_paused'] and len(calls)==7
    assert len({n for n,q in calls if not q})==6


def test_new_round_stops_only_unsubmitted_images(engine):
    e=engine;t,r,first=planned(e,3)
    first.update(state='queued',stage='query_retry',resume=True,provider_task_ids=['old-id'])
    journal(first,task_id='old-id',status='waiting')
    second=r['slots'][1]
    second.update(state='queued',stage='processing_retry',local_result_sha256='fake-downloaded')
    e.create({**r['params'],'t1':'换个角度学习'},'new-round-after-acceptance',tid=t['id'])
    assert len(t['rounds'])==2 and r['stopped']
    assert [s['state'] for s in r['slots']]==['queued','queued','stopped']
    assert first['resume'] and first['att']==second['att']==1


def test_hold_survives_restart_and_another_batch_is_not_blocked(engine,monkeypatch):
    e=engine;t,r,s=planned(e,4)
    for slot in r['slots'][:3]:
        slot['state']='generating'
        journal(slot,status='submitting')
    e.recover()
    assert r['submission_paused'] and r['uncertain_submissions']==3
    e.recover()
    assert r['uncertain_submissions']==3
    other,other_round,other_slot=planned(e,1)
    calls=[]
    def record_worker(command,**kwargs):
        path=Path(command[-1])
        data=json.loads(path.read_text())
        calls.append(data['slot']['id'])
        app.atomic(path.with_suffix('.result.json'),dict(ok=False,reason='no_image'))
        return SimpleNamespace(communicate=lambda:(b'',b''))
    monkeypatch.setattr(app.subprocess,'Popen',record_worker)
    until(e,lambda:other_slot['state']=='failed')
    assert calls==[other_slot['id']] and r['slots'][-1]['state']=='queued'


def test_old_manual_claim_is_preserved(engine):
    e=engine;t,r,s=planned(e)
    key='kie-reconciled:legacy'
    path=journal(s,status='submit_uncertain')
    e.put_document(key,str(path.resolve()))
    assert e.document(key)=={'owner':str(path.resolve())}
    assert not e.db.execute('select count(*) from quarantined_tasks').fetchone()[0]


def test_restart_uses_verified_receipt_copy_and_hides_provider_metadata(engine):
    e=engine;t,r,s=planned(e)
    s.update(state='generating',stage='generating')
    path=journal(s,provider='kie',status='waiting',task_id='offline-hidden',
                 model=r['image_model'],aspect_ratio='2:1',resolution='1K',
                 fingerprint='a'*64,submitted_at=time.time(),result_url='https://example.invalid/private')
    e.sync_provider_ids(t,s)
    assert s['provider_task_ids']==['offline-hidden']
    path.write_bytes(b'\xff')
    e.recover()
    assert s.get('resume') and s['state']=='queued' and s['att']==1
    assert app.render.load_task_state(path)['task_id']=='offline-hidden'
    assert 'result_url' not in app.render.load_task_state(path)
    for value in [e.view_task(t['id']),e.image_details(t['id'],s['id'])]:
        assert 'offline-hidden' not in json.dumps(value)
        assert 'kie_receipt_copy' not in json.dumps(value)


def test_recovery_never_reuses_receipt_copy_across_versions(engine):
    e=engine;t,r,s=planned(e)
    s.update(state='generating',stage='generating')
    path=journal(s,status='waiting',task_id='old-provider',fingerprint='b'*64,submitted_at=time.time())
    e.sync_provider_ids(t,s)
    s['att']=2;s['output']=str(Path(s['output']).with_name(s['id']+'-v2.png'))
    e.recover()
    assert not s.get('resume') and s['state']=='failed'
    assert not app.render.task_state_path(Path(s['output'])).exists()


def test_mailbox_wait_restarts_and_only_queries_existing_images(engine,monkeypatch):
    import hashlib
    e=engine;e.settings.receipt_service='https://mailbox.invalid'
    t,r,s=planned(e,4);calls=[]
    def worker(command,**kwargs):
        path=Path(command[-1]);job=json.loads(path.read_text());slot=job['slot']
        calls.append((slot['set'],job['query_only']))
        secret='1'*64;ticket=hashlib.sha256(secret.encode()).hexdigest()+'.'+str(int(time.time()+3600))+'.'+'f'*64
        if not job['query_only'] and slot['set']<=3:
            state=dict(status='submit_uncertain',submitted_at=time.time(),submission_signature='a'*64,fingerprint='b'*64,
                       mailbox=dict(service=e.settings.receipt_service,ticket=ticket,secret=secret))
            result=dict(ok=False,state=state,reason='unknown')
        else:
            state=dict(status='downloaded',task_id='offline-'+str(slot['set']))
            Image.new('RGB',(690,360),'white').save(slot['output'])
            result=dict(ok=True,state=state,source=slot['output'])
        journal(slot,**state)
        app.atomic(path.with_suffix('.result.json'),result)
        return SimpleNamespace(communicate=lambda:(b'',b''))
    monkeypatch.setattr(app.subprocess,'Popen',worker)
    until(e,lambda:r.get('submission_paused') and not e.running)
    assert len(calls)==3 and all(x['stage']=='receipt_lookup' and x['resume'] for x in r['slots'][:3])
    assert '"mailbox"' not in json.dumps(e.view_task(t['id']))
    assert '1'*64 not in json.dumps(e.image_details(t['id'],s['id']))
    e.recover()
    for slot in r['slots'][:3]:slot['retry_after']=0
    until(e,lambda:all(x['state']=='done' for x in r['slots']))
    assert not r['submission_paused']
    assert sorted(i for i,q in calls if not q)==[1,2,3,4]
    assert sorted(i for i,q in calls if q)==[1,2,3]


@pytest.mark.parametrize('code,expected',[
    ('authentication_failed','拒绝访问'),
    ('insufficient_credits','积分不足'),
    ('request_rejected','模型和素材设置'),
])
def test_create_rejection_stays_separate_from_upload_errors(engine,monkeypatch,code,expected):
    t,r,s=planned(engine)
    def worker(command,**kwargs):
        app.atomic(Path(command[-1]).with_suffix('.result.json'),dict(ok=False,reason=code,state={},failed_references=[]))
        return SimpleNamespace(communicate=lambda:(b'',b''))
    monkeypatch.setattr(app.subprocess,'Popen',worker)
    engine.generate(t,r,s,(t['id'],r['id'],s['id']))
    assert s['state']=='failed' and expected in s['msg'] and '上传' not in s['msg']
