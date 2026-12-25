"""Durable learning-machine runs, explicit approval, and versioned local delivery."""
from __future__ import annotations

import copy
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, as_completed, wait
from contextlib import nullcontext
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import threading
import time
from urllib.parse import quote
import uuid
import zipfile

from PIL import Image

from .config import UserError
from .learning_logo import RETIRED_LOGO_PLACEMENTS

PREFIX='learning-run:'
INDEX='learning-runs-index'
ACTIVE={'queued','generating','processing'}
MAX_ACTIVE_RUNS=8
CHANNEL_PACKAGE_LAYOUT='channel-placement-v1'


def _digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _removed_module(entry):
    framing=entry.get('main_visual_framing') or {}
    return framing.get('removed_ad_module') or {'pure':'body','remove_cta':'cta'}.get(entry.get('concept_route'))


def _package_paths(run,rows):
    """Archive hierarchy comes from the run's frozen rules, never today's catalog."""
    from .planning import safe_filename
    grouped=run.get('target_kind')!='ordinary'
    paths=[]
    for row in rows:
        spec=run['placement_snapshots'][row['placement_id']]
        filename=row['placement_id']+'_'+str(row['image_index'])+('.jpg' if spec.get('output_format')=='JPEG' else '.png')
        if grouped:
            channel=safe_filename(spec.get('platform') or '其他渠道')
            placement=safe_filename(spec.get('name') or '图片')+'_'+str(spec['target_width'])+'x'+str(spec['target_height'])
            filename=channel+'/'+placement+'/'+filename
        paths.append(filename)
    if len(paths)!=len(set(paths)):raise UserError('交付图包路径重复，请检查版位与图片序号',409)
    return paths


def _key(value):
    if not isinstance(value,str) or not 8<=len(value)<=128 or any(ord(c)<32 for c in value):
        raise UserError('缺少有效操作标识，请刷新后重试')
    return value


class LearningRuntime:
    def __init__(self,engine,executor=None,*,auto_suite_review=False,review_at_delivery=False):
        self.engine=engine
        if executor is None:
            from .learning_executor import LearningExecutor
            executor=LearningExecutor(engine.settings)
        self.executor=executor
        self.auto_suite_review=auto_suite_review
        self.review_at_delivery=review_at_delivery
        self.stop_event=threading.Event()
        self.visual_pool=ThreadPoolExecutor(max_workers=4,thread_name_prefix='learning-visual')
        self._closed=False
        self._threads=set()
        self._query_retries={}
        self._packaging=set()
        self.runs={}
        self.reload()

    def reload(self):
        with self.engine.lock:
            if self.is_active():raise UserError('学习机任务正在运行，请稍后重载',409)
            self.runs={}
            index=self.engine.document(INDEX,{'creates':{}})
            for name, in self.engine.db.execute('SELECT name FROM documents WHERE name LIKE ?',(PREFIX+'%',)):
                run=self.engine.document(name)
                if not isinstance(run.get('id'),str) or not re.fullmatch('[a-f0-9]{32}',run['id']):continue
                self.runs[run['id']]=run
                if run.get('busy'):
                    run.update(busy=False,status='interrupted',error='本机服务已中断，已有图片和版本已保留，请恢复本次操作')
                    if run.get('suite',{}).get('status')=='generating':run['suite']['status']='interrupted'
                    for row in [run.get('baseline',{}),*run.get('masters',[]),*run.get('outputs',[])]:
                        if row.get('status') in (*ACTIVE,'planning','waiting_for_planning'):row.update(status='interrupted',query_required=bool(row.get('query_required') or row.get('provider_query_retry') or self._has_receipt(row)))
                    self._save(run)
                if run.get('create_key') and run['create_key'] not in index['creates']:
                    index['creates'][run['create_key']]={'id':run['id'],'signature':run['create_signature']}
            self.engine.put_document(INDEX,index)

    def _save(self,run):
        if self._closed:return
        run['revision']=run.get('revision',0)+1;run['updated_at']=time.time()
        self.engine.put_document(PREFIX+run['id'],run)

    def _run(self,rid):
        if self._closed:raise UserError('学习机服务已关闭',503)
        run=self.runs.get(rid)
        if run is None:raise UserError('学习机任务不存在',404)
        return run

    def _maintenance(self):
        if self.engine.maintenance_active:raise UserError('正在进行本机数据维护，请稍后操作',409)

    def _has_receipt(self,row):
        repair=row.get('visual_review',{}).get('repair') or {}
        path=repair.get('job',{}).get('output') if repair and not repair.get('result') else row.get('raw_path')
        if not path:return False
        from scripts.render import task_state_path
        receipt=task_state_path(Path(path))
        try:
            data=json.loads(receipt.read_text())
            return bool(data.get('task_id') or data.get('status') in ('submitting','submit_uncertain','confirmed_unaccepted'))
        except (OSError,ValueError):return False

    def _kie_target(self,run,row):
        from scripts.render import task_state_path
        background=row.get('background_request') or {}
        if row.get('background_repair_pending') and background.get('kind')=='ai':
            operation=run.get('background_operations',{}).get(background.get('operation_id'),{})
            job=operation.get('job') or {}
            if job.get('background_plan',{}).get('version')!=3:return None
            if not operation.get('result') and job.get('output'):
                return Path(job['output']),task_state_path(Path(job['output'])),job.get('prompt'),operation
        repair=(row.get('visual_review') or {}).get('repair') or {}
        if repair and not repair.get('result') and (repair.get('job') or {}).get('output'):
            job=repair['job']
            output=Path(job['output'])
            return output,Path(repair.get('receipt_path') or task_state_path(output)),job.get('prompt'),row
        if row.get('raw_path'):
            output=Path(row['raw_path'])
            return output,task_state_path(output),row.get('prompt'),row
        return None

    def reconcile_kie_receipt(self,rid,data):
        from .kie_recovery import claim_receipt, pending_receipt, verify_task
        from .learning_executor import BASELINE_REFERENCE_NOTE
        kind,image_id=data.get('kind'),data.get('image_id')
        version=data.get('expected_version')
        action=data.get('action')
        if (kind not in ('baseline','master','output') or not isinstance(image_id,str)
                or type(version) is not int or version<1
                or action not in ('attach','confirm_unaccepted')
                or action=='confirm_unaccepted' and data.get('confirmed_unaccepted') is not True):
            raise UserError('请核对图片版本和 KIE 受理情况')
        key=_key(data.get('idempotency_key'))

        def target():
            self._maintenance();run=self._run(rid)
            rows=[run['baseline']] if kind=='baseline' else run[kind+'s']
            row=next((item for item in rows if item['id']==image_id),None)
            if (run['mode']!='real' or run['busy'] or not row or row['version']!=version
                    or row['status'] not in ('failed','interrupted','visual_hold')):
                raise UserError('图片已更新或正在处理，请刷新后核对',409)
            if sum(bool(item.get('busy')) for item in self.runs.values())>=MAX_ACTIVE_RUNS:
                raise UserError('当前制作任务较多，请稍后再接回',429)
            if kind!='baseline':self._approved(run)
            if kind=='output' and row.get('background_repair_pending') and not row.get('background_repair_key'):
                raise UserError('背景操作缺少恢复标识，请先核对备份',409)
            entry=self._kie_target(run,row)
            if not entry:raise UserError('没有找到待核对的 KIE 回执',409)
            output,path,prompt,operation=entry
            roots=(Path(run['directory']).resolve(),(Path(self.engine.settings.output)/'.restored').resolve())
            if any(not any(file.resolve().is_relative_to(root) for root in roots) for file in (output,path)):
                raise UserError('回执文件不属于本工作台批次',409)
            state=pending_receipt(path)
            if not state:raise UserError('回执已更新，请刷新后核对',409)
            if kind=='baseline' and prompt:prompt=(prompt,prompt+BASELINE_REFERENCE_NOTE)
            return run,row,output,path,prompt,operation,state

        with self.engine.lock:
            _,_,output,path,prompt,_,pending=target()
        task_id=verify_task(self.engine.settings,data.get('task_id'),pending,prompt) if action=='attach' else None
        with self.engine.lock:
            run,row,current,current_path,_,operation,state=target()
            if current!=output or current_path!=path or state!=pending:
                raise UserError('图片回执已更新，请刷新后核对',409)
            claim_receipt(self.engine,output,path,pending,task_id)
            row['query_required']=True
            operation['query_required']=True
            self._save(run)
            if kind=='baseline':
                return self.generate_baseline(rid,key,resume=True)
            if row.get('background_repair_pending'):
                return self.repair_backgrounds(rid,row['background_repair_key'],[row['id']])
            if kind=='master':
                return self.regenerate_canvas_master(rid,image_id,key,version,_provider_resume=True)
            return self.regenerate_output(rid,image_id,key,resume=True,expected_version=version)

    def resume_kie_node(self,rid,kind,image_id,version,key):
        """Resume a *known* provider operation; never infer that it can be recreated."""
        with self.engine.lock:
            run=self._run(rid)
            rows={'baseline':[run['baseline']],'master':run['masters'],'output':run['outputs']}.get(kind,[])
            row=next((r for r in rows if r['id']==image_id and r['version']==version),None)
            if type(version) is not int or run['busy'] or not row or self._public_row(run,row,kind)['kie_recovery_action']!='resume':
                raise UserError('暂无可继续查询的原任务，请刷新后重试',409)
            if kind=='baseline':
                return self.generate_baseline(rid,key,resume=True)
            if row.get('background_repair_pending'):
                if not row.get('background_repair_key'):raise UserError('背景处理缺少恢复记录',409)
                return self.repair_backgrounds(rid,row['background_repair_key'],[row['id']])
            if kind=='master':
                return self.regenerate_canvas_master(rid,image_id,key,version,_provider_resume=True)
            return self.regenerate_output(rid,image_id,key,resume=True,expected_version=version)

    def _review_at_delivery(self,run):
        return (self.review_at_delivery and run['mode']=='real'
                and run.get('kind')!='shared_canvas_adaptation' and run.get('target_kind')!='ordinary')

    def _public_row(self,run,row,kind):
        keep=('id','group_id','master_id','placement_id','platform','name','image_index','width','height','version','status',
              'baseline_version','sha256','prompt','scene_plan','error','query_required','reuse_baseline','content_mode',
              'source_master_id','source_master_version','processing','inherited','inherited_from','logo_template',
              'background_repair_pending','background_repair_key','regeneration_key','uploaded','concept_route','timing','final_review')
        result={k:copy.deepcopy(row[k]) for k in keep if k in row}
        if review:=row.get('visual_review'):
            from .learning_visual import clean, composition_issue, TYPOGRAPHY
            candidate=review.get('repair',{}).get('result')
            stage='after' if candidate else 'before'
            current=[review.get(stage),review.get(stage+'_verify')]
            original=review['original']
            pending=review['status']=='needs_review' and not row.get('final_review')
            result['visual_review']={
                'text_expected':review.get('text_expected',True),
                'before_suite_recheck':copy.deepcopy(review.get('before_suite_recheck')),
                'after_suite_recheck':copy.deepcopy(review.get('after_suite_recheck')),
                'status':review['status'], 'model':review['model'], 'first':review.get('before'),
                **({'reasoning_effort':review['reasoning_effort']} if review.get('reasoning_effort') else {}), 'verification':review.get('before_verify'),
                'after':review.get('after'), 'after_verification':review.get('after_verify'),
                'before_focus':copy.deepcopy(review.get('before_focus')), 'after_focus':copy.deepcopy(review.get('after_focus')),
                'before_brush':copy.deepcopy(review.get('before_brush')), 'after_brush':copy.deepcopy(review.get('after_brush')),
                'review_sha256':(candidate or original)['sha256'],
                'can_accept':pending and (not candidate or any(clean(r) for r in current)),
                'can_recompose':kind=='master' and pending
                    and bool(review.get('removed_ad_module')) and composition_issue(*current),
                'can_repair':pending and review.get('text_expected',True) and not review.get('repair')
                    and not (review.get('removed_ad_module') and composition_issue(*current)) and any(
                    i['kind'] in TYPOGRAPHY for r in current if r for i in r['issues']),
                'can_clean_lettering':kind=='master' and run['mode']=='real' and row['status']=='done'
                    and review['status']=='approved' and review.get('text_expected',True),
                'repaired':bool(candidate), 'approved_by':review.get('approved_by'),
                'original_url':self._url(run,'visual-'+kind+'-original',row['id'],row['version']),
                'repair_url':self._url(run,'visual-'+kind+'-repair',row['id'],row['version']) if candidate else None,
            }
        result['logo_refresh_pending']=bool(row.get('logo_refresh_source'))
        target=self._kie_target(run,row) if run['mode']=='real' else None
        result['kie_recovery_action']=None
        if target and run.get('busy') and target[3].get('provider_query_retry'):
            result['provider_query_retry']=target[3]['provider_query_retry']
        expected=run['mode']=='real' and bool(row.get('query_required'))
        if row.get('status') in ('failed','interrupted','visual_hold') and (target or expected and not row.get('background_repair_pending')):
            from .kie_recovery import BLOCKED_RECEIPT_MESSAGE, receipt_recovery_action
            action=receipt_recovery_action(target[1] if target else None,expected=expected)
            if action=='reconcile' or expected:
                result['kie_recovery_action']=action
                if action=='reconcile':result['submission_unverified']=True
                if action=='blocked':result['error']=BLOCKED_RECEIPT_MESSAGE
        if kind=='baseline':result['aspect_ratio']=run['compiled']['baseline']['aspect_ratio']
        elif kind=='master':
            spec=next((m for m in run['compiled']['masters'] if m['id']==row['id']),None)
            if spec:result['aspect_ratio']=spec['aspect_ratio']
        elif kind=='output':
            spec=run['placement_snapshots'].get(row.get('placement_id'))
            mapping=next((o for o in run['compiled']['outputs'] if o['output_id']==row['id']),None)
            if mapping:result['aspect_ratio']=mapping['aspect_ratio']
            if spec:
                result.update(logo_required=bool(spec['modules']['logo']),cta_required=bool(spec['modules']['cta']),main_copy_required=bool(spec['modules']['main_copy']))
                if row['placement_id'] in RETIRED_LOGO_PLACEMENTS:
                    result['logo_refresh_supported']=False
                result['cta_text']=(mapping.get('allowed_text',{}).get('cta',run['params'].get('cta','')) if mapping else run['params'].get('cta','')) if result['cta_required'] else ''
            if row.get('background_repair_pending'):
                request=row.get('background_request') or {}
                operation=run.get('background_operations',{}).get(request.get('operation_id'),{})
                retired=request.get('kind')=='ai' and operation.get('job',{}).get('background_plan',{}).get('version')!=3
                result['recovery_action']=('retired_flow' if retired else ('retry_export' if request.get('kind')=='local' or
                                            request.get('kind')=='ai' and operation.get('status')=='done' else 'resume_background'))
        result['image_url']=None
        if row.get('status')=='done' and row.get('sha256'):
            result['image_url']=self._url(run,kind,row['id'],row['version'])
            if kind=='output':
                from .brand_logo import review_query, reviewed_image
                image=reviewed_image(row,'path')
                result['sha256']=image['sha256']
                result['logo_template']=copy.deepcopy(image.get('logo_template'))
                result['logo_review_switchable']=self._logo_review_switchable(run,row)
                result['image_url']+=review_query(row)
        result['versions']=[self._public_row(run,v,kind) for v in row.get('versions',[])]
        return result

    def _url(self,run,kind,image_id,version=None):
        url='/api/learning-machine/runs/'+run['id']+'/images/'+kind+'/'+quote(image_id,safe='')
        return url+(('?version='+str(version)) if version is not None else '')

    def _public(self,run,summary=False):
        value={k:copy.deepcopy(run[k]) for k in ('id','name','kind','target_kind','source_summary','revision','mode','status','busy','created_at','updated_at','error') if k in run}
        compiled=run['compiled']
        value['counts']={
            'output_count':len(run['outputs']),'completed_outputs':sum(o['status']=='done' for o in run['outputs']),
            'master_count':len(run['masters']),'completed_masters':sum(m['status']=='done' for m in run['masters']),
            'planned_image_calls':compiled['counts']['planned_image_calls'],
        }
        inherited=bool(run['baseline'].get('inherited'))
        uploaded=bool(run['baseline'].get('uploaded'))
        backgrounds=compiled['counts'].get('background_image_calls',0)
        calls=compiled['counts']['image_model_master_calls']+backgrounds+(0 if inherited or uploaded else 1)
        value['counts'].update(baseline_reused=inherited,background_image_calls=backgrounds,expected_new_calls=calls,planned_image_calls=calls)
        if summary:return value
        value['review_at_delivery']=self._review_at_delivery(run)
        if run['params'].get('concept'):value['concept']=copy.deepcopy(run['params']['concept'])
        value['params']={k:copy.deepcopy(run['params'][k]) for k in ('t1','t2','s1','s2','s3','cta','pids','image_model','ip','style','font','feature_note','product_facts') if k in run['params']}
        value['visual_config']=copy.deepcopy(run['plan'].get('visual_config',{}))
        if run.get('kind')=='shared_canvas_adaptation':
            value['crop_plan']=[{k:copy.deepcopy(g[k]) for k in ('id','aspect_ratio','target_ids','shared_keep_box','content_safe_box','source_index','allowed_text','content_mode') if k in g} for g in compiled['masters']]
            value['source_summary']=copy.deepcopy(run.get('source_summary'))
            value['source_images']=[dict(image_index=s['image_index'],width=s['width'],height=s['height'],
                                        source_contains_logo=s.get('source_contains_logo',False),
                                        image_url=self._url(run,'source',str(s['image_index']))) for s in run['sources']]
        value['baseline']=self._public_row(run,run['baseline'],'baseline')
        value['baseline_versions']=[self._public_row(run,v,'baseline') for v in run.get('baseline_versions',[])]
        if value['baseline_versions']:
            value['baseline_selection_blocked']=self._baseline_selection_blocker(run)
        value['approval']=copy.deepcopy(run.get('approval'))
        value['baseline_source']=copy.deepcopy(run.get('baseline_source')) if inherited else None
        value['suite']=copy.deepcopy(run['suite'])
        value['masters']=[self._public_row(run,m,'master') for m in run['masters']]
        value['outputs']=[self._public_row(run,o,'output') for o in run['outputs']]
        value['packages']=[{k:copy.deepcopy(p[k]) for k in ('id','version','image_count','download_url','sha256','mode','created_at','logo_asset_id','archive_layout','partial','expected_count') if k in p} for p in run['packages']]
        value['warnings']=[{'group_id':m['group_id'],'reason':'当前模型不支持本组真实生图比例'} for m in compiled['masters'] if m.get('unsupported_model_ratio')]
        if hasattr(self.engine,'queue_status'):value['queue']=copy.deepcopy(self.engine.queue_status())
        return value

    def get(self,rid,revision=None):
        with self.engine.lock:
            run=self._run(rid)
            if type(revision) is int and revision==run['revision']:
                result={'unchanged':True,'id':rid,'revision':run['revision']}
                if hasattr(self.engine,'queue_status'):result['queue']=copy.deepcopy(self.engine.queue_status())
                return result
            return self._public(run)

    def list(self):
        with self.engine.lock:
            return [self._public(r,True) for r in sorted(self.runs.values(),key=lambda r:-r['updated_at'])]

    def is_active(self):
        with self.engine.lock:return bool(self._threads) or any(r.get('busy') for r in self.runs.values())

    def create(self,params,mode='simulation',idempotency_key=None,*,_confirmed_source=None):
        key=_key(idempotency_key)
        if not isinstance(params,dict):raise UserError('请填写学习机配置')
        if mode not in ('simulation','real'):raise UserError('请选择本地演练或真实生成')
        if mode=='real' and not _confirmed_source and (not self.engine.settings.key or not self.engine.settings.planning_key):
            raise UserError('真实生成需要先配置规划和图片服务Key')
        identity={'params':params,'mode':mode}
        if _confirmed_source:
            identity['source']={key:_confirmed_source['baseline'].get(key) for key in ('version','sha256')}
            identity['source'].update(run_id=_confirmed_source['id'],request_signature=_confirmed_source['_inheritance_request_signature'])
        signature=hashlib.sha256(json.dumps(identity,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        with self.engine.lock:
            self._maintenance()
            index=self.engine.document(INDEX,{'creates':{}})
            old=index.get('creates',{}).get(key)
            if old:
                if old['signature']!=signature:raise UserError('重复操作标识对应的配置已改变，请重新提交',409)
                return self._public(self._run(old['id']))
        from .learning_runtime_support import freeze_run
        rid=uuid.uuid4().hex
        directory=Path(self.engine.settings.output)/'.cache'/'learning-runs'/rid
        directory.mkdir(parents=True,exist_ok=True)
        try:
            frozen=freeze_run(self.engine,params,directory,confirmed_source=_confirmed_source) if _confirmed_source else freeze_run(self.engine,params,directory)
            compiled=frozen.get('compiled') or frozen['plan']['prompt_plan']
            if mode=='real' and any(m.get('unsupported_model_ratio') for m in compiled['masters']):
                raise UserError('当前模型不支持所选固定母版比例，请先调整图片模型')
        except Exception:
            shutil.rmtree(directory,ignore_errors=True)
            raise
        now=time.time()
        masters=[dict(id=m['id'],group_id=m['group_id'],status='not_generated',version=0,versions=[],
                      prompt=m['prompt'],reuse_baseline=m.get('reuse_baseline',False),content_mode=m['content_mode']) for m in compiled['masters']]
        mapping={o['output_id']:o for o in compiled['outputs']}
        outputs=[]
        for row in frozen['plan']['outputs']:
            outputs.append(dict(id=row['id'],placement_id=row['placement_id'],platform=row['platform'],name=row['name'],
                                image_index=row['image_index'],width=row['width'],height=row['height'],
                                master_id=mapping[row['id']]['master_id'],version=0,status='waiting_for_baseline_confirmation',versions=[]))
        for master,entry in zip(masters,compiled['masters']):
            if 'concept_route' in entry:master['concept_route']=entry['concept_route']
        for output in outputs:
            if 'concept_route' in mapping[output['id']]:output['concept_route']=mapping[output['id']]['concept_route']
        # The freeze helper returns convenient aliases for compilation. Store
        # each authoritative template and layer snapshot once, not in every
        # embedded preview representation.
        for field in ('prompt_plan','params','normalized_params','saved_configuration'):
            frozen['plan'].pop(field,None)
        frozen.pop('placements',None)
        for field in ('learning_logo_snapshot','learning_mask_snapshot'):
            frozen['params'].pop(field,None)
        run={**frozen,'id':rid,'directory':str(directory),'name':frozen['params']['t1'][:24],
             'compiled':compiled,'mode':mode,'revision':0,'created_at':now,'updated_at':now,'busy':False,'status':'configured',
             'baseline':dict(id='baseline',version=0,status='not_generated'), 'baseline_versions':[],
             'approval':None,'suite':{'status':'not_started','baseline_version':None},'masters':masters,'outputs':outputs,'packages':[],
             'operation_keys':{},'create_key':key,'create_signature':signature}
        if run.get('uploaded_baseline'):
            run.update(baseline=run.pop('uploaded_baseline'),status='waiting_for_confirmation')
        if _confirmed_source:
            provenance=dict(run_id=_confirmed_source['id'],baseline_version=_confirmed_source['baseline']['version'],
                            sha256=_confirmed_source['baseline']['sha256'],mode=_confirmed_source['mode'],
                            confirmed_at=_confirmed_source['approval']['confirmed_at'])
            run['baseline']=run.pop('inherited_baseline')
            run['baseline']['inherited_from']=copy.deepcopy(provenance)
            run.update(status='baseline_confirmed',name=run['name']+' · 重新构图',baseline_source=provenance,
                       from_baseline_request_signature=_confirmed_source['_inheritance_request_signature'])
            run['approval']=dict(confirmed=True,baseline_version=1,sha256=provenance['sha256'],mode=mode,
                                 confirmed_at=provenance['confirmed_at'],inherited_from=copy.deepcopy(provenance))
        with self.engine.lock:
            self._maintenance()
            index=self.engine.document(INDEX,{'creates':{}})
            if key in index.get('creates',{}):
                previous=index['creates'][key]
                shutil.rmtree(directory,ignore_errors=True)
                if previous['signature']!=signature:raise UserError('重复操作标识对应的配置已改变，请重新提交',409)
                return self._public(self._run(previous['id']))
            if _confirmed_source:
                try:
                    current=self._inheritance_source(_confirmed_source['id'])
                    if current['revision']!=_confirmed_source['revision']:raise UserError('来源批次已变化，请刷新后重新创建',409)
                except Exception:
                    shutil.rmtree(directory,ignore_errors=True)
                    raise
            self.runs[rid]=run;self._save(run)
            index.setdefault('creates',{})[key]={'id':rid,'signature':signature}
            self.engine.put_document(INDEX,index)
            return self._public(run)

    def _inheritance_source(self,rid):
        run=self._run(rid);base=run['baseline'];approval=run.get('approval') or {}
        if run['busy'] or any(row.get('query_required') for row in [base,*run['masters'],*run['outputs']]):
            raise UserError('来源批次正在运行或状态不明，请先完成已有操作',409)
        if (base.get('status')!='done' or not approval.get('confirmed') or approval.get('baseline_version')!=base.get('version')
                or approval.get('sha256')!=base.get('sha256') or approval.get('mode')!=run['mode']
                or not isinstance(approval.get('confirmed_at'),(int,float))):
            raise UserError('请先查看并确认来源批次的当前基准图',409)
        return run

    def create_from_confirmed_baseline(self,source_rid,idempotency_key,pids=None):
        key='from-baseline-'+hashlib.sha256(_key(idempotency_key).encode()).hexdigest()
        request_signature=hashlib.sha256(json.dumps({'source':source_rid,'pids':pids},sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        with self.engine.lock:
            self._maintenance()
            index=self.engine.document(INDEX,{'creates':{}})
            existing=index['creates'].get(key)
            if existing:
                target=self._run(existing['id'])
                if target.get('from_baseline_request_signature')!=request_signature:
                    raise UserError('重复操作标识对应的来源或版位已改变',409)
                return self._public(target)
            source=copy.deepcopy(self._inheritance_source(source_rid))
        source['_inheritance_request_signature']=request_signature
        params=copy.deepcopy(source['params'])
        if pids is not None:params['pids']=copy.deepcopy(pids)
        return self.create(params,mode=source['mode'],idempotency_key=key,_confirmed_source=source)

    def _claim(self,run,scope,key,*,resume_existing=False):
        op=scope+':'+_key(key)
        if op in run['operation_keys'] and (not resume_existing or run['busy']):return False
        self._maintenance()
        if run['busy']:raise UserError('当前操作尚未结束，请稍候',409)
        if sum(bool(r.get('busy')) for r in self.runs.values())>=MAX_ACTIVE_RUNS:
            raise UserError('当前学习机任务较多，请等待已有任务完成后重试',429)
        run['operation_keys'][op]={'at':time.time()};run.update(busy=True,error='')
        return True

    def create_shared_canvas(self,params,idempotency_key):
        """Select frozen source art, then plan one natural mother per crop family."""
        key='shared-canvas-'+hashlib.sha256(_key(idempotency_key).encode()).hexdigest()
        if not isinstance(params,dict):raise UserError('请选择来源图片和目标版位')
        signature=hashlib.sha256(json.dumps(params,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        with self.engine.lock:
            self._maintenance();index=self.engine.document(INDEX,{'creates':{}})
            old=index['creates'].get(key)
            if old:
                if old['signature']!=signature:raise UserError('重复操作标识对应的来源或目标已改变',409)
                return self._public(self._run(old['id']))
        from .master_canvas_support import freeze_adaptation
        rid=uuid.uuid4().hex;directory=Path(self.engine.settings.output)/'.cache'/'learning-runs'/rid
        directory.mkdir(parents=True,exist_ok=True)
        try:
            frozen=freeze_adaptation(self.engine,params,directory,source_runtime=self)
            if frozen['target_kind']=='learning' and frozen['mode']!='real':
                raise UserError('制作学习机共用母版请选择正式制作的来源图片',409)
        except Exception:
            shutil.rmtree(directory,ignore_errors=True);raise
        compiled=frozen['compiled'];baseline=frozen.pop('inherited_baseline');now=time.time()
        approval={**frozen.pop('source_approval'), 'baseline_version':1,'sha256':baseline['sha256'],
                  'mode':frozen['mode'],'confirmed_at':now}
        masters=[dict(id=m['id'],group_id=m['group_id'],version=0,status='not_generated',versions=[],
                      prompt=m['prompt'],reuse_baseline=False,content_mode=m['content_mode']) for m in compiled['masters']]
        outputs=[dict(id=o['output_id'],placement_id=o['placement_id'],platform=o['platform'],name=o['name'],
                      image_index=o['image_index'],width=o['target_width'],height=o['target_height'],
                      master_id=o['master_id'],version=0,status='waiting_for_baseline_confirmation',versions=[]) for o in compiled['outputs']]
        label=frozen.get('source_summary',{}).get('name') or frozen['params'].get('t1') or '来源图片'
        run={**frozen,'id':rid,'directory':str(directory),'name':label[:24]+' · 共用母版',
             'created_at':now,'updated_at':now,'revision':0,'busy':False,'status':'baseline_confirmed',
             'baseline':baseline,'baseline_versions':[],'approval':approval,'masters':masters,'outputs':outputs,
             'suite':{'status':'not_started','baseline_version':None},'packages':[],'operation_keys':{},
             'create_key':key,'create_signature':signature}
        with self.engine.lock:
            self._maintenance();index=self.engine.document(INDEX,{'creates':{}})
            old=index['creates'].get(key)
            if old:
                shutil.rmtree(directory,ignore_errors=True)
                if old['signature']!=signature:raise UserError('重复操作标识对应的来源或目标已改变',409)
                return self._public(self._run(old['id']))
            self.runs[rid]=run;self._save(run)
            index['creates'][key]={'id':rid,'signature':signature};self.engine.put_document(INDEX,index)
            return self._public(run)

    def _launch(self,run,work):
        def invoke():
            try:work()
            except Exception as exc:
                with self.engine.lock:
                    if not self._closed:run.update(status='failed',error=exc.message if isinstance(exc,UserError) else '学习机操作未完成，请检查配置后重试')
            finally:
                with self.engine.lock:
                    if not self._closed:run['busy']=False;self._save(run)
                    self._threads.discard(threading.current_thread())
        thread=threading.Thread(target=invoke,name='learning-run-'+run['id'],daemon=True)
        self._threads.add(thread);thread.start()

    def _checked_file(self,run,row,path_key='raw_path'):
        path=Path(row.get(path_key,''))
        roots=(Path(run['directory']).resolve(),(Path(self.engine.settings.output)/'.restored').resolve())
        if not any(path.resolve().is_relative_to(root) for root in roots):raise UserError('图片来源不属于本任务',409)
        if not path.is_file() or _digest(path)!=row.get('sha256'):raise UserError('图片文件缺失或校验失败，请重新生成',409)
        return path

    def _image_result(self,run,result,output,ratio):
        if result.get('simulated') is not (run['mode']=='simulation'):
            raise UserError('图片生成模式与本任务不一致，不能确认或导出')
        source=Path(result['source']);root=Path(run['directory']).resolve()
        try:source.resolve().relative_to(root)
        except ValueError:raise UserError('生成图片没有保存在本任务目录') from None
        if source.resolve()!=Path(output).resolve():raise UserError('生成图片与本次请求的输出身份不一致')
        if not source.is_file():raise UserError('生成图片尚未落盘')
        a,b=map(int,ratio.split(':'))
        with Image.open(source) as image:
            if image.width*image.height>40000000 or abs(image.width/image.height-a/b)>1e-6:
                raise UserError('生成图片与固定母版比例不一致，请重新生成')
            image.verify()
        digest=_digest(source)
        if result.get('sha256') and result['sha256']!=digest:raise UserError('生成图片校验失败')
        changes={'raw_path':str(source),'sha256':digest,'status':'done','simulated':run['mode']=='simulation',
                 'provider_task_id':result.get('provider_task_id'),'query_required':False}
        if result.get('actual_prompt'):changes['prompt']=result['actual_prompt']
        if result.get('reference_bindings') is not None:changes['reference_bindings']=copy.deepcopy(result['reference_bindings'])
        if result.get('provider_original_path'):
            original=Path(result['provider_original_path'])
            allowed=(root,(Path(self.engine.settings.output)/'.restored').resolve())
            if not any(original.resolve().is_relative_to(folder) for folder in allowed) or not original.is_file() or _digest(original)!=result.get('provider_original_sha256'):
                raise UserError('供应商原图校验失败')
            changes.update(provider_original_path=str(original),provider_original_sha256=result['provider_original_sha256'])
        return changes

    def _execution_path(self,run,row,expected):
        """Resume a restored receipt in a fresh execution area, never its archive."""
        expected=Path(expected);old=Path(row.get('raw_path',expected))
        if old.resolve()!=expected.resolve() and (row.get('query_required') or self._has_receipt(row)):
            restored=(Path(self.engine.settings.output)/'.restored').resolve()
            if not old.resolve().is_relative_to(restored):raise UserError('待恢复图片不属于已验证恢复目录',409)
            from scripts.render import task_state_path
            before,after=task_state_path(old),task_state_path(expected)
            expected.parent.mkdir(parents=True,exist_ok=True)
            if before.exists() and not after.exists():shutil.copyfile(before,after)
            if old.is_file() and not expected.exists():shutil.copyfile(old,expected)
        return expected

    def _canvas_job(self,run,entry,output,kind):
        from .master_canvas import build_guide
        index=entry['source_index'];source=run['sources'][index-1]
        path=self._checked_file(run,{'raw_path':source['path'],'sha256':source['sha256']})
        guide_path=Path(run['directory'])/'canvas-guides'/entry['id']/(source['sha256']+'.png')
        group=entry.get('canvas_plan') or entry
        with getattr(self.engine,'processing_slots',nullcontext()):guide=build_guide(path,guide_path,group)
        guide_purpose=('目标画幅与共同安全区；主体位置按删减内容后的构图重新安排' if _removed_module(entry)
                       else '布局草稿，原图缩小位置与共同安全区；色块只是待画满的背景')
        refs=[dict(slot=1,kind='canvas_guide',path=guide['path'],sha256=guide['sha256'],purpose=guide_purpose),
              dict(slot=2,kind='source_picture',path=str(path),sha256=source['sha256'],purpose='本张已选来源的人物、画风、场景与文字；旧Logo和制作辅助标记不作为保留项')]
        return dict(id=entry['id'],kind='shared_canvas_master',prompt=entry['prompt'],aspect_ratio=entry['aspect_ratio'],
                    model=run['params']['image_model'],output=str(output),reference_bindings=refs,canvas_plan=copy.deepcopy(group),
                    simulation=run['mode']=='simulation',allowed_text=entry['allowed_text'],
                    content_safe_area=group['content_safe_box'],shared_safe_area=group['shared_keep_box'],
                    stop_marker=str(Path(run['directory'])/'STOP'),
                    upload_cache=str(self.engine.settings.state_dir/'learning-reference-upload-cache.json'))

    def _job(self,run,entry,output,kind,baseline=None):
        from .learning_runtime_support import resolve_bindings
        if run.get('kind')=='shared_canvas_adaptation':return self._canvas_job(run,entry,output,kind)
        if kind=='master' and entry.get('concept_route')=='background':
            from .learning_background import prepare_job
            width,height=(n*96 for n in map(int,entry['aspect_ratio'].split(':')))
            with getattr(self.engine,'processing_slots',nullcontext()):
                job=prepare_job(run,self._checked_file(run,baseline),output,width,height,entry['allowed_text'])
            return {**job,'id':entry['id'],'stop_marker':str(Path(run['directory'])/'STOP'),
                    'upload_cache':str(self.engine.settings.state_dir/'learning-reference-upload-cache.json')}
        refs=resolve_bindings(run,entry.get('reference_bindings',[]),
                              baseline_path=baseline.get('raw_path') if baseline else None,
                              baseline_sha256=baseline.get('sha256') if baseline else None)
        return dict(id=entry.get('id',kind),kind=kind,prompt=entry['prompt'],aspect_ratio=entry['aspect_ratio'],
                    model=run['params']['image_model'],output=str(output),reference_bindings=refs,
                    simulation=run['mode']=='simulation',allowed_text=entry.get('allowed_text',{}),
                    content_safe_area=entry.get('content_safe_area') or entry.get('shared_safe_area'),
                    main_visual_framing=copy.deepcopy(entry.get('main_visual_framing')),
                    shared_safe_area=entry.get('shared_safe_area'),stop_marker=str(Path(run['directory'])/'STOP'),
                    upload_cache=str(self.engine.settings.state_dir/'learning-reference-upload-cache.json'))

    def _submit_image(self,run,job,progress,*,start=False):
        from .learning_executor import LearningExecutionError
        from .scene_planner import PlanningStopped
        import render
        result=Future()
        receipt=render.task_state_path(Path(job['output']))

        def dispatch(attempt=0,task_id=None,timer=None):
            with self.engine.lock:
                if timer:self._query_retries.pop(timer,None)
                if result.done():return
                if self._closed:
                    result.set_exception(PlanningStopped());return
                request_job={**job,'recover_existing':True} if not job['simulation'] and progress.get('query_required') else job.copy()
                if task_id:request_job['query_task_id']=task_id
                if attempt:request_job['recover_existing']=True
                def work():
                    if start:
                        with self.engine.lock:
                            if self._closed:raise PlanningStopped()
                            progress['status']='generating'
                            if job.get('kind')=='baseline':progress.setdefault('timing',{})['worker_started_at']=time.time()
                            self._save(run)
                    return self.executor.generate_image(request_job,self.stop_event)
                try:
                    submit_for=getattr(self.engine.pool,'submit_for',None)
                    future=submit_for('learning:'+run['id'],work) if submit_for else self.engine.pool.submit(work)
                except Exception as error:
                    result.set_exception(error);return
            future.add_done_callback(lambda ready: finished(ready,attempt))

        def finished(future,attempt):
            try:
                value=future.result()
                error=None
            except Exception as exc:
                value=None
                error=exc
            with self.engine.lock:
                if result.done():return
                if (not self._closed and not job['simulation']
                        and isinstance(error,LearningExecutionError) and error.reason_code=='unknown' and error.query_required):
                    import kie_mailbox
                    task_id=error.state.get('task_id')
                    try:saved=render.load_task_state(receipt)
                    except render.KieError:saved={}
                    delay=kie_mailbox.wait_delay(saved,attempt,getattr(self.engine.settings,'receipt_service',''))
                    if task_id and saved.get('task_id')==task_id and attempt<len(render.QUERY_RETRY_DELAYS):
                        delay=render.QUERY_RETRY_DELAYS[attempt]
                    if delay is not None:
                        progress['provider_query_retry']=attempt+1
                        self._save(run)
                        timer=threading.Timer(delay,lambda: dispatch(attempt+1,task_id,timer))
                        timer.daemon=True
                        self._query_retries[timer]=result
                        timer.start()
                        return
                if progress.pop('provider_query_retry',None):
                    self._save(run)
                if error is not None:result.set_exception(error)
                else:result.set_result(value)

        dispatch()
        return result

    def _failure(self,row,exc):
        if getattr(exc,'reason_code',None) in ('rate_limited','upload_limit') and hasattr(self.engine,'note_rate_limit'):
            self.engine.note_rate_limit()
        row.update(status='failed',error=exc.message if isinstance(exc,UserError) else '图片处理未完成，请重试',
                   query_required=bool(getattr(exc,'query_required',False)),
                   reason_code=getattr(exc,'reason_code','processing_failed'))

    def _record_generated(self,run,row,entry,changes,*,single=False):
        from .learning_visual import MODEL
        with self.engine.lock:
            row.update(changes)
            allowed=entry.get('allowed_text',{})
            text_expected=bool(allowed.get('t1') or allowed.get('cta'))
            removed=_removed_module(entry)
            if run['mode']=='real' and run.get('target_kind')!='ordinary' and (text_expected or removed or run['params'].get('concept')):
                row['visual_review']=dict(status='reviewing',model=getattr(self.executor,'audit_model',None) or MODEL,
                                          original=copy.deepcopy(changes),text_expected=text_expected,removed_ad_module=removed)
                if effort:=getattr(self.executor,'audit_effort',None):
                    row['visual_review']['reasoning_effort']=effort
            if single or row.get('visual_review'):row['status']='processing'
            self._save(run)

    def _visual_update(self,run,review,**fields):
        with self.engine.lock:
            review.update(fields)
            self._save(run)

    def _visual_checks(self,run,row,entry,stage,source,reference=None):
        from .learning_visual import brush_mark_target, clean, focus_targets
        review=row['visual_review'];allowed=entry['allowed_text']
        reviewer=getattr(self.executor,'for_visual_review',lambda _review:self.executor)(review)
        removed=_removed_module(entry)
        inspection={'removed_module':removed} if removed else {}
        verify=stage+'_verify'
        first=review.get(stage)
        if not first:
            first=reviewer.inspect_typography(source,allowed,False,reference,self.stop_event,**inspection)
            self._visual_update(run,review,**{stage:first})
        second=review.get(verify)
        retrying=any(r['stage'] in (stage,verify) and r['verdict']!='unavailable' for r in review.get('history',[]))
        if first['verdict']!='unavailable' and not second and (not clean(first) or retrying):
            layout_issues={'crop','overlap','composition'}
            compare=reference if any(i['kind'] in layout_issues for i in first['issues']) else None
            second=reviewer.inspect_typography(source,allowed,True,compare,self.stop_event,**inspection)
            self._visual_update(run,review,**{verify:second})
        field=stage+'_focus'
        focus=review.get(field)
        if not focus:
            targets=focus_targets(allowed,first,second)
            if targets:
                focus=reviewer.inspect_suspect_text(source,targets,self.stop_event)
                self._visual_update(run,review,**{field:focus})
        field=stage+'_brush'
        brush=review.get(field)
        if not brush and run['params'].get('concept') and not entry.get('reuse_baseline'):
            target=brush_mark_target(allowed,first,second)
            if target:
                original=self._checked_file(run,run['baseline'])
                brush=reviewer.inspect_brush_mark(source,original,target,self.stop_event)
                self._visual_update(run,review,**{field:brush})
        return first,second,focus,brush

    def _repair_typography(self,run,row,entry):
        from .learning_visual import repair_job, fit_repair
        from scripts.render import task_state_path
        review=row['visual_review']
        operation=review.get('repair')
        if not operation:
            directory=Path(run['directory'])/'typography'/row['id']/f"v{row['version']}"
            job=repair_job(directory/'native.png',review['original'],entry,review['confirmed_issues'],
                           str(Path(run['directory'])/'STOP'),
                           str(self.engine.settings.state_dir/'learning-reference-upload-cache.json'))
            operation=dict(job=job,receipt_path=str(task_state_path(Path(job['output']))))
            self._visual_update(run,review,repair=operation,status='repairing')
        if operation.get('result'):
            return operation['result']
        job=copy.deepcopy(operation['job'])
        job['stop_marker']=str(Path(run['directory'])/'STOP')
        job['upload_cache']=str(self.engine.settings.state_dir/'learning-reference-upload-cache.json')
        restored=(Path(self.engine.settings.output)/'.restored').resolve()
        receipt=Path(operation['receipt_path'])
        native=Path(job['output'])
        if receipt.resolve().is_relative_to(restored):
            # Backup keeps the receipt independently of the provider image.
            native=Path(run['directory'])/'typography'/row['id']/f"v{row['version']}"/'native.png'
            journal=task_state_path(native)
            native.parent.mkdir(parents=True,exist_ok=True)
            if not journal.exists():shutil.copyfile(receipt,journal)
            if Path(job['output']).is_file() and not native.exists():shutil.copyfile(job['output'],native)
            job['output']=str(native)
            with self.engine.lock:
                operation.update(job=copy.deepcopy(job),receipt_path=str(journal));self._save(run)
        if not native.resolve().is_relative_to(Path(run['directory']).resolve()):
            raise UserError('已恢复的修复任务缺少可用回执，请检查备份记录',409)
        if row.get('query_required') and not task_state_path(native).is_file():
            raise UserError('原修复任务回执缺失，请检查备份记录',409)
        result=self._submit_image(run,job,row).result()
        if (result.get('simulated') is not False or Path(result['source']).resolve()!=native.resolve()
                or not native.is_file() or _digest(native)!=result.get('sha256')):
            raise UserError('文字修复图校验失败')
        fitted=fit_repair(native,native.with_name('fitted.png'),entry['aspect_ratio'])
        candidate=self._image_result(run,{**result,'source':str(fitted),'sha256':_digest(fitted),
                                          'provider_original_path':str(native),'provider_original_sha256':result['sha256']},
                                     fitted,entry['aspect_ratio'])
        with self.engine.lock:
            operation['result']=candidate
            row['query_required']=False
            self._save(run)
        return candidate

    def _visual_hold(self,run,row,review,status,message):
        with self.engine.lock:
            row.update(status='visual_hold',error=message,query_required=False)
            review['status']=status
            self._save(run)
        return False

    def _suite_recheck_passed(self,run,row,entry,stage,source,first,second,focus,brush,reference=None):
        """One automatic adjudication per candidate. Never waive a confirmed defect."""
        from .learning_visual import clean, confirmed_issues, text_matches
        review=row['visual_review'];allowed=entry['allowed_text']
        if self.stop_event.is_set() or not (self.auto_suite_review or
                self._review_at_delivery(run) and review.get('text_expected',True)):
            return False
        reviewer=getattr(self.executor,'for_visual_review',lambda _review:self.executor)(review)
        if confirmed_issues(first,second,allowed,focus) or (brush or {}).get('verdict')=='review':
            return False
        checks=[item for item in (first,second,focus,brush) if item]
        defects=[issue for item in checks for issue in item.get('issues',[])]
        # Structural failures and missing content never pass via this tie-break.
        if any(issue['kind'] not in {'glyph','blur','wrong_text'} for issue in defects):
            return False
        if any(item.get('retryable') is False for item in checks if item['verdict']=='unavailable'):
            return False
        if defects and not any(item.get('text_matches') is True for item in (first,second) if item):
            return False
        field=stage+'_suite_recheck'
        result=review.get(field)
        if not result:
            removed=_removed_module(entry)
            extra={'removed_module':removed} if removed else {}
            result=reviewer.inspect_typography(source,allowed,True,reference,self.stop_event,**extra)
            self._visual_update(run,review,**{field:result})
        return clean(result) and not result.get('issues') and text_matches(result,allowed)

    def _visual_gate(self,run,row,entry,*,single=False,automatic=False):
        from .learning_visual import composition_issue, confirmed_issues, readable_outline_only, review_passed
        review=row.get('visual_review')
        if not review or review['status']=='approved' or row.get('final_review'):return True
        final_check=self._review_at_delivery(run) and review.get('text_expected',True)
        automatic=automatic or final_check
        original=review['original']
        source=self._checked_file(run,original)
        with self.engine.lock:
            row.update(status='processing',error='')
            if not review.get('repair'):row['query_required']=False
            self._save(run)
        allowed=entry['allowed_text']
        removed=_removed_module(entry)
        stage='before'
        approved=original

        def unresolved(status,message):
            # Finish sizing from the checked pixels, without claiming model or human approval.
            if not final_check or self.stop_event.is_set():
                return self._visual_hold(run,row,review,status,message)
            reason='uncertain'
            if status=='unavailable':reason='unavailable'
            elif composition_issue(first,second):reason='composition'
            elif confirmed_issues(first,second,allowed,focus):reason='defect'
            candidate=dict(reason=reason,stage=stage,source_sha256=approved['sha256'],
                           t1=allowed.get('t1',''),cta=allowed.get('cta',''))
            with self.engine.lock:
                review['status']=status
                row.update(approved,status='processing' if single else 'done',error='',query_required=False,
                           final_review=candidate)
                self._save(run)
            return True

        def audit_image(path,digest):
            box=entry.get('concept_audit_box')
            if not box or single and not removed:return path
            from .learning_background import _atomic_image
            audit=Path(run['directory'])/'typography'/'audit-crops'/row['id']/(digest+'.png')
            with Image.open(path) as image:
                bounds=tuple(round(n*d) for n,d in zip(box,(*image.size,*image.size)))
                _atomic_image(image.crop(bounds),audit,immutable=True)
            return audit
        manual=review.get('manual',{}).get('before',{})
        if not review.get('repair') and manual.get('action')=='repair':
            self._visual_update(run,review,confirmed_issues=manual['issues'])
        elif not review.get('repair'):
            audition=audit_image(source,original['sha256'])
            first,second,focus,brush=self._visual_checks(run,row,entry,stage,audition)
            outline_ok=bool(getattr(self.executor,'delivery_standard',False)
                            and (focus or {}).get('verdict')!='repair'
                            and (brush or {}).get('verdict')!='review'
                            and readable_outline_only(first,second,allowed))
            if outline_ok:self._visual_update(run,review,approved_with='readable_outline')
            passed=outline_ok or review_passed(first,second,focus,allowed,brush) or (automatic and
                self._suite_recheck_passed(run,row,entry,stage,audition,first,second,focus,brush))
            if not passed and manual.get('action')!='accept':
                if 'unavailable' in (first['verdict'],(second or {}).get('verdict'),(focus or {}).get('verdict'),(brush or {}).get('verdict')):
                    return unresolved('unavailable','AI 审核暂未完成，请重试审核。')
                if removed and composition_issue(first,second):
                    return unresolved('needs_review','删减内容后构图需调整，请查看主体、正文和留白。')
                if not review.get('text_expected',True):
                    return unresolved('needs_review','无字母版仍有疑点，请检查残字、按钮或主视觉。')
                issues=confirmed_issues(first,second,allowed,focus)
                if not issues:
                    return unresolved('needs_review','AI 审核发现疑点，请核对原图。')
                self._visual_update(run,review,confirmed_issues=issues)
        needs_repair=bool(review.get('confirmed_issues'))
        if needs_repair:
            self._visual_update(run,review,status='repairing')
            approved=self._repair_typography(run,row,entry)
            repaired=self._checked_file(run,approved)
            stage='after'
            self._visual_update(run,review,status='reviewing_repair')
            audition=audit_image(repaired,approved['sha256'])
            first,second,focus,brush=self._visual_checks(run,row,entry,stage,audition,source)
            outline_ok=bool(getattr(self.executor,'delivery_standard',False)
                            and (focus or {}).get('verdict')!='repair'
                            and (brush or {}).get('verdict')!='review'
                            and readable_outline_only(first,second,allowed))
            if outline_ok:self._visual_update(run,review,approved_with='readable_outline')
            passed=outline_ok or review_passed(first,second,focus,allowed,brush) or (automatic and
                self._suite_recheck_passed(run,row,entry,stage,audition,first,second,focus,brush,source))
            if not passed and review.get('manual',{}).get(stage,{}).get('action')!='accept':
                if 'unavailable' in (first['verdict'],(second or {}).get('verdict'),(focus or {}).get('verdict'),(brush or {}).get('verdict')):
                    return unresolved('unavailable','修复图已保存，请重试 AI 审核。')
                return unresolved('needs_review','修复图仍有疑点，请核对后再扩版。')
        with self.engine.lock:
            review['status']='approved'
            review['approved_by']='human' if review.get('manual',{}).get(stage,{}).get('action')=='accept' else 'luna'
            row.update(approved,status='processing' if single else 'done',error='',query_required=False)
            self._save(run)
        return True

    def resolve_visual_review(self,rid,kind,image_id,action,version,sha256,key):
        from .learning_visual import brush_mark_target, clean, composition_issue, focus_targets, TYPOGRAPHY
        _key(key)
        with self.engine.lock:
            run=self._run(rid);self._maintenance();self._approved(run)
            rows=run['masters'] if kind=='master' else run['outputs']
            row=next((r for r in rows if r['id']==image_id),None)
            review=(row or {}).get('visual_review')
            if review and review.get('decision_key')==key:return self._public(run)
            if action=='recompose' and 'canvas-master-'+image_id+':'+key in run['operation_keys']:
                return self._public(run)
            if run['busy']:raise UserError('本批仍在制作，请稍后复核',409)
            if not review or row['version']!=version:
                raise UserError('审核版本已更新，请重新读取',409)
            if sum(bool(r.get('busy')) for r in self.runs.values())>=MAX_ACTIVE_RUNS:
                raise UserError('当前学习机任务较多，请等待已有任务完成后重试',429)
            if action=='clean_lettering' and kind=='master' and run['mode']=='real' and row['status']=='done' \
                    and review['status']=='approved' and review.get('text_expected',True):
                if row.get('sha256')!=sha256:raise UserError('审核图片已更新，请重新读取',409)
                targets=[o for o in run['outputs'] if o['master_id']==image_id]
                if any(o.get('background_repair_pending') or o.get('query_required') for o in targets):
                    raise UserError('请先恢复本组已有处理',409)
                self._checked_file(run,row)
                saved={field:copy.deepcopy(row[field]) for field in (
                    'raw_path','sha256','prompt','reference_bindings','provider_task_id',
                    'provider_original_path','provider_original_sha256','baseline_version','reuse_baseline') if field in row}
                self._new_version(row)
                row.update(saved,status='visual_hold')
                issues=[dict(kind='glyph',target='',where='正文和按钮',detail='已确认存在需清理的字面或描边问题')]
                row['visual_review']=dict(status='needs_review',model=review['model'],original=saved,text_expected=True,
                    removed_ad_module=review.get('removed_ad_module'),decision_key=key,
                    manual={'before':dict(action='repair',issues=issues,sha256=sha256,at=time.time())})
                if review.get('reasoning_effort'):
                    row['visual_review']['reasoning_effort']=review['reasoning_effort']
                for output in targets:
                    self._new_version(output)
                self._save(run)
                return self.regenerate_canvas_master(rid,image_id,key,row['version'],_review_resume=True)
            if row.get('final_review'):raise UserError('请在成品页查看并选择当前版本',409)
            if review['status']=='approved':raise UserError('审核已通过，请重新读取当前版本',409)
            candidate=review.get('repair',{}).get('result')
            stage='after' if candidate else 'before'
            item=candidate or review['original']
            if item['sha256']!=sha256:raise UserError('审核图片已更新，请重新读取',409)
            first,second=review.get(stage),review.get(stage+'_verify')
            if action=='recompose' and kind=='master' and review['status']=='needs_review' \
                    and review.get('removed_ad_module') and composition_issue(first,second):
                return self.regenerate_canvas_master(rid,image_id,key,version,_review_resume=True,_redraw_review=True)
            if action=='finish':
                # Old held rows already have an image. Keep every stored read and repair receipt.
                if (not self._review_at_delivery(run) or not review.get('text_expected',True)
                        or row['status']!='visual_hold' or review['status'] not in ('unavailable','needs_review')
                        or row.get('baseline_version')!=run['baseline']['version']
                        or row.get('query_required') or self._public_row(run,row,kind).get('kie_recovery_action')):
                    raise UserError('当前图片不支持继续制作，请刷新后查看状态',409)
                if kind=='master' and any(o['master_id']==image_id and
                        (o.get('background_repair_pending') or o.get('query_required')) for o in run['outputs']):
                    raise UserError('请先恢复该组尚未完成的图片处理',409)
            elif action=='retry' and review['status'] in ('unavailable','needs_review'):
                if kind=='master':
                    entry=next(m for m in run['compiled']['masters'] if m['id']==image_id)
                else:
                    from .learning_runtime_support import compile_single
                    entry=compile_single(run,image_id)
                allowed=entry['allowed_text']
                if run['params'].get('concept') and not entry.get('reuse_baseline') and brush_mark_target(allowed,first,second):
                    fields=(stage+'_brush',)
                elif focus_targets(allowed,first,second):
                    fields=(stage+'_focus',)
                else:
                    fields=(stage,stage+'_verify',stage+'_focus',stage+'_brush')
                if review.get(stage+'_suite_recheck',{}).get('verdict')=='unavailable':
                    fields=(*fields,stage+'_suite_recheck')
                for field in fields:
                    result=review.get(field)
                    if result and (review['status']=='needs_review' or result['verdict']=='unavailable'):
                        review.setdefault('history',[]).append(dict(stage=field,**review.pop(field)))
            elif action=='accept' and review['status']=='needs_review' and (not candidate or any(clean(r) for r in (first,second))):
                review.setdefault('manual',{})[stage]=dict(action=action,sha256=sha256,at=time.time())
            elif action=='repair' and stage=='before' and review.get('text_expected',True) and not review.get('repair') and review['status']=='needs_review':
                if review.get('removed_ad_module') and composition_issue(first,second):
                    raise UserError('请先处理构图问题，再确认文字清修',409)
                issues=[i for r in (first,second) if r for i in r['issues'] if i['kind'] in TYPOGRAPHY]
                if not issues:raise UserError('请先确认可见的文字问题',409)
                review.setdefault('manual',{})[stage]=dict(action=action,issues=issues,sha256=sha256,at=time.time())
            else:
                raise UserError('当前审核状态不支持这个操作',409)
            review['decision_key']=key
            self._save(run)
            if kind=='output':return self.regenerate_output(rid,image_id,key,expected_version=version)
            return self.regenerate_canvas_master(rid,image_id,key,version,_review_resume=True)

    def generate_baseline(self,rid,idempotency_key,resume=False):
        with self.engine.lock:
            run=self._run(rid)
            if run['params'].get('concept'):raise UserError('本批来源是上传概念图，请查看并确认原图',409)
            if run.get('kind')=='shared_canvas_adaptation':raise UserError('来源图片已冻结，请选择新的来源创建母版批次',409)
            if any(row.get('query_required') for row in [*run['masters'],*run['outputs']]):
                raise UserError('仍有图片状态不明，请先恢复已有图片查询，再重新生成基准图',409)
            if not self._claim(run,'baseline',idempotency_key):return self._public(run)
            old=run['baseline'];recover=bool(old.get('query_required') or old.get('status')=='interrupted' and self._has_receipt(old))
            if resume and not recover:
                run['busy']=False;raise UserError('当前基准图没有待恢复的供应商任务',409)
            if recover:
                baseline=old
                path=self._execution_path(run,baseline,Path(run['directory'])/'baselines'/f"v{baseline['version']}.png")
                baseline.update(status='queued',raw_path=str(path))
            else:
                # The selected baseline need not be the highest version on disk.
                history=run['baseline_versions']
                if old.get('version'):
                    history.append(copy.deepcopy(old))
                    history.sort(key=lambda row:row['version'])
                version=history[-1]['version']+1 if history else 1
                baseline=dict(id='baseline',version=version,status='queued',
                              raw_path=str(Path(run['directory'])/'baselines'/f'v{version}.png'))
                run['baseline']=baseline
            run.update(status='generating_baseline',approval=None);self._save(run)
            def work():
                try:
                    if not recover:
                        def plan_scene():
                            with self.engine.lock:
                                baseline.update(status='planning',timing={'planning_started_at':time.time()})
                                self._save(run)
                            return self.executor.plan_scene(run,self.stop_event)
                        with self.engine.lock:
                            baseline.update(status='waiting_for_planning')
                            self._save(run)
                        scene=self.engine.planning_pool.submit(plan_scene).result()
                        from .learning_runtime_support import compile_baseline
                        entry=compile_baseline(run,scene)
                        with self.engine.lock:
                            baseline.update(scene_plan=scene,prompt=entry['prompt'],entry=entry,status='queued')
                            baseline['timing']['planning_finished_at']=time.time()
                            self._save(run)
                    else:entry=baseline['entry']
                    if self.stop_event.is_set():return
                    job=self._job(run,entry,baseline['raw_path'],'baseline')
                    result=self._submit_image(run,job,baseline,start=True).result()
                    changes=self._image_result(run,result,baseline['raw_path'],entry['aspect_ratio'])
                    with self.engine.lock:
                        if not self._closed:
                            baseline.update(changes)
                            timing=baseline.setdefault('timing',{})
                            submitted=result.get('state',{}).get('submitted_at')
                            if type(submitted) in (int,float):timing['submitted_at']=submitted
                            timing['ready_at']=time.time()
                            run['status']='waiting_for_confirmation';self._save(run)
                except Exception as exc:
                    with self.engine.lock:
                        if not self._closed:self._failure(baseline,exc);run.update(status='failed',error=baseline['error']);self._save(run)
            self._launch(run,work)
            return self._public(run)

    def _baseline_selection_blocker(self,run):
        if run.get('kind')=='shared_canvas_adaptation' or run['params'].get('concept'):
            return '本批次使用固定来源图，不能切换基准图。'
        if run['busy'] or run['id'] in self._packaging:
            return '请等待当前操作结束后再切换基准图。'
        for row in (run['baseline'],*run['masters'],*run['outputs']):
            if row.get('query_required') or row.get('provider_query_retry') or row.get('background_repair_pending'):
                return '请先恢复未完成的图片或背景任务，再切换基准图。'
            if row.get('status')=='interrupted' and self._has_receipt(row):
                return '请先恢复中断的图片任务，再切换基准图。'
            if row.get('status')=='failed' and run['mode']=='real':
                from .kie_recovery import pending_receipt
                target=self._kie_target(run,row)
                if target and pending_receipt(target[1]):
                    return '还有图片未收到生图回执，请等待原任务查询完成。'
        return None

    def select_baseline(self,rid,baseline_version,*,expected_version,expected_revision,sha256):
        """Select a frozen revision without generating, confirming or overwriting any image."""
        if (any(type(v) is not int or v<=0 for v in (baseline_version,expected_version,expected_revision))
                or not isinstance(sha256,str) or not re.fullmatch('[a-f0-9]{64}',sha256)):
            raise UserError('请刷新后重新选择已完成的基准图',409)

        def target():
            self._maintenance()
            run=self._run(rid)
            if reason:=self._baseline_selection_blocker(run):
                raise UserError(reason,409)
            current=run['baseline']
            if current['version']==baseline_version and current.get('sha256')==sha256 and current['status']=='done':
                # A repeated click or lost response must not invalidate a later confirmation.
                return run,None
            if current['version']!=expected_version or run['revision']!=expected_revision:
                raise UserError('基准图或任务已更新，请刷新后重新选择',409)
            selected=next((v for v in run['baseline_versions'] if v['version']==baseline_version),None)
            if (not selected or selected.get('id')!='baseline' or selected.get('status')!='done'
                    or selected.get('sha256')!=sha256 or selected.get('query_required')
                    or selected.get('simulated') is not (run['mode']=='simulation')):
                raise UserError('所选基准图未完成、已变化或制作模式不一致',409)
            return run,selected

        with self.engine.lock:
            run,selected=target()
            if selected is None:return self._public(run)
            directory=run['directory']
            proof=dict(raw_path=selected.get('raw_path',''),sha256=sha256)
        self._checked_file({'directory':directory},proof)
        with self.engine.lock:
            run,selected=target()
            if selected is None:return self._public(run)
            if run['directory']!=directory or selected.get('raw_path')!=proof['raw_path']:
                raise UserError('基准图文件已变化，请刷新后重新选择',409)
            # Move the original rows, including their prompts, asset bindings and receipts.
            history=[v for v in run['baseline_versions'] if v is not selected]
            history.append(run['baseline'])
            history.sort(key=lambda row:row['version'])
            updated={**run,'baseline':selected,'baseline_versions':history,'approval':None,
                     'status':'waiting_for_confirmation','error':''}
            self._save(updated)
            self.runs[rid]=updated
            return self._public(updated)

    @staticmethod
    def _suite_ready(run,baseline):
        return (run['suite'].get('status')=='completed' and run['suite'].get('baseline_version')==baseline['version']
                and all(o['status']=='done' and o.get('baseline_version')==baseline['version'] for o in run['outputs']))

    def confirm_baseline(self,rid,baseline_version):
        with self.engine.lock:
            run=self._run(rid);self._maintenance();baseline=run['baseline']
            if run['busy'] or type(baseline_version) is not int or baseline_version!=baseline['version'] or baseline['status']!='done':
                raise UserError('请先查看本次已完成的基准图，再确认当前版本',409)
            self._checked_file(run,baseline)
            run['approval']=dict(confirmed=True,baseline_version=baseline_version,sha256=baseline['sha256'],mode=run['mode'],confirmed_at=time.time())
            run['status']='completed' if self._suite_ready(run,baseline) else 'baseline_confirmed'
            self._save(run)
            return self._public(run)

    def _approved(self,run):
        baseline=run['baseline'];approval=run.get('approval') or {}
        if (baseline['status']!='done' or not approval.get('confirmed') or approval.get('baseline_version')!=baseline['version']
                or approval.get('sha256')!=baseline.get('sha256') or approval.get('mode')!=run['mode']):
            raise UserError('请先查看并确认当前基准图',409)
        self._checked_file(run,baseline)
        return copy.deepcopy(baseline)

    def _new_version(self,row):
        if row.get('version'):row.setdefault('versions',[]).append({k:copy.deepcopy(v) for k,v in row.items() if k!='versions'})
        row.update(version=row.get('version',0)+1,status='queued',error='',query_required=False)
        for key in ('raw_path','path','sha256','raw_sha256','provider_task_id','provider_original_path','provider_original_sha256',
                    'reason_code','baseline_version','prompt','reference_bindings','source_master_id','source_master_version','reuse_baseline','processing','logo_template','logo_refresh_source','logo_review',
                    'export_crop_box','background_processing','background_repair_pending','background_repair_key','background_operation_id','background_native_path','background_source','background_original','background_force_ai','visual_review','final_review'):
            row.pop(key,None)
        row.pop('background_request',None)

    def _export_geometry(self,run,output,mapping,source):
        box=output.get('export_crop_box',mapping['crop_box'])
        policy=output.get('sizing_policy',mapping.get('sizing_policy'))
        if policy=='shared_canvas_crop':return box,'fixed_crop'
        if policy=='natural_if_needed':
            with Image.open(source) as image:
                ratio=Fraction(image.width,image.height);target=Fraction(output['width'],output['height'])
            difference=float(100*(1-min(ratio/target,target/ratio)))
            threshold=mapping.get('natural_background_threshold_percent',8)
            if output.get('export_crop_box') is None and difference>threshold+1e-9:
                raise UserError('该版位需要自然背景扩展，尚未完成；不会用色条代替成品',409)
            policy='fixed_crop'
        return box,policy

    def _export(self,run,output,master,source,baseline_version):
        from .learning_output import export_output
        mapping=next(o for o in run['compiled']['outputs'] if o['output_id']==output['id'])
        placement=run['placement_snapshots'][output['placement_id']]
        ext='.jpg' if placement.get('output_format')=='JPEG' else '.png'
        path=Path(run['directory'])/'outputs'/output['placement_id']/str(output['image_index'])/(f"v{output['version']}"+ext)
        with self.engine.lock:
            if not self._closed:
                if master.get('final_review'):
                    output['final_review']=copy.deepcopy(master['final_review'])
                output.update(prompt=master.get('prompt',''),reference_bindings=copy.deepcopy(master.get('reference_bindings',[])),
                              baseline_version=baseline_version,source_master_id=master['id'],source_master_version=master['version'],
                              reuse_baseline=bool(master.get('reuse_baseline')))
                self._save(run)
        logo_snapshot=output.get('logo_snapshot') or run['logo_snapshot']
        crop_box,policy=self._export_geometry(run,output,mapping,source)
        with getattr(self.engine,'processing_slots',nullcontext()):
            result=export_output(source,path,output['placement_id'],logo_snapshot,mask_snapshot=run['mask_snapshot'],
                                 crop_box=crop_box,placement_snapshot=placement,sizing_policy=policy)
            raw_sha256=_digest(source)
        compression = {}
        logo_template=copy.deepcopy(logo_snapshot['placements'][output['placement_id']]['logo_template'])
        if result['logo']['logo_applied']:
            logo_template['asset_id']=result['logo']['logo_asset_id']
        if result['format'] == 'PNG':
            compression['compression'] = {key: result[key] for key in
                                          ('bytes', 'pixel_lossless', 'palette_colors', 'alpha_palette_quantized')}
            compression['compression'].update({key: result[key] for key in ('compressor','dither') if key in result})
        with self.engine.lock:
            if not self._closed:
                output.update(status='done',path=str(path),sha256=result['sha256'],baseline_version=baseline_version,
                              raw_path=str(source),raw_sha256=raw_sha256,prompt=master.get('prompt',''),
                              reference_bindings=copy.deepcopy(master.get('reference_bindings',[])),
                              provider_task_id=master.get('provider_task_id'),
                              provider_original_path=master.get('provider_original_path'),provider_original_sha256=master.get('provider_original_sha256'),
                              sizing_policy=output.get('sizing_policy',mapping.get('sizing_policy')) or result['sizing']['sizing_policy'],
                              processing={**copy.deepcopy(result['sizing']),**compression,**copy.deepcopy(output.get('background_processing') or {}),**({'method':'shared_canvas_crop','source_box_scope':'generated_shared_canvas','full_source_preserved':False,'cv_detection_performed':False,'background_fill':'model_full_canvas','visual_review_required':True} if run.get('kind')=='shared_canvas_adaptation' else {})},
                              logo_template=logo_template,
                              source_master_id=master['id'],source_master_version=master['version'],error='',query_required=False)
                self._save(run)

    def _background_request(self,run,output,source,source_sha,master,baseline_version,*,force_ai=False,force_nonce=None):
        from . import learning_background as helper
        spec=run['placement_snapshots'][output['placement_id']]
        text=({'t1':run['params']['t1']} if spec['modules']['main_copy'] else {})
        if spec['modules']['cta']:text['cta']=run['params']['cta']
        with Image.open(source) as image:sw,sh=image.size
        mapping=next(o for o in run['compiled']['outputs'] if o['output_id']==output['id'])
        threshold=mapping.get('natural_background_threshold_percent',8)
        planned=helper.plan(sw,sh,output['width'],output['height'],run['params']['image_model'],threshold_percent=threshold)
        proof={key:copy.deepcopy(master.get(key)) for key in ('id','version','prompt','reference_bindings','reuse_baseline',
                'provider_task_id','provider_original_path','provider_original_sha256','final_review')}
        if not planned['background_needed'] and not force_ai:
            box=self._center_box(sw,sh,output['width'],output['height'])
            return dict(kind='local',source=str(source),source_sha256=source_sha,master=proof,
                        baseline_version=baseline_version,crop_box=box,threshold_percent=threshold)
        simple_background=mapping.get('simple_background',False)
        base_key=helper.reuse_key(source_sha,planned,text,simple_background=simple_background)
        key=hashlib.sha256((base_key+'\0'+str(force_nonce)).encode()).hexdigest() if force_ai else base_key
        with self.engine.lock:existing=run.setdefault('background_operations',{}).get(key)
        if existing:return dict(kind='ai',operation_id=key,master=proof,baseline_version=baseline_version)
        native=Path(run['directory'])/'backgrounds'/key/'native.png'
        with getattr(self.engine,'processing_slots',nullcontext()):
            job=helper.prepare_job(run,source,native,output['width'],output['height'],allowed_text=text,
                                   simple_background=simple_background)
        if job['reuse_key']!=base_key:raise UserError('背景扩展复用身份不一致')
        job['id']='background-'+key;job['upload_cache']=str(Path(run['directory'])/'reference-upload-cache.json')
        from render import task_state_path
        operation=dict(id=key,status='queued',job=job,source=str(source),source_sha256=source_sha,
                       master=proof,baseline_version=baseline_version,receipt_path=str(task_state_path(native)))
        with self.engine.lock:
            run['background_operations'][key]=operation;self._save(run)
        return dict(kind='ai',operation_id=key,master=proof,baseline_version=baseline_version)

    @staticmethod
    def _center_box(sw,sh,width,height):
        source=Fraction(sw,sh);target=Fraction(width,height)
        x=min(Fraction(1),target/source);y=min(Fraction(1),source/target)
        return [float((1-x)/2),float((1-y)/2),float((1+x)/2),float((1+y)/2)]

    def _finish_background(self,run,output,request):
        if request['kind']=='local':
            source=self._checked_file(run,{'raw_path':request['source'],'sha256':request['source_sha256']})
            with self.engine.lock:
                output.update(export_crop_box=request['crop_box'],sizing_policy='fixed_crop',
                              background_processing={'background_repair_kind':'local_micro_crop','ai_background_repaired':False,
                                  'content_detection':'not_performed','natural_background_threshold_percent':request['threshold_percent']})
            self._export(run,output,request['master'],source,request['baseline_version'])
        else:
            from .learning_background import crop_ai_result
            operation=run['background_operations'][request['operation_id']]
            native=self._checked_file(run,operation['result'])
            target=Path(run['directory'])/'backgrounds'/operation['id']/output['placement_id']/str(output['image_index'])/f"v{output['version']}.png"
            with getattr(self.engine,'processing_slots',nullcontext()):
                final=crop_ai_result(native,target,operation['job']['background_plan'],output['width'],output['height'])
            with self.engine.lock:
                output.update(export_crop_box=[0,0,1,1],sizing_policy='natural_if_needed',
                              background_native_path=str(native),background_source={'path':operation['source'],'sha256':operation['source_sha256']},
                              background_processing={'method':'ai_background_expansion_then_exact_export','ai_background_repaired':run['mode']=='real',
                                  'ai_repair_performed':run['mode']=='real','full_source_preserved':False,
                                  'full_source_preserved_by':'model_instruction_and_user_review','source_box_scope':'final_ai_picture',
                                  'background_fill':'ai_generated' if run['mode']=='real' else 'simulation','content_detection':'not_performed','seam_review_required':True,
                                  'ai_final_crop_box':final['actual_source_crop_box'],'guide_padding_percent':operation['job']['background_plan']['padding_percent']})
            actual=operation['result']
            proof={key:copy.deepcopy(actual.get(key)) for key in ('prompt','reference_bindings','provider_task_id','provider_original_path','provider_original_sha256')}
            parent=request.get('master') or operation['master']
            master={**parent,**proof,'id':parent['id'],'version':parent['version']}
            self._export(run,output,master,Path(final['source']),request.get('baseline_version',operation['baseline_version']))
        with self.engine.lock:
            output.update(background_repair_pending=False,query_required=False)
            output.pop('background_repair_key',None);self._save(run)

    def _enqueue_background(self,run,items,failures,futures,targets):
        """Schedule each extension once; attach later outputs to the same operation."""
        for output,request in items:
            try:
                if request['kind']=='local':self._finish_background(run,output,request);continue
                key=request['operation_id'];operation=run['background_operations'][key]
                if operation.get('restore_query_blocked'):raise UserError('待恢复的背景供应商记录缺失，不能安全重新提交',409)
                with self.engine.lock:
                    output.update(background_native_path=operation['job']['output'],raw_path=operation['job']['output'],
                                  prompt=operation['job']['prompt'],reference_bindings=copy.deepcopy(operation['job']['reference_bindings']))
                    self._save(run)
                if operation.get('status')=='done':
                    self._finish_background(run,output,request);continue
                if key in targets:
                    if operation.get('status')=='failed':
                        fields={k:operation.get(k) for k in ('error','query_required','reason_code')}
                        with self.engine.lock:output.update(status='failed',**fields);self._save(run)
                        failures.append(output['id'])
                    else:targets[key].append((output,request))
                    continue
                frozen=copy.deepcopy(operation['job'])
                expected=Path(run['directory'])/'backgrounds'/key/'native.png'
                native=self._execution_path(run,{'raw_path':frozen['output'],'query_required':operation.get('query_required',False)},expected)
                frozen['output']=str(native)
                with self.engine.lock:
                    operation['job']['output']=str(native)
                    operation['status']='queued'
                    output.update(background_native_path=frozen['output'],raw_path=frozen['output']);self._save(run)
                targets[key]=[(output,request)]
                futures[self._submit_image(run,frozen,operation,start=True)]=key
            except Exception as exc:
                failures.append(output['id'])
                with self.engine.lock:self._failure(output,exc);self._save(run)

    def _finish_background_operation(self,run,future,key,rows,failures):
        operation=run['background_operations'][key]
        try:
            result=future.result();changes=self._image_result(run,result,operation['job']['output'],operation['job']['aspect_ratio'])
            changes.setdefault('prompt',operation['job']['prompt']);changes.setdefault('reference_bindings',operation['job']['reference_bindings'])
            with self.engine.lock:operation.update(status='done',result=changes,error='',query_required=False);self._save(run)
        except Exception as exc:
            with self.engine.lock:
                self._failure(operation,exc)
                for output,_ in rows:self._failure(output,exc);failures.append(output['id'])
                self._save(run)
            return
        for output,request in rows:
            try:self._finish_background(run,output,request)
            except Exception as exc:
                failures.append(output['id'])
                with self.engine.lock:self._failure(output,exc);self._save(run)

    def _background_batch(self,run,items):
        failures=[];futures={};targets={}
        self._enqueue_background(run,items,failures,futures,targets)
        for future in as_completed(futures):
            key=futures[future]
            self._finish_background_operation(run,future,key,targets[key],failures)
        return failures

    def _prepare_exports(self,run,items,key=None):
        """Export ordinary output locally; persist recoverable extension requests."""
        failures=[];requests=[];key=key or 'automatic-background-'+uuid.uuid4().hex
        for output,master,source,baseline_version in items:
            if output['status']=='done':continue
            mapping=next(o for o in run['compiled']['outputs'] if o['output_id']==output['id'])
            policy=output.get('sizing_policy',mapping.get('sizing_policy'))
            try:
                if policy!='natural_if_needed':
                    self._export(run,output,master,source,baseline_version);continue
                digest=_digest(source)
                if master.get('sha256') and master['sha256']!=digest:raise UserError('来源母版校验失败')
                original=dict(raw_path=str(source),raw_sha256=digest,source_master_id=master['id'],
                              source_master_version=master['version'],baseline_version=baseline_version,
                              prompt=master.get('prompt',''),reference_bindings=copy.deepcopy(master.get('reference_bindings',[])))
                if master.get('final_review'):original['final_review']=copy.deepcopy(master['final_review'])
                with self.engine.lock:
                    output.update(background_repair_pending=True,background_repair_key=key,background_original=original)
                    record=run['operation_keys'].setdefault('background:'+key,{'at':time.time(),'output_ids':[]})
                    if output['id'] not in record['output_ids']:record['output_ids'].append(output['id'])
                    self._save(run)
                request=self._background_request(run,output,source,digest,master,baseline_version)
                with self.engine.lock:output['background_request']=copy.deepcopy(request);self._save(run)
                requests.append((output,request))
            except Exception as exc:
                failures.append(output['id'])
                with self.engine.lock:self._failure(output,exc);self._save(run)
        return failures,requests

    def _process_exports(self,run,items):
        failures,requests=self._prepare_exports(run,items)
        return failures+self._background_batch(run,requests)

    def repair_backgrounds(self,rid,idempotency_key,output_ids=None,*,force_ai=False):
        key=_key(idempotency_key)
        if type(force_ai) is not bool:raise UserError('背景重新生成选项不正确')
        if force_ai and output_ids is None:raise UserError('请明确选择要重新生成背景的图片')
        with self.engine.lock:
            run=self._run(rid);record=run['operation_keys'].get('background:'+key)
            available={row['id']:row for row in run['outputs']}
            if record:
                ids=record['output_ids']
                if output_ids is not None and (not isinstance(output_ids,list) or not output_ids or any(not isinstance(oid,str) for oid in output_ids) or not set(output_ids)<=set(ids)):
                    raise UserError('重复背景操作的图片范围已改变',409)
            else:
                ids=[row['id'] for row in run['outputs'] if row.get('background_repair_pending') or row['status']=='done' and row.get('processing',{}).get('padding_percent',0)>0] if output_ids is None else output_ids
            if (not isinstance(ids,list) or not ids or any(not isinstance(oid,str) or oid not in available for oid in ids)
                    or len(ids)!=len(set(ids))):raise UserError('请选择本批次需要背景处理的图片')
            targets=[available[oid] for oid in ids]
            for row in targets:
                if run['placement_snapshots'][row['placement_id']].get('artwork_width'):
                    raise UserError('该版位右侧为固定纯色区域，请使用重出本图调整主画面',409)
                request=row.get('background_request') or {}
                if request.get('kind')=='ai':
                    operation=run.get('background_operations',{}).get(request.get('operation_id'),{})
                    if operation.get('job',{}).get('background_plan',{}).get('version')!=3:
                        raise UserError('此画幅制作流程已停用，请按新规则重新配置制作',409)
            if force_ai and not record and any(row.get('background_repair_pending') for row in targets):
                raise UserError('请先恢复尚未完成的背景任务，再重新生成背景',409)
            if any(row.get('query_required') and not row.get('background_repair_pending') for row in targets):
                raise UserError('请先恢复原图片的供应商查询',409)
            if any(row['status']!='done' and not row.get('background_repair_pending') for row in targets):
                raise UserError('请先完成所选图片，再处理背景',409)
            resume=bool(record and any(row.get('background_repair_pending') for row in targets))
            if not self._claim(run,'background',key,resume_existing=resume):return self._public(run)
            if record:targets=[row for row in targets if row.get('background_repair_pending')]
            run['operation_keys']['background:'+key]['output_ids']=list(ids)
            originals={}
            for output in targets:
                if output.get('background_repair_pending'):continue
                originals[output['id']]=copy.deepcopy(output)
                self._new_version(output)
                output.update(status='processing',background_repair_pending=True,background_repair_key=key,background_force_ai=force_ai)
            run['status']='generating_suite';self._save(run)
            def work():
                requests=[]
                for output in targets:
                    if output['status']=='done' and not output.get('background_repair_pending'):continue
                    try:
                        request=output.get('background_request')
                        if request is None:
                            old=originals.get(output['id']) or output.get('background_original') or output['versions'][-1]
                            original=None
                            if output.get('background_force_ai'):
                                original=old.get('background_source') or next((v['background_source'] for v in reversed(old.get('versions',[])) if v.get('background_source')),None)
                            source=self._checked_file(run,{'raw_path':original['path'] if original else old['raw_path'],
                                                          'sha256':original['sha256'] if original else old['raw_sha256']})
                            source_sha=original['sha256'] if original else old['raw_sha256']
                            master={**old,'id':old['source_master_id'],'version':old['source_master_version']}
                            request=self._background_request(run,output,source,source_sha,master,old['baseline_version'],
                                                             force_ai=output.get('background_force_ai',False),force_nonce=key)
                            with self.engine.lock:output['background_request']=copy.deepcopy(request);self._save(run)
                        requests.append((output,request))
                    except Exception as exc:
                        with self.engine.lock:self._failure(output,exc);self._save(run)
                self._background_batch(run,requests)
                with self.engine.lock:
                    run['status']='completed' if all(row['status']=='done' for row in run['outputs']) else 'failed'
                    if run['status']=='completed':run['suite']['status']='completed'
                    self._save(run)
            self._launch(run,work)
            return self._public(run)

    def expand_suite(self,rid,idempotency_key,*,expected_baseline_version=None):
        with self.engine.lock:
            run=self._run(rid);baseline=self._approved(run)
            if expected_baseline_version is not None and (type(expected_baseline_version) is not int
                    or expected_baseline_version!=baseline['version']):
                raise UserError('当前基准图已变化，请刷新后核对再扩套',409)
            if any(o.get('background_repair_pending') for o in run['outputs']):raise UserError('请先恢复未完成的背景处理',409)
            if any(o.get('query_required') for o in run['outputs']):raise UserError('请先恢复状态不明的单张图片查询',409)
            if any(o.get('visual_review') and o['status']!='done' for o in run['outputs']):
                raise UserError('请先在相应图片卡片处理单张重出的文字审核',409)
            if self._suite_ready(run,baseline):
                return self._public(run)
            if not self._claim(run,'expand',idempotency_key):return self._public(run)
            # A new request after an uncertain interrupted suite uses the same
            # immutable master filenames and receipts, rather than resubmitting.
            recovering=run['suite'].get('baseline_version')==baseline['version'] and run['suite'].get('status') in ('failed','interrupted','completed','generating')
            run['suite']={'status':'generating','baseline_version':baseline['version']};run['status']='generating_suite'
            for master in run['masters']:
                if not recovering or master['status']=='failed' and not master.get('query_required') and not master.get('visual_review'):
                    self._new_version(master)
            for output in run['outputs']:
                if not recovering:self._new_version(output)
            self._save(run)
            def work():
                failures=[]
                pending={}
                reviews={}
                background={}
                background_targets={}
                background_key='automatic-background-'+uuid.uuid4().hex
                immediate=[]
                def block(master,targets):
                    failures.append(master['id'])
                    with self.engine.lock:
                        for output in targets:
                            if output['status']!='done':
                                output.update(status='blocked',error=master['error'] if master.get('visual_review') else '来源母版尚未完成')
                        self._save(run)
                def queue_review(master,entry,targets):
                    reviews[self.visual_pool.submit(self._visual_gate,run,master,entry,automatic=True)]=(master,targets)
                for master in run['masters']:
                    if self.stop_event.is_set():return
                    entry=next(m for m in run['compiled']['masters'] if m['id']==master['id'])
                    targets=[o for o in run['outputs'] if o['master_id']==master['id']]
                    try:
                        if master.get('status')=='done':
                            source=self._checked_file(run,master)
                        elif master.get('visual_review'):
                            queue_review(master,entry,targets)
                            continue
                        elif entry.get('reuse_baseline'):
                            source=self._checked_file(run,baseline)
                            changes=dict(status='done',raw_path=str(source),sha256=baseline['sha256'],
                                         baseline_version=baseline['version'],prompt=entry['prompt'],reuse_baseline=True)
                            if entry.get('concept_route')=='direct':
                                self._record_generated(run,master,entry,changes)
                                if master.get('visual_review'):
                                    queue_review(master,entry,targets)
                                    continue
                            else:
                                with self.engine.lock:master.update(changes);self._save(run)
                        else:
                            raw=self._execution_path(run,master,Path(run['directory'])/'masters'/master['id']/f"v{master['version']}.png")
                            with self.engine.lock:master.update(status='queued',raw_path=str(raw),baseline_version=baseline['version'],
                                                               prompt=entry['prompt'],reuse_baseline=False);self._save(run)
                            job=self._job(run,entry,raw,'master',baseline)
                            pending[self._submit_image(run,job,master,start=True)]=(master,entry,targets,raw)
                            continue
                        for output in targets:
                            if output['status']=='done':continue
                            immediate.append((output,master,source,baseline['version']))
                    except Exception as exc:
                        with self.engine.lock:self._failure(master,exc)
                        block(master,targets)
                def deliver(items):
                    errors,requests=self._prepare_exports(run,items,background_key)
                    failures.extend(errors)
                    self._enqueue_background(run,requests,failures,background,background_targets)

                def deliver_master(master,targets,source):
                    deliver([(output,master,source,baseline['version']) for output in targets if output['status']!='done'])

                # Admit independent masters first. Then react to each artwork,
                # approval, or background result without a whole-batch barrier.
                deliver(immediate)
                while pending or reviews or background:
                    if self.stop_event.is_set():return
                    done,_=wait(pending.keys()|reviews.keys()|background.keys(),timeout=.25,return_when=FIRST_COMPLETED)
                    for future in done:
                        if self.stop_event.is_set():return
                        if future in pending:
                            master,entry,targets,raw=pending.pop(future)
                            try:
                                changes=self._image_result(run,future.result(),raw,entry['aspect_ratio'])
                                self._record_generated(run,master,entry,changes)
                                if master.get('visual_review'):queue_review(master,entry,targets)
                                else:deliver_master(master,targets,Path(master['raw_path']))
                            except Exception as exc:
                                with self.engine.lock:self._failure(master,exc)
                                block(master,targets)
                        elif future in reviews:
                            master,targets=reviews.pop(future)
                            try:
                                if future.result():
                                    deliver_master(master,targets,self._checked_file(run,master))
                                    continue
                            except Exception as exc:
                                with self.engine.lock:self._failure(master,exc)
                            block(master,targets)
                        else:
                            key=background.pop(future)
                            self._finish_background_operation(run,future,key,background_targets[key],failures)
                with self.engine.lock:
                    if not self._closed:
                        run['suite']['status']='failed' if failures else 'completed'
                        run['status']='failed' if failures else 'completed'
                        if failures:
                            if any(m['status']=='visual_hold' for m in run['masters']):
                                run['error']=('AI 复核后仍有疑点，受影响版位未交付；其他已完成版位保留。'
                                              if self.auto_suite_review else '部分母版需要复核。可在制作进度查看原图和审核结果。')
                            else:
                                run['error']='部分背景处理尚未完成，请恢复背景任务' if any(o.get('background_repair_pending') for o in run['outputs']) else '部分图片尚未完成，可恢复整套或单张重出'
                        self._save(run)
            self._launch(run,work)
            return self._public(run)

    def original_continuation(self,run,master,targets):
        """Expose only the frozen readable original for an intentional review decision."""
        from .learning_visual import exact_readable_copy
        review=master.get('visual_review') or {}
        original=review.get('original') or {}
        if (not getattr(self.executor,'delivery_standard',False) or not run.get('approval')
                or run.get('kind')=='shared_canvas_adaptation' or run.get('target_kind')=='ordinary'
                or master.get('status')!='visual_hold' or master.get('query_required')
                or review.get('status') not in {'needs_review','unavailable'}
                or not original.get('raw_path') or not original.get('sha256') or original.get('simulated') is not False
                or not targets or any(o.get('query_required') or o.get('background_repair_pending')
                                     or o.get('status')!='blocked' for o in targets)):
            return None
        entry=next((m for m in run['compiled']['masters'] if m['id']==master['id']),None)
        before=[review.get(key) for key in ('before','before_verify','before_suite_recheck')]
        evidence=[r for r in before if r and r.get('verdict')!='unavailable']
        # A clear typo, missing content, blur or structural finding on the
        # ORIGINAL cannot be overridden here. A worse repair is not evidence
        # against the original. An indeterminate read with no proof is retried.
        if (not entry or not evidence or not all(exact_readable_copy(r,entry['allowed_text']) for r in evidence)
                or (review.get('before_focus') or {}).get('verdict')=='repair'):
            return None
        return original

    def continue_reviewed_original(self,rid,master_id,version,sha256,idempotency_key):
        key=_key(idempotency_key);scope='accept-reviewed-original'
        with self.engine.lock:
            run=self._run(rid);baseline=self._approved(run)
            master=next((r for r in run['masters'] if r['id']==master_id),None)
            if not master or type(version) is not int or master['version']!=version:
                raise UserError('母版版本已更新，请重新查看原图',409)
            existing=run['operation_keys'].get(scope+':'+key)
            if existing:
                if (existing.get('master'),existing.get('sha256'))!=(master_id,sha256):
                    raise UserError('确认的原图已改变，请重新查看',409)
                return self._public(run)
            targets=[o for o in run['outputs'] if o['master_id']==master_id and o['status']!='done']
            original=self.original_continuation(run,master,targets)
            if not original or original['sha256']!=sha256:
                raise UserError('这张原图已有明确问题或状态已变化，请刷新',409)
            source=self._checked_file(run,original)
            if not self._claim(run,scope,key):return self._public(run)
            run['operation_keys'][scope+':'+key].update(master=master_id,sha256=sha256)
            review=master['visual_review']
            review.update(status='approved',approved_by='human',approved_with='reviewed_original',
                          original_confirmation={'sha256':sha256,'version':version,'at':time.time()})
            master.update(original,status='done',error='',query_required=False)
            master.pop('regeneration_key',None)
            for output in targets:output.update(status='queued',error='')
            run.update(status='generating_suite');run['suite']['status']='generating';self._save(run)
            def work():
                errors=self._process_exports(run,[(o,master,source,baseline['version']) for o in targets])
                with self.engine.lock:
                    ok=not errors and all(o['status']=='done' for o in run['outputs'])
                    run['status']=run['suite']['status']='completed' if ok else 'failed'
                    run['error']='' if ok else '部分版位仍待处理；已经完成的图片不受影响。'
                    self._save(run)
            self._launch(run,work);return self._public(run)

    @staticmethod
    def can_redraw_failed_master(run,master,targets):
        review=master.get('visual_review') or {}
        return bool(run.get('kind')!='shared_canvas_adaptation' and run.get('target_kind')!='ordinary'
                    and master.get('status')=='visual_hold' and review.get('status')=='needs_review'
                    and (review.get('repair') or {}).get('result') and not master.get('query_required')
                    and targets and all(not o.get('query_required') and not o.get('background_repair_pending')
                                        and o.get('status')!='done' for o in targets))

    def redraw_failed_master(self,rid,master_id,idempotency_key,expected_version,instruction='',*,creative_prompt=None):
        if not isinstance(instruction,str) or len(instruction)>500 or any(
                ord(ch)<32 and ch not in '\n\r\t' for ch in instruction):
            raise UserError('修改说明请控制在 500 字以内')
        if creative_prompt is not None and (not isinstance(creative_prompt,str) or not creative_prompt.strip()
                or len(creative_prompt)>6000 or any(ord(ch)<32 and ch not in '\n\r\t' for ch in creative_prompt)):
            raise UserError('请输入有效的生图提示词（1–6000 字）')
        return self.regenerate_canvas_master(rid,master_id,idempotency_key,expected_version,
                    _redraw_review=True,_workbench_redraw=True,_redraw_instruction=instruction.strip(),
                    _creative_prompt=creative_prompt.strip() if isinstance(creative_prompt,str) else None)

    def regenerate_canvas_master(self,rid,master_id,idempotency_key,expected_version=None,*,_review_resume=False,_redraw_review=False,_provider_resume=False,_workbench_redraw=False,_redraw_instruction='',_creative_prompt=None):
        key=_key(idempotency_key);scope='canvas-master-'+master_id
        with self.engine.lock:
            run=self._run(rid)
            if not (_review_resume or _provider_resume or _workbench_redraw) and run.get('kind')!='shared_canvas_adaptation':
                raise UserError('该操作仅用于共用母版批次')
            baseline=self._approved(run)
            master=next((m for m in run['masters'] if m['id']==master_id),None)
            if not master:raise UserError('共用母版不存在',404)
            if _provider_resume and not master.get('query_required'):
                raise UserError('母版没有可恢复的 KIE 回执',409)
            if _review_resume and not master.get('visual_review'):
                raise UserError('该母版没有可恢复的审核',409)
            if _redraw_review and master.get('query_required'):
                raise UserError('请先恢复已有图片查询',409)
            recovering=bool(master.get('query_required') or master.get('status')=='interrupted' and self._has_receipt(master)
                            or master.get('visual_review') and master['visual_review']['status']!='approved') and not _redraw_review
            if scope+':'+key in run['operation_keys'] and (run['busy'] or not recovering):return self._public(run)
            if expected_version is not None and (type(expected_version) is not int or expected_version!=master['version']):
                raise UserError('母版版本已更新，请刷新后重试',409)
            targets=[o for o in run['outputs'] if o['master_id']==master_id]
            if _workbench_redraw and (type(expected_version) is not int or not self.can_redraw_failed_master(run,master,targets)):
                raise UserError('这组当前不可重做。若提交结果不明，请先核对 KIE 回执。',409)
            if any(o.get('background_repair_pending') or o.get('query_required') for o in targets):
                raise UserError('请先恢复该组尚未完成的图片处理',409)
            if not self._claim(run,scope,key,resume_existing=recovering):return self._public(run)
            if not recovering:
                self._new_version(master)
                for output in targets:
                    self._new_version(output)
                    if run.get('kind')=='shared_canvas_adaptation':output['sizing_policy']='shared_canvas_crop'
            review_pending=recovering and bool(master.get('visual_review'))
            raw=Path(master['raw_path']) if review_pending else self._execution_path(run,master,Path(run['directory'])/'masters'/master_id/f"v{master['version']}.png")
            entry=next(m for m in run['compiled']['masters'] if m['id']==master_id)
            if _workbench_redraw:
                from .learning_prompts import workbench_creative_prompt, workbench_redraw_prompt
                # Persist the exact new request alongside its node/version so
                # later receipt recovery never changes provider inputs.
                entry['workbench_base_prompt']=workbench_creative_prompt(entry) if _creative_prompt is None else _creative_prompt
                entry['prompt']=workbench_redraw_prompt(entry,_redraw_instruction,creative_prompt=entry['workbench_base_prompt'])
            master.update(raw_path=str(raw),status='queued',prompt=entry['prompt'],regeneration_key=key)
            run.update(status='generating_suite');self._save(run)
            def work():
                try:
                    if not review_pending:
                        job=self._job(run,entry,raw,'master',baseline)
                        with self.engine.lock:master['status']='generating';self._save(run)
                        result=self._submit_image(run,job,master).result()
                        self._record_generated(run,master,entry,self._image_result(run,result,raw,entry['aspect_ratio']))
                    if not self.visual_pool.submit(self._visual_gate,run,master,entry,automatic=_workbench_redraw).result():
                        with self.engine.lock:
                            for output in targets:output.update(status='blocked',error=master['error'])
                            run.update(status='failed',error=master['error']);run['suite']['status']='failed';self._save(run)
                        return
                    with self.engine.lock:master.pop('regeneration_key',None);self._save(run)
                    errors=self._process_exports(run,[(o,master,Path(master['raw_path']),baseline['version']) for o in targets])
                    with self.engine.lock:
                        done=not errors and all(o['status']=='done' for o in run['outputs'])
                        run['status']='completed' if done else 'failed';run['suite']['status']=run['status'];self._save(run)
                except Exception as exc:
                    with self.engine.lock:
                        self._failure(master,exc)
                        for output in targets:output.update(status='blocked',error='来源母版未完成，请恢复本组母版')
                        run.update(status='failed',error=master['error']);self._save(run)
            self._launch(run,work);return self._public(run)

    def refresh_logos(self,rid,idempotency_key,placement_ids=None):
        """Re-export existing raw pixels with current logo templates; no models."""
        with self.engine.lock:
            run=self._run(rid)
            available={pid for pid,spec in run['placement_snapshots'].items() if spec['modules']['logo'] and pid not in RETIRED_LOGO_PLACEMENTS}
            ids=sorted(available) if placement_ids is None else placement_ids
            if (not isinstance(ids,list) or not ids or any(not isinstance(pid,str) or pid not in available for pid in ids)
                    or len(ids)!=len(set(ids))):raise UserError('请选择本批次已有Logo的版位')
            targets=[o for o in run['outputs'] if o['placement_id'] in ids]
            if any(o['status']!='done' and not (o['status'] in ('failed','interrupted') and o.get('logo_refresh_source')) for o in targets):
                raise UserError('请先完成这些图片再更新Logo',409)
            if not self._claim(run,'refresh-logos',idempotency_key):return self._public(run)
            old_rows={o['id']:copy.deepcopy(o.get('logo_refresh_source') or o) for o in targets}
            for old in old_rows.values():old.pop('versions',None);old.pop('logo_refresh_source',None)
            previous_status=run['status'];self._save(run)
            def work():
                from .learning_logo import freeze_templates
                try:
                    snapshot=freeze_templates(self.engine.settings,ids,cache=Path(run['directory'])/'logo-layers'/uuid.uuid4().hex)
                    sources={oid:self._checked_file(run,{'raw_path':old['raw_path'],'sha256':old['raw_sha256']}) for oid,old in old_rows.items()}
                    for output in targets:
                        old=old_rows[output['id']];pid=output['placement_id']
                        old_snapshot=old.get('logo_snapshot') or run['logo_snapshot']
                        same_template=old_snapshot['placements'][pid]['logo_template']==snapshot['placements'][pid]['logo_template']
                        same_assets=all((old_snapshot['assets'].get(aid) or {}).get('sha256')==asset['sha256']
                                        for aid,asset in snapshot['assets'].items())
                        if output['status']=='done' and same_template and same_assets and old_snapshot.get('auto_variant'):continue
                        with self.engine.lock:
                            self._new_version(output);output.update(status='processing',logo_snapshot=copy.deepcopy(snapshot),logo_refresh_source=copy.deepcopy(old))
                            for field in ('export_crop_box','sizing_policy','background_processing','background_operation_id','background_native_path','background_source'):
                                if field in old:output[field]=copy.deepcopy(old[field])
                            self._save(run)
                        master={**old,'id':old['source_master_id'],'version':old['source_master_version']}
                        self._export(run,output,master,sources[output['id']],old['baseline_version'])
                        with self.engine.lock:output.pop('logo_refresh_source',None);self._save(run)
                    with self.engine.lock:
                        run['status']='completed' if all(o['status']=='done' for o in run['outputs']) else previous_status
                        self._save(run)
                except Exception as exc:
                    with self.engine.lock:
                        for output in targets:
                            if output['status']=='processing':self._failure(output,exc)
                        run.update(status='failed',error=exc.message if isinstance(exc,UserError) else 'Logo更新未完成，原图片版本已保留')
                        self._save(run)
            self._launch(run,work)
            return self._public(run)

    def regenerate_output(self,rid,output_id,idempotency_key,resume=False,expected_version=None):
        with self.engine.lock:
            run=self._run(rid);baseline=self._approved(run)
            output=next((o for o in run['outputs'] if o['id']==output_id),None)
            if output is None:raise UserError('图片不存在',404)
            if output.get('background_repair_pending'):raise UserError('该图片仍需恢复背景处理，请使用背景修复操作',409)
            if not output.get('query_required') and any(m['id']==output['master_id'] and m.get('query_required') for m in run['masters']):
                raise UserError('来源母版状态不明，请先恢复整套查询',409)
            if expected_version is not None and (type(expected_version) is not int or output['version']!=expected_version):
                raise UserError('图片版本已更新，请刷新后重试',409)
            if not self._claim(run,'output-'+output_id,idempotency_key):return self._public(run)
            review_pending=bool(output.get('visual_review') and output['status']!='done')
            recovering=bool(output.get('query_required') or review_pending)
            if resume and not recovering:
                run['busy']=False;raise UserError('该图片没有待恢复的供应商任务',409)
            if not recovering:self._new_version(output)
            run['status']='generating_suite'
            raw=Path(output['raw_path']) if review_pending else self._execution_path(run,output,Path(run['directory'])/'singles'/output['placement_id']/str(output['image_index'])/f"v{output['version']}.png")
            output.update(raw_path=str(raw),status='generating');self._save(run)
            def work():
                try:
                    from .learning_runtime_support import compile_single
                    entry=compile_single(run,output_id)
                    with self.engine.lock:
                        if not self._closed:
                            output.update(prompt=entry['prompt'],baseline_version=baseline['version'],
                                          source_master_id='single-'+output_id,source_master_version=output['version'],reuse_baseline=False)
                            self._save(run)
                    if not review_pending:
                        job=self._job(run,entry,raw,'single',baseline)
                        result=self._submit_image(run,job,output).result()
                        self._record_generated(run,output,entry,self._image_result(run,result,raw,entry['aspect_ratio']),single=True)
                    if not self.visual_pool.submit(self._visual_gate,run,output,entry,single=True).result():
                        with self.engine.lock:run.update(status='failed',error=output['error']);self._save(run)
                        return
                    self._process_exports(run,[(output,{**output,'id':'single-'+output_id},Path(output['raw_path']),baseline['version'])])
                    with self.engine.lock:
                        if not self._closed:run['status']='completed' if all(o['status']=='done' for o in run['outputs']) else 'failed';self._save(run)
                except Exception as exc:
                    with self.engine.lock:
                        if not self._closed:self._failure(output,exc);run.update(status='failed',error=output['error']);self._save(run)
            self._launch(run,work)
            return self._public(run)

    def visual_image(self,rid,kind,image_id,version,variant):
        with self.engine.lock:
            run=self._run(rid)
            rows=run['masters'] if kind=='master' else run['outputs']
            current=next((r for r in rows if r['id']==image_id),None)
            if current is None:raise UserError('审核图片不存在',404)
            row=next((r for r in [current,*current.get('versions',[])] if r['version']==version),{})
            review=row.get('visual_review',{})
            proof=review.get('original') if variant=='original' else review.get('repair',{}).get('result')
            if not proof:raise UserError('审核图片尚不可查看',404)
        return self._checked_file(run,proof)

    def visual_reference(self,rid,image_id,version,slot):
        with self.engine.lock:
            run=self._run(rid)
            current=next((r for r in run['masters'] if r['id']==image_id),None)
            if current is None:raise UserError('参考图不存在',404)
            row=next((r for r in [current,*current.get('versions',[])] if r['version']==version),{})
            original=(row.get('visual_review') or {}).get('original') or {}
            references=original.get('reference_bindings') or row.get('reference_bindings') or []
            binding=next((b for b in references if b.get('slot')==slot),None)
            if not binding or not binding.get('path') or not binding.get('sha256'):
                raise UserError('参考图不存在',404)
        return self._checked_file(run,binding,path_key='path')

    def image(self,rid,kind,image_id,version=None,logo_review=None):
        if kind=='source':
            with self.engine.lock:
                run=self._run(rid)
                row=next((s for s in run.get('sources',[]) if str(s['image_index'])==image_id),None)
                if not row:raise UserError('来源图片不存在',404)
                identity={'directory':run['directory']};chosen={'raw_path':row['path'],'sha256':row['sha256']}
            return self._checked_file(identity,chosen)
        with self.engine.lock:
            run=self._run(rid)
            if kind=='package':row=next((p for p in run['packages'] if p['id']==image_id),None);path_key='path'
            else:
                candidates=([run['baseline'],*run.get('baseline_versions',[])] if kind=='baseline' else run['masters'] if kind=='master' else run['outputs'] if kind=='output' else [])
                row=next((r for r in candidates if r['id']==image_id and (version is None or r['version']==version)),None)
                if row is None:
                    row=next((v for r in candidates for v in r.get('versions',[]) if v['id']==image_id and v['version']==version),None)
                path_key='path' if kind=='output' else 'raw_path'
            if row is None or kind!='package' and row.get('status')!='done':raise UserError('该图片版本尚不可查看',404)
            identity={'directory':run['directory']}
            selected={key:row[key] for key in (path_key,'sha256') if key in row}
            if kind=='output' and logo_review is not None:
                from .brand_logo import review_file
                selected={'path':review_file(row,logo_review,'path'),'sha256':logo_review}
        return self._checked_file(identity,selected,path_key)

    def _logo_review_switchable(self,run,row):
        from .learning_logo import ASSET_IDS
        spec=run['placement_snapshots'].get(row['placement_id']) or {}
        return bool(row.get('status')=='done' and spec.get('modules',{}).get('logo') and row.get('raw_sha256')
                    and row.get('raw_path') and Path(row['raw_path']).is_file()
                    and (row.get('logo_template') or {}).get('asset_id') in ASSET_IDS)

    def review_output_logo(self,rid,image_id,data):
        from .brand_logo import reviewed_image, store_review_logo
        from .learning_logo import ASSET_IDS
        asset=data.get('asset_id')
        if not isinstance(asset,str) or asset not in ASSET_IDS:raise UserError('请选择验收使用的 Logo')
        with self.engine.lock:
            run=self._run(rid);self._maintenance()
            if run['busy']:raise UserError('正在处理图片或图包，请稍后再切换 Logo',409)
            row=next((entry for entry in run['outputs'] if entry['id']==image_id),None)
            if (row is None or type(data.get('expected_version')) is not int or row['version']!=data['expected_version']
                    or reviewed_image(row,'path').get('sha256')!=data.get('expected_sha256')):
                raise UserError('图片或 Logo 款式已更新，请刷新后再切换',409)
            if not self._logo_review_switchable(run,row):raise UserError('此图片没有可切换的独立 Logo 图层',409)
            prior=row.get('logo_review')
            run['busy']=True
        processing=True
        try:
            choice=None
            if asset!=row['logo_template']['asset_id']:
                rendered=self._logo_export_rows(run,[row],asset,frozen=True)[0]
                choice=store_review_logo(rendered['path'],rendered['sha256'],asset,rendered['logo_asset_sha256'])
            else:
                self._checked_file(run,row,'path')
            with self.engine.lock:
                if self._closed:raise UserError('本机服务已停止，请重新打开工作台',409)
                if choice:row['logo_review']=choice
                else:row.pop('logo_review',None)
                run['busy']=False;processing=False
                try:self._save(run)
                except Exception:
                    if prior:row['logo_review']=prior
                    else:row.pop('logo_review',None)
                    raise
                return self._public(run)
        finally:
            if processing:
                with self.engine.lock:run['busy']=False

    def _logo_export_rows(self,run,rows,asset_id,*,frozen=False):
        from .learning_logo import variant_snapshot
        from .learning_output import export_output
        result=[]
        for row in rows:
            pid=row['placement_id'];spec=run['placement_snapshots'][pid]
            if not spec['modules']['logo']:
                result.append(row);continue
            original=row.get('logo_snapshot') or run['logo_snapshot']
            snapshot=variant_snapshot(original,asset_id,None if frozen else Path(run['directory'])/'export-logos'/asset_id)
            source=self._checked_file(run,{'raw_path':row['raw_path'],'sha256':row['raw_sha256']})
            mapping=next(o for o in run['compiled']['outputs'] if o['output_id']==row['id'])
            sizing_policy=row.get('sizing_policy',mapping.get('sizing_policy'))
            crop_box,sizing_policy=self._export_geometry(run,row,mapping,source)
            identity=[row['raw_sha256'],snapshot['placements'][pid],snapshot['assets'][asset_id]['sha256'],
                      spec,run['mask_snapshot'][pid],crop_box,sizing_policy]
            stamp=hashlib.sha256(json.dumps(identity,sort_keys=True).encode()).hexdigest()
            ext='.jpg' if spec.get('output_format')=='JPEG' else '.png'
            target=Path(run['directory'])/'logo-exports'/(stamp+ext);receipt=target.with_suffix('.json')
            cached=None
            if target.is_file() and receipt.is_file():
                try:
                    saved=json.loads(receipt.read_text())
                    if saved.get('sha256')==_digest(target):cached=saved
                except (OSError,ValueError):pass
            if cached is None:
                with getattr(self.engine,'processing_slots',nullcontext()):
                    cached=export_output(source,target,pid,snapshot,mask_snapshot=run['mask_snapshot'],placement_snapshot=spec,
                                         crop_box=crop_box,sizing_policy=sizing_policy)
                receipt.write_text(json.dumps({'sha256':cached['sha256']}))
            result.append({**row,'path':str(target),'sha256':cached['sha256'],
                           'logo_template':copy.deepcopy(snapshot['placements'][pid]['logo_template']),
                           'logo_asset_sha256':snapshot['assets'][asset_id]['sha256']})
        return result

    def package(self,rid,logo_asset_id=None,reviewed_versions=None,*,partial=False,confirmed_candidates=None):
        from .brand_logo import reviewed_image
        from .delivery import require_reviewed_versions
        from .learning_logo import ASSET_IDS
        if logo_asset_id not in (None,*ASSET_IDS):raise UserError('请选择黑字标准版或白字反白版 Logo')
        with self.engine.lock:
            run=self._run(rid);self._maintenance()
            if rid in self._packaging:
                raise UserError('这批图片正在打包，请稍后重试',409)
            total=len(run['outputs'])
            if partial:
                if reviewed_versions is None or logo_asset_id is not None or not run.get('approval'):
                    raise UserError('部分导出只支持已确认批次的当前成品',409)
                selected=[o for o in run['outputs'] if o['status']=='done']
                if not selected:
                    raise UserError('还没有通过规格检查的成品',409)
                if len(selected)==total:
                    raise UserError('整套已完成，请刷新后下载整套',409)
                missing=[dict(placement_id=o['placement_id'],platform=o['platform'],placement_name=o['name'],
                              image_index=o['image_index'],width=o['width'],height=o['height'],status=o['status'])
                         for o in run['outputs'] if o['status']!='done']
            else:
                if run['busy'] or any(o['status']!='done' for o in run['outputs']):
                    raise UserError('请等待全部图片完成并通过规格检查后保存',409)
                selected=run['outputs'];missing=[]
            if reviewed_versions is not None:
                expected={row['id']:row['version'] for row in selected}
                if partial and (not isinstance(reviewed_versions,dict) or reviewed_versions.keys()!=expected.keys()):
                    raise UserError('已完成版位有变化，请刷新后重试',409)
                require_reviewed_versions(reviewed_versions,expected)
            rows=copy.deepcopy([reviewed_image(row,'path') for row in selected])
            flagged={row['id']:row['sha256'] for row in rows if row.get('final_review')}
            if flagged and (reviewed_versions is None or confirmed_candidates!=flagged or logo_asset_id is not None):
                raise UserError('请在成品页逐张核对标记图片，勾选当前版本后再导出',409)
            if not partial:
                run['busy']=True;self._save(run)
            self._packaging.add(rid)
        try:
            if logo_asset_id is not None:rows=self._logo_export_rows(run,rows,logo_asset_id)
            paths=_package_paths(run,rows)
            layout=CHANNEL_PACKAGE_LAYOUT if run.get('target_kind')!='ordinary' else None
            values=[(o['id'],o['sha256']) for o in rows]
            identity=values if logo_asset_id is None else {'images':values,'logo_asset_id':logo_asset_id}
            if layout:identity={'images':values,'logo_asset_id':logo_asset_id,'archive_layout':layout,'paths':paths}
            if flagged:identity={'snapshot':identity,'confirmed_candidates':flagged}
            if partial:identity={'partial':True,'snapshot':identity,'expected_count':total,'missing':missing}
            fingerprint=hashlib.sha256(json.dumps(identity,sort_keys=True).encode()).hexdigest()
            for existing in run['packages']:
                if existing['fingerprint']==fingerprint:
                    try:self._checked_file(run,existing,'path');return {k:v for k,v in existing.items() if k!='path'}
                    except UserError:pass
            manifest=[]
            for row,archive_path in zip(rows,paths):
                path=self._checked_file(run,row,'path');spec=run['placement_snapshots'][row['placement_id']]
                with Image.open(path) as image:
                    if image.format!=spec.get('output_format','PNG') or image.size!=(spec['target_width'],spec['target_height']):raise UserError('交付图片规格不符',409)
                    image.verify()
                limit=spec.get('max_file_size_kb')
                if limit is not None and (path.stat().st_size>limit*1024 or path.stat().st_size==limit*1024 and spec.get('file_size_operator')=='lt'):
                    raise UserError('交付图片超过固定大小限制',409)
                layer=row.get('logo_snapshot') or run['logo_snapshot']
                template=row.get('logo_template') or layer['placements'][row['placement_id']]['logo_template']
                actual_logo=template['asset_id'] if spec['modules']['logo'] else None
                logo_sha=row.get('logo_asset_sha256') or (layer['assets'].get(actual_logo) or {}).get('sha256')
                manifest.append(dict(placement_id=row['placement_id'],image_index=row['image_index'],version=row['version'],
                                     baseline_version=row['baseline_version'],width=row['width'],height=row['height'],sha256=row['sha256'],
                                     path=archive_path,platform=spec.get('platform'),placement_name=spec.get('name'),logo_asset_id=actual_logo,
                                     **({'confirmed_at_delivery':True} if row.get('final_review') else {}),
                                     logo_asset_sha256=logo_sha,logo_template=copy.deepcopy(template)))
            version=len(run['packages'])+1;pid=uuid.uuid4().hex
            target=Path(run['directory'])/'packages'/f'v{version:03d}-{pid}.zip';target.parent.mkdir(parents=True,exist_ok=True)
            temporary=target.with_suffix('.tmp.zip')
            try:
                with zipfile.ZipFile(temporary,'w',zipfile.ZIP_DEFLATED) as archive:
                    for row,item in zip(rows,manifest):archive.write(row['path'],item['path'])
                    package_manifest={'run_id':rid,'mode':run['mode'],'logo_asset_id':logo_asset_id,'images':manifest}
                    if layout:package_manifest['archive_layout']=layout
                    if partial:
                        package_manifest.update(partial=True,expected_count=total,missing=missing)
                        lines=[f'部分交付：本包包含 {len(rows)} / {total} 张。不是完整套图。','未包含的版位：']
                        lines.extend(f"{o['platform']} · {o['placement_name']} · 图 {o['image_index']} · {o['width']} × {o['height']}"
                                     for o in missing)
                        archive.writestr('未完成版位.txt','\n'.join(lines)+'\n')
                    archive.writestr('交付清单.json',json.dumps(package_manifest,ensure_ascii=False,indent=2))
                with zipfile.ZipFile(temporary) as archive:
                    if archive.testzip() is not None:raise UserError('图包文件校验失败')
                    for item in manifest:
                        if hashlib.sha256(archive.read(item['path'])).hexdigest()!=item['sha256']:raise UserError('图包图片哈希核验失败')
                os.replace(temporary,target)
            finally:temporary.unlink(missing_ok=True)
            package=dict(id=pid,version=version,image_count=len(rows),download_url='/api/learning-machine/runs/'+rid+'/packages/'+pid,
                         logo_asset_id=logo_asset_id,sha256=_digest(target),mode=run['mode'],created_at=time.time(),path=str(target),fingerprint=fingerprint)
            if layout:package['archive_layout']=layout
            if partial:package.update(partial=True,expected_count=total)
            with self.engine.lock:run['packages'].append(package);self._save(run)
            return {k:v for k,v in package.items() if k!='path'}
        finally:
            with self.engine.lock:
                self._packaging.discard(rid)
                if not partial:run['busy']=False;self._save(run)

    def package_file(self,rid,package_id):
        return self.image(rid,'package',package_id)

    def close(self):
        with self.engine.lock:
            if self._closed:return
            for run in self.runs.values():
                if run.get('busy'):
                    run.update(busy=False,status='interrupted',error='本机服务已停止，已有图片和版本已保留')
                    if run['suite']['status']=='generating':run['suite']['status']='interrupted'
                    for row in [run['baseline'],*run['masters'],*run['outputs']]:
                        if row['status'] in ACTIVE:row.update(status='interrupted',query_required=bool(row.get('query_required') or row.get('provider_query_retry') or self._has_receipt(row)))
                    self._save(run)
            self._closed=True;self.stop_event.set();threads=list(self._threads)
            from .scene_planner import PlanningStopped
            for timer,future in self._query_retries.items():
                timer.cancel()
                if not future.done():future.set_exception(PlanningStopped())
            self._query_retries.clear()
        for thread in threads:thread.join(timeout=2)
        self.visual_pool.shutdown(wait=False,cancel_futures=True)
