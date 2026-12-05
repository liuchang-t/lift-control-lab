const assert=require('node:assert/strict');
const fs=require('node:fs');const vm=require('node:vm');
const source=fs.readFileSync('web/app.js','utf8');
const body=source.slice(source.indexOf('const holds=new Set();'),source.indexOf('function releaseAll('));
function setup(control){
 const timers=new Map(),timeouts=new Map(),events={},notes=[];let n=0;
 const button={disabled:false,classList:{add(){},remove(){}},setPointerCapture(){},addEventListener(k,f){events[k]=f;}};
 const context=vm.createContext({Set,TypeError,AbortController,Date,performance,connection:{connected:true},crypto:{randomUUID:()=>`intent-${++n}`},control,notify:x=>notes.push(x),refreshReadiness(){},setInterval:f=>{timers.set(++n,f);return n;},clearInterval:id=>timers.delete(id),setTimeout:f=>{timeouts.set(++n,f);return n;},clearTimeout:id=>timeouts.delete(id)});
 vm.runInContext(body,context);context.button=button;vm.runInContext("bindHold(button,'up')",context);
 return {context,timers,timeouts,events,notes,down:()=>events.pointerdown({button:0,pointerId:1,preventDefault(){}})};
}
async function run(){
 let accept;const calls=[];
 const a=setup(async c=>{calls.push(c);if(c.action==='up')await new Promise(r=>accept=r);});
 const pending=a.down();assert.equal(a.timers.size,0);accept();await pending;await Promise.resolve();
 assert.equal(a.timers.size,1);assert.equal(calls.filter(c=>c.action==='heartbeat').length,1);
 assert.equal(calls[0].client_timing.event.event,'pointerdown');assert.ok(Number.isFinite(calls[0].client_timing.event.performance_ms));
 await a.events.pointerup({type:'pointerup'});assert.equal(a.timers.size,0);assert.equal(calls.at(-1).action,'stop');
 assert.equal(calls.at(-1).client_timing.event.event,'pointerup');
 const b=setup(async c=>{if(c.action==='heartbeat')throw Error('点动保活超时');});
 await b.down();await new Promise(r=>setImmediate(r));
 assert.equal(b.timers.size,0);assert.equal(b.notes.length,1);assert.match(b.notes[0],/保活超时/);
 let finish;const cCalls=[];
 const c=setup(async v=>{cCalls.push(v);if(v.action==='up')await new Promise(r=>finish=r);});
 const starting=c.down();await c.events.pointerup();finish();await starting;
 assert.equal(c.timers.size,0);assert.equal(cCalls.filter(v=>v.action==='heartbeat').length,0);
 const globalCalls=[];const g=setup(async v=>globalCalls.push(v));
 await g.down();
 vm.runInContext(source.slice(source.indexOf('function releaseAll('),source.indexOf("click('servoEnable'")),g.context);
 await vm.runInContext('releaseAll(false)',g.context);
 await g.events.pointerup();
 assert.equal(globalCalls.filter(v=>v.action==='stop').length,0);
 assert.equal(g.timers.size,0);
 // A brief 4G failure does not issue stop while the button is still held.
 const jitterCalls=[];let heartbeats=0;
 const jitter=setup(async v=>{jitterCalls.push(v);if(v.action==='heartbeat'&&++heartbeats===1)throw new TypeError('Failed to fetch');});
 await jitter.down();await new Promise(r=>setImmediate(r));
 assert.equal(jitter.timers.size,1);assert.equal(jitter.notes.length,0);
 assert.equal(jitterCalls.filter(v=>v.action==='stop').length,0);
 await [...jitter.timers.values()][0]();assert.equal(heartbeats,2);
 await jitter.events.pointerup();assert.equal(jitterCalls.at(-1).action,'stop');
 // A hung request is bounded, retries never overlap, and release is immediate.
 let inflight=0,maxInflight=0;const stalledCalls=[];
 const stalled=setup(async (v,keepalive,signal)=>{
   stalledCalls.push(v);if(v.action!=='heartbeat')return;
   inflight++;maxInflight=Math.max(maxInflight,inflight);
   try{await new Promise((resolve,reject)=>signal.addEventListener('abort',()=>{const e=Error('timeout');e.name='AbortError';reject(e);}));}
   finally{inflight--;}
 });
 await stalled.down();await [...stalled.timers.values()][0]();
 assert.equal(stalledCalls.filter(v=>v.action==='heartbeat').length,1);
 [...stalled.timeouts.values()][0]();await new Promise(r=>setImmediate(r));
 assert.equal(stalled.timers.size,1);assert.equal(stalled.notes.length,0);
 const next=[...stalled.timers.values()][0]();
 assert.equal(stalledCalls.filter(v=>v.action==='heartbeat').length,2);
 await stalled.events.pointerup();assert.equal(stalledCalls.at(-1).action,'stop');
 assert.equal(stalled.timers.size,0);assert.equal(maxInflight,1);
 [...stalled.timeouts.values()][0]();await next;
 // A late failure from a released hold cannot stop a newly pressed hold.
 let lateReject;const oldCalls=[];
 const old=setup(async v=>{oldCalls.push(v);if(v.action==='heartbeat'&&!lateReject)await new Promise((r,j)=>lateReject=j);});
 await old.down();await old.events.pointerup();await old.down();
 lateReject(Error('旧保活/已停止的运动会话'));await new Promise(r=>setImmediate(r));
 assert.equal(old.timers.size,1);assert.equal(old.notes.length,0);
 assert.equal(oldCalls.filter(v=>v.action==='stop').length,1);
 await old.events.pointerup();
 console.log('Hold lifecycle passed: immediate release, jitter retry, bounded in-flight heartbeat, closed intents never revive.');
}
run().catch(e=>{console.error(e);process.exitCode=1;});
