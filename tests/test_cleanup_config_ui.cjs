const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const source=fs.readFileSync('web/app.js','utf8'),html=fs.readFileSync('web/index.html','utf8');
const elements={},handlers={},requests=[];
const element=id=>elements[id]??=({raw:'',get value(){return this.raw;},set value(v){this.raw=String(v);},dataset:{},addEventListener(){}});
const initial={home_enable_hold_s:4,home_disable_hold_s:.2,stop_sample_count:3,stop_sample_interval_s:.06,
 stop_position_span:20,di_wait_timeout_s:3,di_poll_interval_s:.05,servo_stop_timeout_s:3,stop_retry_interval_s:.05,stop_timeout_s:3,
 pp_limits:{min_pp_speed_cm_s:.107764458,max_pp_speed_cm_s:3.5921486},cm_per_rev:.35921486,pulses_per_rev:10000,soft_lower_cm:1,soft_upper_cm:182,travel_cm:183.7};
const context=vm.createContext({$:element,click:(id,fn)=>handlers[id]=fn,config:{},editingMechanical:false,
 notify(){},api:async(path,body)=>{requests.push({path,body});return {...initial,...body};}});
vm.runInContext(source.slice(source.indexOf('const configKeys='),source.indexOf('function ageSeconds(')),context);
context.initial=initial;vm.runInContext('showConfig(initial)',context);
for(const key of Object.keys(initial).slice(0,10)){
 assert.match(html,new RegExp('id="'+key+'"'));
 assert.equal(Number(element(key).value),initial[key]);
 assert.equal(Object.hasOwn(JSON.parse(element('config').value),key),false);
}
(async()=>{
 assert.equal(Number(element('max_pp_speed_cm_s').value),3.5921486);
 element('max_pp_speed_cm_s').value='5';
 element('home_enable_hold_s').value='2';element('stop_sample_count').value='4';
 element('stop_timeout_s').value='1.2';element('di_wait_timeout_s').value='5';
 await handlers.saveConfig();
 assert.equal(requests[0].body.max_pp_speed_cm_s,5);
 assert.equal(Object.hasOwn(requests[0].body,'max_pp_speed'),false);
 assert.equal(Object.hasOwn(requests[0].body,'min_pp_speed_cm_s'),false);
 assert.equal(requests.length,1);assert.equal(requests[0].path,'/api/config');
 assert.equal(requests[0].body.home_enable_hold_s,2);assert.equal(requests[0].body.stop_sample_count,4);
 assert.equal(requests[0].body.stop_timeout_s,1.2);assert.equal(requests[0].body.di_wait_timeout_s,5);
 assert.equal(Number(element('home_enable_hold_s').value),2);
 element('stop_sample_count').value='';await assert.rejects(handlers.saveConfig,/不能为空/);
 assert.equal(requests.length,1);
 console.log('Cleanup parameter controls: load, save, separate timeouts and blank validation passed.');
})().catch(e=>{console.error(e);process.exitCode=1;});
