"""Verify a missing KIE receipt before allowing query or an explicit replacement."""

import json
from pathlib import Path
import re
import time

import render
import kie_mailbox

from .config import UserError
from .instance import InstanceLock


BLOCKED_RECEIPT_MESSAGE='本机 KIE 回执缺失或无法读取。请核对 KIE 任务记录，或恢复包含回执的备份。'


def receipt_recovery_action(path, *, expected=False):
    try:
        state=render.load_task_state(path) if path else {}
    except render.KieError:
        return 'blocked'
    if render.submission_unverified(state):return 'reconcile'
    if render.confirmed_unaccepted(state):return 'retry'
    status=state.get('status')
    if status=='fail':return None
    if state.get('task_id'):return 'resume'
    if status in ('rejected','rate_limited','cancelled_before_submit'):return None
    return 'blocked' if state or expected else None


def pending_receipt(path):
    try:
        state=render.load_task_state(path)
    except render.KieError:
        return {}
    return state if render.submission_unverified(state) else {}


def _object(value):
    try:
        if isinstance(value,str):value=json.loads(value)
    except ValueError:
        return {}
    return value if isinstance(value,dict) else {}


def verify_task(settings, task_id, receipt, prompt):
    if not isinstance(task_id,str) or not re.fullmatch(r'[A-Za-z0-9._:-]{1,200}',task_id):
        raise UserError('请填写 KIE 记录中的任务号')
    if not settings.key:
        raise UserError('请先在设置中填写 KIE Key')
    try:
        request=render.build_status_request(settings.base,settings.key,task_id)
        data=_object(render.request_json(request,1,operation='verify KIE receipt',request_timeout=15).get('data'))
    except render.KieError:
        raise UserError('无法读取这个 KIE 任务，请核对任务号和当前 KIE 账号',409) from None
    param=_object(data.get('param'))
    inputs=_object(param.get('input'))
    model=param.get('model') or data.get('model')
    created,submitted=data.get('createTime'),receipt.get('submitted_at')
    time_matches=(type(created) in (int,float) and type(submitted) in (int,float)
                  and -30<=created/1000-submitted<=180)
    if receipt.get('mailbox') and param.get('callBackUrl') and param['callBackUrl']!=kie_mailbox.callback_url(receipt['mailbox']):
        raise UserError('通知与当前图片不匹配',409)
    if receipt.get('submission_signature'):
        matches=render.submission_signature(model,inputs)==receipt['submission_signature']
        if created is not None:matches=matches and time_matches
    else:
        prompts=(prompt,) if isinstance(prompt,str) else prompt
        matches=(time_matches and bool(prompts) and inputs.get('prompt') in prompts and model==receipt.get('model')
                 and inputs.get('aspect_ratio')==receipt.get('aspect_ratio')
                 and inputs.get('resolution')==receipt.get('resolution'))
    if (data.get('taskId')!=task_id or data.get('state') not in ('waiting','queuing','generating','success','fail')
            or not matches):
        raise UserError('任务号与本图冻结的生图请求不一致，请重新核对',409)
    return task_id


def receive_callback(path,fingerprint,api_base,api_key,service):
    """Called under the image execution lock. The relay is only a task ID hint."""
    from types import SimpleNamespace
    state=render.load_task_state(path)
    if not render.submission_unverified(state):return
    service=kie_mailbox.service_for(api_base,service)
    if (state.get('fingerprint')!=fingerprint or
            kie_mailbox.wait_delay(state,0,service) is None):return
    task_id=kie_mailbox.lookup(state['mailbox'],service)
    if not task_id:raise render.KieError('Waiting for KIE callback')
    try:verify_task(SimpleNamespace(base=api_base,key=api_key),task_id,state,'')
    except UserError:raise render.KieError('Waiting for a verified KIE callback') from None
    if render.load_task_state(path)!=state:raise render.KieError('Receipt changed during verification')
    state.update(task_id=task_id,status='waiting',reconciliation={'callback_at':time.time()})
    render.atomic_write_json(path,state)


def remember_receipt(slot,state):
    """Keep a second, version-bound copy in SQLite. No URLs, inputs or credentials."""
    if not re.fullmatch('[0-9a-f]{64}',str(state.get('fingerprint',''))):return
    if not state.get('task_id') and not render.submission_unverified(state):return
    fields=('provider','model','fingerprint','submission_signature','submitted_at','aspect_ratio',
            'resolution','task_id','status','mailbox','transport_error','transport_uncertain','http_status','provider_code')
    slot['kie_receipt_copy']={'image':slot['id'],'version':slot['att'],
                              'state':{key:state[key] for key in fields if key in state}}


def restore_receipt_copy(slot):
    """At recovery only, restore evidence for this output. Never authorize a create."""
    out=Path(slot['output']);path=render.task_state_path(out)
    try:existing=render.load_task_state(path)
    except render.KieError:existing=None
    if existing:return
    backup=slot.get('kie_receipt_copy')
    if not backup:
        # Old installations also have a per-version worker result beside the output.
        try:
            result=render.load_task_state(out.with_suffix('.job.result.json'))
            job=render.load_task_state(out.with_suffix('.job.json'))
        except render.KieError:return
        original=job.get('slot')
        if not isinstance(original,dict) or not isinstance(result.get('state'),dict):return
        if (original.get('id'),original.get('att'),original.get('output'))!=(slot['id'],slot['att'],str(out)):return
        remember_receipt(slot,result['state'])
        backup=slot.get('kie_receipt_copy')
    if not isinstance(backup,dict) or (backup.get('image'),backup.get('version'))!=(slot['id'],slot['att']):return
    state=backup.get('state')
    if not isinstance(state,dict) or not re.fullmatch('[0-9a-f]{64}',str(state.get('fingerprint',''))):return
    if not state.get('task_id') and not render.submission_unverified(state):return
    known=slot.get('provider_task_ids')
    if known and state.get('task_id')!=known[-1]:return
    try:
        lock=InstanceLock(out.with_suffix(out.suffix+'.execution.lock'))
        try:
            # Another worker may have completed while the index was loading.
            try:
                if render.load_task_state(path):return
            except render.KieError:
                if existing is not None:return
                path.replace(path.with_suffix('.corrupt-'+str(time.time_ns())))
            render.atomic_write_json(path,state)
        finally:lock.close()
    except (UserError,OSError):return


def receipt_details(path):
    """Only expose local timestamps and classified errors, never URLs or provider text."""
    try:state=render.load_task_state(path)
    except render.KieError:return {}
    result={}
    stamp=state.get('submitted_at')
    if type(stamp) in (float,int) and 0<stamp<1e11:result['kie_submitted_at']=stamp
    if isinstance(state.get('model'),str):result['kie_model']=state['model']
    if isinstance(state.get('aspect_ratio'),str):result['kie_ratio']=state['aspect_ratio']
    error=state.get('transport_error')
    if error in ('TimeoutError','timeout'):result['kie_issue']='提交响应超时'
    elif error in ('ConnectionResetError','RemoteDisconnected','BrokenPipeError','ConnectionAbortedError'):
        result['kie_issue']='提交连接中断'
    elif state.get('transport_uncertain'):result['kie_issue']='提交时网络异常'
    elif type(state.get('http_status')) is int:result['kie_issue']='接口返回 HTTP '+str(state['http_status'])
    elif type(state.get('provider_code')) is int:result['kie_issue']='KIE 返回 '+str(state['provider_code'])
    return result


def _owned_by_another_image(engine, path, task_id):
    # Normal worker acknowledgements pre-date the manual claim index. Check
    # frozen versions too. An active worker may have just written its receipt.
    for task in engine.tasks.values():
        for round_ in task['rounds']:
            if round_.get('simulation'):continue
            for slot in round_['slots']:
                for version in (slot,*slot.get('versions',())):
                    other=render.task_state_path(Path(version['output']))
                    if other==path:continue
                    if task_id in (version.get('provider_task_ids') or ()):return True
                    if not version.get('provider_task_ids') and (version is not slot or slot.get('state') in ('generating','done')):
                        try:receipt=render.load_task_state(other)
                        except render.KieError:continue
                        if receipt.get('task_id')==task_id:return True
    runtime=getattr(engine,'learning_runtime',None)
    for run in getattr(runtime,'runs',{}).values():
        for row in [run.get('baseline'),*run.get('masters',[]),*run.get('outputs',[])]:
            if not isinstance(row,dict):continue
            for item in (row,*(row.get('versions') or [])):
                if isinstance(item,dict) and item.get('provider_task_id')==task_id:return True
    return False


def claim_receipt(engine, output, path, expected, task_id):
    """Commit the checked receipt under the engine lock and image execution lock."""
    lock=InstanceLock(Path(output).with_suffix(Path(output).suffix+'.execution.lock'))
    try:
        if pending_receipt(path)!=expected:
            raise UserError('图片回执已更新，请刷新后再操作',409)
        now=time.time()
        if task_id:
            key='kie-reconciled:'+task_id
            owner=str(path.resolve())
            existing=engine.document(key)
            if (existing and existing.get('owner')!=owner) or _owned_by_another_image(engine,path,task_id):
                raise UserError('这个 KIE 任务号已属于另一张图片，不能重复接回',409)
            engine.put_document(key,{'owner':owner})
            state={**expected,'task_id':task_id,'status':'waiting','reconciliation':{'attached_at':now}}
        else:
            state={**expected,'status':'confirmed_unaccepted','reconciliation':{'confirmed_unaccepted_at':now}}
        render.atomic_write_json(path,state)
    finally:
        lock.close()
