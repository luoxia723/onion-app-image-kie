const {test}=require('node:test');
const assert=require('node:assert/strict');
const {createHash,createHmac,randomBytes,webcrypto}=require('node:crypto');
globalThis.crypto??=webcrypto;
test('回调只保存编号，只有本机凭据能查询，重复通知不重写',async()=>{
 const worker=(await import('../services/kie-receipts/worker.mjs')).default;
 const sent=[],store=new Map();
 const env={TICKET_KEY:randomBytes(32).toString('hex'),LIMITS:{limit:()=>({success:true})},
  RECEIPTS:{get:k=>store.get(k),put:(k,v,o)=>{sent.push([k,v,o]);store.set(k,v)}}};
 const post=(path,data,headers={})=>worker.fetch(new Request('https://example.invalid'+path,{method:'POST',body:JSON.stringify(data),headers}),env);
 const secret=randomBytes(32).toString('hex'),id=createHash('sha256').update(secret).digest('hex');
 const {ticket}=await (await post('/v1/ticket',{id})).json();
 assert.equal((await post('/v1/lookup',{secret,ticket})).status,202);
 assert.equal((await post('/v1/lookup',{secret:id,ticket})).status,403);
 const url='/v1/callback/'+ticket,data={data:{taskId:'test-only',param:'sensitive',resultJson:'private'}};
 assert.equal((await post(url+'x',data)).status,400);
 assert.equal((await post(url,data)).status,200);
 assert.equal((await post(url,data)).status,200);
 assert.deepEqual(sent,[[id,'test-only',{expirationTtl:86400}]]);
 assert.deepEqual(await (await post('/v1/lookup',{secret,ticket})).json(),{task_id:'test-only'});
 assert.equal((await post(url,{data:{taskId:'other'}})).status,409);
 env.KIE_WEBHOOK_HMAC_KEY=secret;
 assert.equal((await post(url,data)).status,403);
 const ts=String(Math.floor(Date.now()/1000));
 const headers={'X-Webhook-Timestamp':ts,'X-Webhook-Signature':createHmac('sha256',secret).update('test-only.'+ts).digest('base64')};
 assert.equal((await post(url,data,headers)).status,200);
 assert.equal((await post(url,{data:{taskId:'other'}},headers)).status,403);
});
