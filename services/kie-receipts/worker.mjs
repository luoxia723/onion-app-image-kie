// A one-way mailbox. The client always rechecks the task with KIE before use.
const enc = new TextEncoder();
const hex = bytes => Array.from(new Uint8Array(bytes), b => b.toString(16).padStart(2, "0")).join("");
const unhex = s => Uint8Array.from(s.match(/../g), pair => parseInt(pair, 16));
const digest = async s => hex(await crypto.subtle.digest("SHA-256", enc.encode(s)));
const keyFor = key => crypto.subtle.importKey("raw", enc.encode(key), {name:"HMAC", hash:"SHA-256"}, false, ["sign", "verify"]);
const sign = async (key,text) => hex(await crypto.subtle.sign("HMAC", await keyFor(key), enc.encode(text)));
const verify = async (key,mac,text) => crypto.subtle.verify("HMAC", await keyFor(key), mac, enc.encode(text));
const json = (data,status=200) => Response.json(data,{status,headers:{"Cache-Control":"no-store","X-Content-Type-Options":"nosniff"}});
const invalid = () => json({ok:false},400);
const idFormat = /^[0-9a-f]{64}$/;
const ticketFormat = /^([0-9a-f]{64})\.([0-9]{10})\.([0-9a-f]{64})$/;
const lifetime = 86400;

async function readBody(request, limit) {
  if (!request.body || Number(request.headers.get("Content-Length"))>limit) return null;
  const reader=request.body.getReader(),decoder=new TextDecoder();
  let length=0,text="";
  while(true){
    const {value,done}=await reader.read();
    if(done)break;
    length+=value.byteLength;
    if(length>limit){await reader.cancel();return null}
    text+=decoder.decode(value,{stream:true});
  }
  try{return JSON.parse(text+decoder.decode())}catch{return null}
}

async function route(request,env){
  const {pathname}=new URL(request.url);
  if(request.method==="GET"&&pathname==="/health")
    return json({ok:Boolean(env.RECEIPTS&&env.TICKET_KEY),version:1});
  if(request.method!=="POST"||!env.TICKET_KEY)return json({ok:false},404);
  const callback=pathname.startsWith("/v1/callback/");
  if(!callback&&pathname!=="/v1/lookup"&&pathname!=="/v1/ticket")return json({ok:false},404);
  const ip=request.headers.get("CF-Connecting-IP")||"unknown";
  const bucket=callback?"callback":pathname;
  if(!(await env.LIMITS.limit({key:bucket+":"+ip})).success)return json({ok:false},429);
  const now=Math.floor(Date.now()/1000);
  const body=await readBody(request,callback?512*1024:1024);
  if(!body||typeof body!=="object")return invalid();
  if(pathname==="/v1/ticket"){
    if(typeof body.id!=="string"||!idFormat.test(body.id))return invalid();
    const text=body.id+"."+(now+lifetime);
    return json({ticket:text+"."+await sign(env.TICKET_KEY,text)});
  }
  const ticket=callback?pathname.slice("/v1/callback/".length):body.ticket;
  const parts=typeof ticket==="string"&&ticketFormat.exec(ticket);
  if(!parts)return invalid();
  const [,id,expiry,mac]=parts;
  if(Number(expiry)<=now)return json({ok:false},410);
  if(!await verify(env.TICKET_KEY,unhex(mac),id+"."+expiry))return json({ok:false},403);
  if(!callback){
    if(typeof body.secret!=="string"||!idFormat.test(body.secret)||await digest(body.secret)!==id)
      return json({ok:false},403);
    const value=await env.RECEIPTS.get(id);
    return value?json({task_id:value}):json({pending:true},202);
  }
  const task=body.data?.taskId;
  if(typeof task!=="string"||!/^[a-zA-Z0-9_.:-]{1,200}$/.test(task))return invalid();
  // Optional KIE-origin authentication in addition to the expiring callback
  // capability. Task state, image URLs and input fields are never trusted here.
  if(env.KIE_WEBHOOK_HMAC_KEY){
    const timestamp=request.headers.get("X-Webhook-Timestamp")||"";
    const signature=request.headers.get("X-Webhook-Signature")||"";
    if(!/^\d{10}$/.test(timestamp)||Math.abs(Number(timestamp)-now)>300||!/^[A-Za-z0-9+/]{43}=$/.test(signature))
      return json({ok:false},403);
    const bytes=Uint8Array.from(atob(signature),c=>c.charCodeAt(0));
    if(!await verify(env.KIE_WEBHOOK_HMAC_KEY,bytes,task+"."+timestamp))return json({ok:false},403);
  }
  const existing=await env.RECEIPTS.get(id);
  if(existing&&existing!==task)return json({ok:false},409);
  if(!existing)await env.RECEIPTS.put(id,task,{expirationTtl:lifetime});
  return json({ok:true});
}

export default {
  async fetch(request,env){
    try{return await route(request,env)}
    catch{return json({ok:false},503)}
  }
};
