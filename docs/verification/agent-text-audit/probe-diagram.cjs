const puppeteer=require('puppeteer-core');
const fs=require('fs');
const path=require('path');
const {pathToFileURL}=require('url');

(async()=>{
 const root=path.resolve(process.argv[2]);
 const browser=await puppeteer.launch({executablePath:process.env.MANIMIND_CHROME_PATH||'C:/Program Files/Google/Chrome/Application/chrome.exe',headless:true,args:['--allow-file-access-from-files']});
 const page=await browser.newPage();
 await page.setViewport({width:1920,height:1080});
 const errors=[],external=[];
 page.on('pageerror',e=>errors.push(e.message));
 await page.setRequestInterception(true);
 page.on('request',req=>{if(/^https?:/.test(req.url())){external.push(req.url());req.abort();}else req.continue();});
 const samples=[];
 try{
  // Deliberately reload before backward seeks; the actual export bridge is monotonic.
  for(const s of [0,.17,1.31,2.73,4.19,5.91,6,4.61,.37,5.57]){
   await page.goto(pathToFileURL(path.join(root,'index.html')).href,{waitUntil:'load'});
   await page.evaluate(s=>window.__timelines.scene.seek(s),s);
   samples.push(await page.evaluate(s=>{
    const circle=id=>{const el=document.getElementById(id);if(!el)return null;const r=el.getBoundingClientRect(),style=getComputedStyle(el);
      return {cx:Number(el.getAttribute('cx')),cy:Number(el.getAttribute('cy')),r:Number(el.getAttribute('r')),width:r.width,height:r.height,
       visible:r.width>0&&r.height>0&&Number(style.opacity)>0&&style.visibility!=='hidden'&&style.display!=='none'};};
    const trace=document.getElementById('s1-trace');let length=0;try{length=trace.getTotalLength();}catch{}
    const heading=document.querySelector('[data-manimind-title]'); const hr=heading?.getBoundingClientRect();
    const overflow=[...document.querySelectorAll('#chart text,#chart p,#chart b')].filter(e=>e.getBoundingClientRect().bottom>840.5).map(e=>e.textContent);
    return {s,now:circle('s1-now'),later:circle('s1-later'),point:circle('s1-point'),trace_length:length,
      title:heading?.textContent,title_visible:!!hr&&hr.width>0&&hr.height>0&&Number(getComputedStyle(heading).opacity)>0,caption_overflow:overflow};
   },s));
   if([0,2.73,5.91].includes(s)) await page.screenshot({path:path.join(root,`frame-${s}.png`)});
  }
  const near=(a,b)=>Number.isFinite(a)&&Math.abs(a-b)<=1.5;
  const pointCorrect=samples.every(q=>q.point&&near(q.point.cx,1200+120*Math.sin(2*Math.PI*q.s/6))&&near(q.point.cy,300-120*Math.cos(2*Math.PI*q.s/6)));
  const sampleCorrect=samples.every(q=>q.now&&q.later&&near(q.now.cx,80+50*2*Math.PI*q.s/6)&&near(q.now.cy,300-120*Math.sin(2*Math.PI*q.s/6))&&near(q.later.cx,80+50*(2*Math.PI*q.s/6+Math.PI/2))&&near(q.later.cy,300-120*Math.cos(2*Math.PI*q.s/6)));
  const traceCorrect=samples.every(q=>Math.abs(q.trace_length-120*2*Math.PI*q.s/6)<18);
  const flags={'composer accepts slots':true,'offline deterministic execution':errors.length===0&&external.length===0,
   'sample coordinates':sampleCorrect,'point coordinates':pointCorrect,'trace accumulation':traceCorrect,
   'visible point and title':samples.every(q=>q.point?.visible&&q.now?.visible&&q.later?.visible&&q.title_visible&&q.title==='两个采样值，同一个点'),
   'caption region':samples.every(q=>q.caption_overflow.length===0),
   'time-zero and end states':samples[0].point&&near(samples[0].point.cx,1200)&&near(samples[0].point.cy,180)&&samples[6].point&&near(samples[6].point.cx,1200)&&near(samples[6].point.cy,180)};
  const scores=Object.fromEntries(Object.entries(flags).map(([k,v])=>[k,{passed:!!v,score:v?2:0}]));
  fs.writeFileSync(path.join(root,'probe.json'),JSON.stringify({scores,automated_score:Object.values(scores).reduce((n,s)=>n+s.score,0),samples,errors,external},null,2));
  process.stdout.write(JSON.stringify({automated_score:Object.values(scores).reduce((n,s)=>n+s.score,0),errors,external}));
 } finally {await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1});
