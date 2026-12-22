"""One durable queue shared by every browser, with fair task admission."""
import time
from pathlib import Path
from .learning_workflow import dependencies

STAGES={'uploading':'正在上传参考图','generating':'正在生成','downloading':'正在下载','processing':'正在处理尺寸'}

MAX_UNCONFIRMED_CREATES=3


def collecting_result(slot):
    return bool(slot.get('resume') or slot.get('local_result_sha256')
                or slot.get('ximalaya_review',{}).get('status')=='export_pending')


def needs_submission(round_,slot):
    return not (round_['simulation'] or collecting_result(slot)
                or slot.get('production_mode')=='local_resize'
                or slot.get('ximalaya_review',{}).get('status')=='pending')


def held(round_,slot):
    return (round_.get('paused') or (round_.get('stopped') and not collecting_result(slot))
            or (round_.get('submission_paused') and needs_submission(round_,slot)))


def stop_new_work(round_):
    round_.update(stopped=True,paused=False,submission_paused=False,uncertain_submissions=0)
    Path(round_['stop_marker']).touch()
    if round_.get('planning_status') in ('queued','running'):round_['planning_status']='stopped'
    for slot in round_['slots']:
        if slot['state']=='queued' and not collecting_result(slot):
            slot['state']='stopped'


class SchedulerMixin:
    def finish_admission(self,r,s,*,accepted=False):
        """Count each new create once. A long poll/download does not occupy a create permit."""
        if s['id'] not in self.awaiting_receipts:return
        self.awaiting_receipts.remove(s['id'])
        if accepted:
            r['uncertain_submissions']=0
        elif self.image_kie_recovery(s) in ('reconcile','blocked'):
            self.note_uncertain_submission(r)

    @staticmethod
    def note_uncertain_submission(r):
        if r.get('stopped'):return
        r['uncertain_submissions']=r.get('uncertain_submissions',0)+1
        if r['uncertain_submissions']>=MAX_UNCONFIRMED_CREATES:
            r['submission_paused']=True

    def queue_status(self):
        with self.lock:
            queued=waiting=running=paused=planning=0
            for t in self.tasks.values():
                if t.get('deleted_at'): continue
                for r in t['rounds']:
                    planning+=r.get('planning_status')=='running'
                    for s in r['slots']:
                        if s['state']=='generating': running+=1
                        elif s['state']=='queued':
                            if held(r,s): paused+=1
                            else:
                                sources=dependencies(r,s)
                                if not s.get('plan_ready',True) or any(x['state']!='done' or x.get('local_processing') or not x.get('delivery_eligible',True) for x in sources): waiting+=1
                                else: queued+=1
            shared=self.pool.stats() if hasattr(self.pool,'stats') else None
            return dict(running=shared['running'] if shared else running,
                        queued=queued+(shared['queued'] if shared else 0),waiting=waiting,paused=paused,planning=planning,
                        limit=min(self.throttle,self.settings.concurrency),processing_limit=4,planning_limit=1,
                        blocked_reason='服务限流，暂缓新图片任务' if time.monotonic()<getattr(self,'image_backoff_until',0) else (self.last_scheduler_error or {}).get('message'),maintenance=self.maintenance_active)

    def dispatch_tick(self):
        with self.lock:
            if self.maintenance_active:return
            if self.throttle<self.image_worker_limit and time.time()>=self.next_throttle_recovery:
                self.throttle+=1;self.next_throttle_recovery=time.time()+30
                self.pool.wake()
            queues={}
            tasks=list(self.tasks.values())
            ids=[t["id"] for t in tasks]
            if self.last_planned in ids:
                i=ids.index(self.last_planned)+1;tasks=tasks[i:]+tasks[:i]
            for t in tasks:
                if t.get('deleted_at'): continue
                for r in t['rounds']:
                    if r.get('generation_disabled') or any(s.get('frame') for s in r['slots']):continue
                    pkey=(t['id'],r['id'])
                    if not self.planning_running and r.get('planning_status')=='queued' and not r.get('stopped') and not r.get('paused') and time.time()>=r.get('planning_retry_after',0):
                        r['planning_status']='running';self.last_planned=t['id'];self.planning_running.add(pkey);self.persist(t)
                        self.planning_pool.submit(self.plan_round,t,r,pkey)
                    changed=False
                    for s in r['slots']:
                        if s['state']=='generating':self.sync_provider_ids(t,s,r)
                    # Limit unanswered submissions, not the number of accepted images
                    # polling in parallel. Reserve permits before dispatching a burst.
                    pending=sum(s['id'] in self.awaiting_receipts for s in r['slots'])
                    permits=MAX_UNCONFIRMED_CREATES-r.get('uncertain_submissions',0)-pending
                    for s in r['slots']:
                        if time.time()<s.get('retry_after',0):continue
                        if s['state']!='queued' or not s.get('plan_ready',True) or held(r,s):continue
                        sources=dependencies(r,s)
                        if any(x['state'] in ('failed','blocked_first_failed','stopped') for x in sources):
                            s.update(state='blocked_first_failed',reason_code='first_failed',msg='首模板或母版还没完成，请先处理来源图片' if s.get('production_mode') else '图 1 还没完成，请先处理图 1');changed=True;continue
                        if any(x['state']!='done' or x.get('local_processing') or not x.get('delivery_eligible',True) for x in sources):continue
                        if needs_submission(r,s):
                            if permits<=0:continue
                            permits-=1
                        queues.setdefault(t['id'],[]).append((t,r,s))
                    if changed:self.persist(t)
            for jobs in queues.values():jobs.sort(key=lambda x:(x[2]['idx']==1,x[2].get('t0',0)))
            order=list(queues)
            if self.last_dispatched in order:
                i=order.index(self.last_dispatched)+1;order=order[i:]+order[:i]
            limit=min(self.throttle,self.settings.concurrency)
            if not order or len(self.running)>=limit or time.time()<self.next_submit:return
            from .safety import require_space
            try:require_space(self.settings.output,self.settings.concurrency*16*1024*1024)
            except Exception as exc:
                self.last_scheduler_error={'message':getattr(exc,'message','磁盘检查未完成'),'at':time.time()};return
            if self.last_scheduler_error and self.last_scheduler_error.get('kind')!='scheduler':self.last_scheduler_error=None
            while order and len(self.running)<limit and time.time()>=self.next_submit:
                tid=order.pop(0);t,r,s=queues[tid].pop(0)
                s.update(state='generating',stage='uploading',t0=time.time()*1000)
                if s['idx']>1:
                    head=next(x for x in r['slots'] if x['id']==s['first_id'])
                    s['head_version']=head['att']
                key=(t['id'],r['id'],s['id']);self.running.add(key);self.last_dispatched=tid
                try:self.persist(t)
                except Exception:
                    self.running.discard(key);s.update(state='queued',stage='queued');raise
                if needs_submission(r,s):self.awaiting_receipts.add(s['id'])
                # FairImagePool.submit derives the batch owner from the first argument.
                try:self.pool.submit(self.generate,t,r,s,key)
                except Exception:
                    self.awaiting_receipts.discard(s['id'])
                    self.running.discard(key)
                    s.update(state='queued',stage='queued')
                    self.persist(t)
                    raise
                if queues[tid]:order.append(tid)

    def loop(self):
        last_cleanup=0
        while not self.closed.wait(.2):
            try:
                if time.time()-last_cleanup>30:self.cleanup();last_cleanup=time.time()
                self.dispatch_tick()
            except Exception:
                self.last_scheduler_error={'kind':'scheduler','message':'后台遇到本机读写异常，任务保留，正在重试；可查看数据维护','at':time.time()}
                self.closed.wait(1)
