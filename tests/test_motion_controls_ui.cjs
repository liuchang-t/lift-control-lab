const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const nodes=new Map(),calls=[],timers=new Set();
function node(){
  const classes=new Set();
  return {dataset:{},style:{},events:{},value:'',classList:{
    add:k=>classes.add(k),remove:k=>classes.delete(k),contains:k=>classes.has(k)},
    setPointerCapture(){},addEventListener(k,f){this.events[k]=f;},replaceChildren(){},appendChild(){},
    click(){if(!this.disabled)return this.events.click();}};
}
function get(id){if(!nodes.has(id))nodes.set(id,node());return nodes.get(id);}
const jog=['up','down'].map(k=>{const b=get(k);b.dataset.jog=k;return b;});
const bounds=['min','max'].map(k=>{const b=get(k);b.dataset.action=k;return b;});
let n=0,resolveStart;
const ctx=vm.createContext({
  crypto:{randomUUID:()=>String(++n)},performance,AbortController,sessionStorage:{liftLabClient:'sim'},
  document:{getElementById:get,createElement:node,addEventListener(){},querySelectorAll:q=>q==='[data-jog]'?jog:q==='[data-action]'?bounds:[]},
  window:{addEventListener(){}},EventSource:class{},fetch:()=>new Promise(()=>{}),
  setInterval:f=>{timers.add(f);return f;},clearInterval:f=>timers.delete(f),setTimeout,clearTimeout
});
for(const file of ['web/log-buffer.js','web/app.js'])vm.runInContext(fs.readFileSync(file,'utf8'),ctx);
ctx.fetch=async(path,options)=>{
  if(!path.endsWith('/control'))return {ok:true,json:async()=>({})};
  const body=JSON.parse(options.body);calls.push(body);
  if(['up','down','min','max','goto'].includes(body.action))await new Promise(r=>resolveStart=r);
  return {ok:true,json:async()=>({status:{details:{state:body.action==='stop'?'IDLE':'MOVING'}}})};
};
vm.runInContext("connection={connected:true,state:'connected',mode:'sim'};refreshReadiness=async()=>{}",ctx);
function render(state,other={}){
  ctx.snapshot={status:{online:true,implementation:'candidate',details:{
    state,position_trusted:true,soft_lower_cm:1.25,soft_upper_cm:178.5,...other}}};
  vm.runInContext('render(snapshot)',ctx);
}
function locked(except){
  for(const k of ['up','down','home','min','max','goto','target','ppSpeed','pvSpeed','savePpParameters','saveConfig'])
    assert.equal(get(k).disabled,k!==except,k);
  for(const k of ['stop','stopPosition','estop','resetFault','servoEnable','servoDisable','servoP03Enable','servoP03Disable','sendFrame'])
    assert.equal(get(k).disabled,false,k);
}
const press=k=>get(k).events.pointerdown({button:0,pointerId:1,preventDefault(){}});
(async()=>{
  render('IDLE');
  const originalFetch=ctx.fetch;
  let captures=0;
  ctx.fetch=async(path,options)=>{
    assert.equal(path,'/api/diagnostics');
    assert.equal(options.method,'POST');
    captures++;
    return {ok:true,json:async()=>({id:'20261211-140730-test',status:'partial',reason:'manual',file:'/tmp/test.json'})};
  };
  await get('captureDiagnostics').click();
  assert.equal(captures,1);
  assert.match(get('diagnosticResult').textContent,/手动快照 部分保存 14:07:30/);
  assert.equal(get('diagnosticResult').dataset.tip,'/tmp/test.json');
  ctx.fetch=originalFetch;
  for(const state of ['STARTING','MOVING','HOMING','STOPPING']){render(state);locked();}
  render('IDLE',{pending_stop:true});locked();
  render('IDLE',{home_exit_pending:true});locked();
  render('IDLE');
  for(const [k,v] of [['min',1.25],['max',178.5]]){
    const starting=get(k).click();locked();assert.equal(Number(get('target').value),v);
    get('goto').click();get('home').click();assert.equal(calls.at(-1).action,k);
    resolveStart();await starting;locked();render('STOPPING');locked();render('IDLE');
    assert.equal(Number(get('target').value),v);
  }
  assert.deepEqual(calls.map(c=>c.action),['min','max']);
  const start=press('up');locked('up');render('STARTING');locked('up');
  resolveStart();await start;render('MOVING');locked('up');
  assert.equal(calls.at(-1).action,'heartbeat');
  const id=calls.at(-1).intent_id;
  await get('up').events.pointerup({type:'pointerup'});
  assert.equal(calls.at(-1).action,'stop');assert.equal(calls.at(-1).intent_id,id);
  assert.equal(get('down').disabled,false);
  const early=press('down');locked('down');
  await get('down').events.lostpointercapture({type:'lostpointercapture'});
  assert.equal(calls.at(-1).action,'stop');
  resolveStart();await early;
  assert.equal(calls.filter(c=>c.action==='heartbeat').length,1);
  assert.equal(get('up').disabled,false);
  console.log('Motion controls: busy states, intervention, bound targets, release, immediate reversal and early capture loss passed.');
})().catch(e=>{console.error(e);process.exitCode=1;});
