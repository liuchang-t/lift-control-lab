const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const source=fs.readFileSync('web/app.js','utf8');
const nodes=new Map(),pending=[];
const get=id=>{if(!nodes.has(id))nodes.set(id,{});return nodes.get(id);};
const ctx=vm.createContext({sessionStorage:{},crypto:{randomUUID:()=>String(Math.random())},Date,performance,
 document:{getElementById:get},fetch:(path,options)=>new Promise(resolve=>pending.push({body:JSON.parse(options.body),resolve}))});
vm.runInContext(source.slice(0,source.indexOf('function click('))+source.slice(source.indexOf('function browserTiming('),source.indexOf('function bindHold(')),ctx);
vm.runInContext("connection={connected:true,state:'connected'};live={online:true,details:{state:'IDLE',pending_stop:false}};notify('旧操作错误')",ctx);
vm.runInContext("live.details.state='MOVING';reconcileNotice()",ctx);
assert.equal(get('rejection').hidden,true);
vm.runInContext("notify('正在停止');live.details.pending_stop=true;reconcileNotice();notify('正在停止');reconcileNotice()",ctx);
assert.equal(get('rejection').textContent,'正在停止');
vm.runInContext("live.details.pending_stop=false;live.details.state='IDLE';reconcileNotice()",ctx);
assert.equal(get('rejection').hidden,true);
vm.runInContext("notify('旧限位提示');live.online=false;live.details.lower_limit=false;reconcileNotice()",ctx);
assert.equal(get('rejection').hidden,false);
vm.runInContext("live.online=true;reconcileNotice()",ctx);assert.equal(get('rejection').hidden,true);
(async()=>{
 const old=vm.runInContext("control({action:'home'}).catch(e=>e)",ctx);
 const current=vm.runInContext("control({action:'stop'})",ctx);
 pending[1].resolve({ok:true,json:async()=>({ok:true})});await current;
 vm.runInContext("notify('停止已完成')",ctx);
 pending[0].resolve({ok:false,status:409,json:async()=>({detail:'旧启动已取消'})});
 const error=await old;
 assert.equal(error.noticeStale,true);
 assert.equal(get('rejection').textContent,'停止已完成');
 assert.deepEqual(pending.map(x=>x.body.action),['home','stop']);
 console.log('Notice lifecycle: context recovery, no stale-evidence clearing, late response isolation; no extra requests.');
})().catch(e=>{console.error(e);process.exitCode=1;});
