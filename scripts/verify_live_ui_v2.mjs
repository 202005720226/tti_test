// Real installed Chrome + local fixture. No cloud calls or browser extensions.
import {spawn} from 'node:child_process';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
const root=process.cwd(), out=path.join(root,'docs');
const profile=await fs.mkdtemp(path.join(os.tmpdir(),'agentsphere-ui-v2-'));
const port=8765;
const chrome=spawn('C:/Program Files/Google/Chrome/Application/chrome.exe',['--headless=new','--remote-debugging-port=0','--user-data-dir='+profile,'--no-first-run','--no-default-browser-check','about:blank'],{windowsHide:true,stdio:'ignore'});
let socket;const evidence={source:'REAL_CHROME_LIVE_LOCAL_SERVER_NO_CLOUD',checks:[],screenshots:[]};
const delay=ms=>new Promise(r=>setTimeout(r,ms));
try{
 let debug;
 for(let i=0;i<100;i++){try{debug=(await fs.readFile(path.join(profile,'DevToolsActivePort'),'utf8')).split('\n')[0];break;}catch{await delay(100);}}
 if(!debug)throw Error('Chrome did not publish DevToolsActivePort');
 const tabs=await (await fetch('http://127.0.0.1:'+debug+'/json/list')).json();
 socket=new WebSocket(tabs.find(t=>t.type==='page').webSocketDebuggerUrl);
 await new Promise((resolve,reject)=>{socket.onopen=resolve;socket.onerror=reject});
 let id=0;const pending=new Map();socket.onmessage=e=>{const msg=JSON.parse(e.data);if(msg.id){const p=pending.get(msg.id);pending.delete(msg.id);if(msg.error)p.reject(Error(JSON.stringify(msg.error)));else p.resolve(msg.result);}};
 const cdp=(method,params={})=>new Promise((resolve,reject)=>{const n=++id;pending.set(n,{resolve,reject});socket.send(JSON.stringify({id:n,method,params}));});
 const evaluate=async expression=>{const r=await cdp('Runtime.evaluate',{expression,awaitPromise:true,returnByValue:true});if(r.exceptionDetails)throw Error(JSON.stringify(r.exceptionDetails));return r.result.value;};
 const check=async(name,expression)=>{const value=await evaluate(expression);evidence.checks.push({name,passed:!!value,value});if(!value)throw Error('Failed UI check: '+name);};
 await cdp('Page.enable');await cdp('Emulation.setDeviceMetricsOverride',{width:1440,height:1100,deviceScaleFactor:1,mobile:false});
 await cdp('Page.navigate',{url:'http://127.0.0.1:'+port+'/#tti'});
 for(let i=0;i<100;i++){if(await evaluate("document.readyState==='complete' && document.getElementById('tti-concurrency')?.disabled"))break;await delay(100);}
 await check('five_cards_and_p99',"document.querySelectorAll('#tti-summary article').length===5 && document.getElementById('tti-p99').textContent.includes('N/A')");
 await check('serial_fixed_one',"document.getElementById('tti-concurrency').disabled && document.getElementById('tti-concurrency').value==='1'");
 await check('default_interval_two',"document.getElementById('tti-batch-interval').value==='2'");
 await check('config_order',"[...document.querySelectorAll('.tti-settings > label')].slice(0,3).map(e=>e.textContent).join('|').match(/^执行模式.*执行轮数.*并行沙箱数/)!=null");
 await evaluate("document.getElementById('tti-mode').value='parallel';document.getElementById('tti-mode').dispatchEvent(new Event('change'));document.getElementById('tti-concurrency').value='5';document.getElementById('tti-concurrency').dispatchEvent(new Event('input'));document.getElementById('tti-rounds').value='3';document.getElementById('tti-rounds').dispatchEvent(new Event('input'))");
 await check('three_rounds_five_total15',"document.getElementById('tti-runs').value==='15' && document.getElementById('tti-runs').readOnly");
 await evaluate("document.getElementById('tti-engine').value='async_io';document.getElementById('tti-engine').dispatchEvent(new Event('change'))");
 await check('engine_and_pool_scope',"document.getElementById('tti-engine').value==='async_io' && document.getElementById('tti-connection').parentElement.textContent.includes('应用 HTTP') && document.getElementById('tti-connection').options.length===2");
 await evaluate("document.getElementById('tti-concurrency').value='51'");await check('invalid_51',"!document.getElementById('tti-concurrency').checkValidity()");await evaluate("document.getElementById('tti-concurrency').value='5'");
 for(const [width,name] of [[1440,'batch_ui_live_desktop_v2.png'],[800,'batch_ui_live_narrow_v2.png']]){
  await cdp('Emulation.setDeviceMetricsOverride',{width,height:1100,deviceScaleFactor:1,mobile:false});await delay(200);
  const shot=await cdp('Page.captureScreenshot',{format:'png',captureBeyondViewport:true});await fs.writeFile(path.join(out,name),Buffer.from(shot.data,'base64'));evidence.screenshots.push(name);
 }
 await check('not_connected_to_cloud',"document.getElementById('connection-badge').textContent==='未连接'");
 evidence.passed=true;
}catch(e){evidence.passed=false;evidence.error=String(e);process.exitCode=1;}
finally{if(socket)socket.close();chrome.kill();await fs.writeFile(path.join(out,'browser_live_acceptance_v2.json'),JSON.stringify(evidence,null,2));console.log(JSON.stringify(evidence));}
