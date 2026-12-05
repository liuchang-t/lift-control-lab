const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),vm=require('node:vm');
const nodes=new Map();
function node(){return {dataset:{},style:{},children:[],value:'',hidden:false,disabled:false,events:{},classList:{add(){},remove(){}},addEventListener(n,f){this.events[n]=f;},replaceChildren(){this.children=[];},appendChild(x){this.children.push(x);},append(...xs){this.children.push(...xs);}};}
const get=id=>{if(!nodes.has(id))nodes.set(id,node());return nodes.get(id);};
const ctx=vm.createContext({crypto:{randomUUID:()=>String(Math.random())},performance,AbortController,TypeError,sessionStorage:{liftLabClient:'test'},document:{getElementById:get,createElement:node,querySelectorAll:()=>[],addEventListener(){}},window:{addEventListener(){}},fetch:()=>new Promise(()=>{}),EventSource:class{},Set,clearTimeout(){},clearInterval(){},setTimeout(){return 0;},setInterval(){return 0;},Date});
vm.runInContext(fs.readFileSync(path.join(__dirname,'../web/log-buffer.js'),'utf8'),ctx);
vm.runInContext(fs.readFileSync(path.join(__dirname,'../web/app.js'),'utf8'),ctx);
(async()=>{
 vm.runInContext("connection={connected:true,state:'connected',mode:'sim'}",ctx);
 const calls=[];ctx.fetch=async(url,opts)=>{calls.push({url,body:opts.body?JSON.parse(opts.body):null});return {ok:true,json:async()=>({})};};
 vm.runInContext('renderEstop({software_estop_locked:false})',ctx);
 await get('estop').events.click();
 assert.equal(calls.filter(x=>x.body?.action).at(-1).body.action,'estop');
 vm.runInContext('renderEstop({software_estop_locked:true,estop_active:true})',ctx);
 assert.equal(get('estop').ariaPressed,'true');assert.match(get('estop').textContent,/解锁/);
 await get('estop').events.click();
 assert.equal(calls.filter(x=>x.body?.action).at(-1).body.action,'reset_estop');
 assert.equal(calls.some(x=>x.url==='/api/arm'),false);
 vm.runInContext('renderEstop({software_estop_locked:false,estop_active:true})',ctx);
 assert.match(get('estopTitle').textContent,/未连接|已按下/);
 assert.equal(get('estop').ariaPressed,'false');
 console.log('Software ESTOP button locks/unlocks explicitly; no arm or automatic motion request.');
})().catch(e=>{console.error(e);process.exitCode=1;});
