const assert=require('node:assert/strict');
const fs=require('node:fs'),vm=require('node:vm');
const source=fs.readFileSync('web/app.js','utf8');
let sequence=0;const requests=[];
const context=vm.createContext({sessionStorage:{},crypto:{randomUUID:()=>`request-${++sequence}`},Date,performance,
  document:{getElementById(){return {}; }},fetch:async(path,options)=>{requests.push({path,options,body:JSON.parse(options.body)});return{ok:true,json:async()=>({ok:true})};}});
vm.runInContext(source.slice(0,source.indexOf('function click('))+source.slice(source.indexOf('function browserTiming('),source.indexOf('function bindHold(')),context);
vm.runInContext('connection.connected=true',context);
(async()=>{
 await vm.runInContext("control({action:'up',intent_id:'hold',client_timing:{event:browserTiming('pointerdown')}})",context);
 await vm.runInContext("control({action:'stop',intent_id:'hold',client_timing:{event:browserTiming('pointerup')}},true)",context);
 assert.equal(requests.length,2);
 assert.notEqual(requests[0].body.request_id,requests[1].body.request_id);
 for(const {body} of requests){
   assert.equal(body.intent_id,'hold');
   assert.ok(Number.isFinite(body.client_timing.sent.epoch_ms));
   assert.ok(body.client_timing.sent.performance_ms>=body.client_timing.event.performance_ms);
   assert.equal(body.client_timing.event.time_origin_ms,body.client_timing.sent.time_origin_ms);
 }
 assert.equal(requests[0].body.client_timing.event.event,'pointerdown');
 assert.equal(requests[1].body.client_timing.event.event,'pointerup');
 assert.equal(requests[1].options.keepalive,true);
 console.log('Control timing metadata passed: one request per action, correlated intent, separate browser clocks.');
})().catch(e=>{console.error(e);process.exitCode=1;});
