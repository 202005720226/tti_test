// Real installed Chrome + local fixture. No cloud calls or browser extensions.
import {spawn} from 'node:child_process';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
const root=process.cwd(), out=path.join(root,'docs');
const profile=await fs.mkdtemp(path.join(os.tmpdir(),'agentsphere-ui-v2-'));
const server=spawn(path.join(root,'.venv-new/Scripts/python.exe'),['-B','tests/ui_fixture_v2.py'],{cwd:root,windowsHide:true,stdio:['ignore','pipe','pipe']});
const port=await new Promise((resolve,reject)=>{server.stdout.once('data',x=>resolve(Number(x.toString().trim())));server.once('exit',c=>reject(Error('fixture exit '+c)));server.stderr.on('data',x=>process.stderr.write(x));});
const chrome=spawn('C:/Program Files/Google/Chrome/Application/chrome.exe',['--headless=new','--remote-debugging-port=0','--user-data-dir='+profile,'--no-first-run','--no-default-browser-check','about:blank'],{windowsHide:true,stdio:'ignore'});
let socket;const evidence={source:'REAL_CHROME_LOCAL_MOCK_SERVER_NOT_CLOUD',checks:[],screenshots:[]};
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
 for(let i=0;i<100;i++){if(await evaluate("document.readyState==='complete' && document.getElementById('tti-success')?.textContent.includes('25')"))break;await delay(100);}
 await check('five_equal_cards_p99_right',`(()=>{let a=[...document.querySelectorAll('#tti-summary article')].map(x=>x.getBoundingClientRect());let gaps=a.slice(1).map((r,i)=>r.x-a[i].right);return a.length===5 && Math.max(...a.map(x=>x.width))-Math.min(...a.map(x=>x.width))<1 && Math.max(...gaps)-Math.min(...gaps)<1 && document.getElementById('tti-p99').getBoundingClientRect().x>document.getElementById('tti-p95').getBoundingClientRect().x})()`);
 await check('p99_actual_samples',"document.getElementById('tti-p99').textContent.includes('125')");
 await check('only_batch_configuration_visible',"[...document.querySelectorAll('.tti-settings input')].map(x=>x.id).join(',')==='tti-runs,tti-concurrency,tti-batch-interval' && document.querySelectorAll('.tti-settings select').length===0");
 await check('default_batch_configuration',"document.getElementById('tti-runs').value==='3' && document.getElementById('tti-concurrency').value==='1' && document.getElementById('tti-batch-interval').value==='2'");
 await evaluate("document.getElementById('tti-runs').value='105';document.getElementById('tti-concurrency').value='5'");
 await check('editable_total_above_100',"document.getElementById('tti-runs').value==='105' && !document.getElementById('tti-runs').readOnly && document.getElementById('tti-runs').checkValidity()");
 await check('application_probe_settings', "document.getElementById('tti-port').value==='18789' && document.getElementById('tti-path').value==='/healthz' && !document.getElementById('tti-poll')");
 await check('no_envd_result_column',"![...document.getElementById('tti-rows').parentElement.tHead.rows[0].cells].some(x=>x.textContent.includes('envd'))");
 await evaluate("document.getElementById('tti-concurrency').value='51'");await check('invalid_51',"!document.getElementById('tti-concurrency').checkValidity()");await evaluate("document.getElementById('tti-concurrency').value='5'");
 for(const [width,name] of [[1440,'batch_ui_desktop_v2.png'],[800,'batch_ui_narrow_v2.png']]){
  await cdp('Emulation.setDeviceMetricsOverride',{width,height:1100,deviceScaleFactor:1,mobile:false});await delay(200);
  const shot=await cdp('Page.captureScreenshot',{format:'png',captureBeyondViewport:true});await fs.writeFile(path.join(out,name),Buffer.from(shot.data,'base64'));evidence.screenshots.push(name);
 }
 await evaluate("document.querySelector('[data-page=reports]').click()");
 await check('history_reports_visible',"document.querySelectorAll('#report-list .report-card').length===2 && !document.getElementById('page-reports').hidden");
 await evaluate("document.querySelector('[data-page=tti]').click()");
 await check('cancel_button_visible',"!document.getElementById('cancel-job').hidden");await evaluate("document.getElementById('cancel-job').click()");
 for(let i=0;i<50;i++){if(await evaluate("document.getElementById('job-detail-title').textContent.includes('已停止')"))break;await delay(100);}
 await check('cancel_status_stopped',"document.getElementById('job-detail-title').textContent.includes('已停止') && document.getElementById('cancel-job').hidden");
 await evaluate("document.getElementById('tti-template').value=document.getElementById('tti-template').options[1].value;document.getElementById('tti-template').dispatchEvent(new Event('change'))");
 for(let i=0;i<50;i++){if(await evaluate("document.getElementById('tti-build').options.length>1"))break;await delay(50);}
 await evaluate("document.getElementById('tti-build').value=document.getElementById('tti-build').options[1].value;document.getElementById('tti-build').dispatchEvent(new Event('change'));document.getElementById('tti-runs').value='3';document.getElementById('tti-concurrency').value='4'");
 await check('invalid_combination_button_is_testable',"!document.getElementById('start-tti').disabled");
 await evaluate("document.getElementById('start-tti').click()");await delay(100);
 await check('concurrency_above_total_prevented',"document.getElementById('toast').textContent.includes('并行沙箱数不能超过总台数') && document.querySelectorAll('#job-list .job-chip').length===2");
 await evaluate(`(()=>{
   const originalFetch=window.fetch;
   window.fetch=(url,options)=>{
     if(url!=='/api/jobs')return originalFetch(url,options);
     window.ttiSubmission=JSON.parse(options.body);
     return Promise.resolve(new Response(JSON.stringify({error:'captured in fixture'}),{status:400}));
   };
   document.getElementById('tti-runs').value='105';
   document.getElementById('tti-concurrency').value='4';
   document.getElementById('tti-batch-interval').value='0.5';
   document.getElementById('tti-port').value='8080';
   document.getElementById('tti-path').value='/ready';
   document.getElementById('start-tti').click();
 })()`);
 await check('submitted_formal_defaults',`(()=>{
   const c=window.ttiSubmission?.config;
   return c?.runs===105 && c.concurrency===4 && c.batch_interval_seconds===0.5 && c.mode==='parallel' &&
     c.execution_engine==='thread_pool' && c.connection_strategy==='health_job_pool' &&
     c.diagnostic==='none' && c.diagnostic_delay===1 && c.ready_timeout===60 &&
     c.app_port===8080 && c.health_path==='/ready' && c.health_max_attempts===1 && c.envd_enabled===false && !('rounds' in c) && !('poll_interval' in c);
 })()`);
 evidence.passed=true;
}catch(e){evidence.passed=false;evidence.error=String(e);process.exitCode=1;}
finally{if(socket)socket.close();chrome.kill();server.kill();await fs.writeFile(path.join(out,'browser_acceptance_v2.json'),JSON.stringify(evidence,null,2));console.log(JSON.stringify(evidence));}
