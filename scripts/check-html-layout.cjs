// Exercise real DOM evidence; the production worker applies the layout gate.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const os = require('node:os');
const {spawnSync} = require('node:child_process');
const puppeteer = require('puppeteer-core');

(async () => {
  const renderer = fs.readFileSync(path.join(__dirname, 'html_to_video.js'), 'utf8').replaceAll('\r\n', '\n');
  const frameRange = renderer.match(/  const duration = timelineInfo\.duration;[\s\S]*?(?=  console\.error\(`Timeline)/);
  assert(frameRange, 'renderer frame sampling must remain testable');
  function frameTimes(duration, fps, sampleFractions) {
    return vm.runInNewContext(`(() => {${frameRange[0]} return frameTimes;})()`,
      {timelineInfo:{duration}, opts:{fps,sampleFractions}});
  }
  const boundary = frameTimes(16.1,30);
  assert.equal(boundary.length,483,'16.1 seconds at 30 fps must not include its endpoint');
  assert.equal(boundary[0],0);
  assert.equal(boundary.at(-1),482/30);
  assert(boundary.every(time=>time>=0 && time<16.1));
  assert.equal(frameTimes(1.01,30).length,31,'a real partial last frame must be retained');
  assert.equal(frameTimes(.01,30).length,1,'sub-frame durations still need the first frame');
  const samples=frameTimes(16.1,30,[.02,.5,.75,.96]);
  assert.equal(samples.length,4);
  assert(samples.every((time,index)=>Math.abs(time-[.322,8.05,12.075,15.456][index])<1e-12));
  assert.throws(()=>frameTimes(16.1,30,[1]),/Invalid sample frame range/,
    'an explicit sample at the excluded endpoint must still fail');
  const match = renderer.match(/const layout = await page\.evaluate\((\(\) => \{[\s\S]*?\n      \})\);\s*\n      if \(layout\)/);
  assert(match, 'renderer DOM diagnostic must remain testable');
  const inspect = vm.runInNewContext(`(${match[1]})`);
  const executablePath = [process.env.MANIMIND_CHROME_PATH,
    'C:/Program Files/Google/Chrome/Application/chrome.exe',
    '/usr/bin/google-chrome', '/usr/bin/chromium', '/usr/bin/chromium-browser']
    .find(candidate => candidate && fs.existsSync(candidate));
  assert(executablePath, 'Chrome/Chromium is required for HTML diagnostic regression checks');
  const browser = await puppeteer.launch({executablePath, headless:true, pipe:true,
    args:process.platform === 'linux' ? ['--no-sandbox'] : []});
  try {
    const page = await browser.newPage();
    await page.setViewport({width:800,height:600});
    // Export defaults must not overwrite the worker's chart coordinate space.
    const bridge = fs.readFileSync(path.join(__dirname,
      '../resources/skills/html-animation/export-bridge.js'), 'utf8');
    const defaults = bridge.match(/exportStyle.textContent=`([\s\S]*?)`;/)[1]
      .replace(/\$\{[^}]*\}/g, '24');
    await page.setContent('<style>#shot-content{position:absolute;inset:0}' +
      '#shot-content #chart{position:absolute;inset:0;overflow:hidden}</style>' +
      '<div id="shot-content"><div id="chart"></div></div><style>' + defaults + '</style>');
    assert.deepEqual(await page.$eval('#chart', el => {
      const r=el.getBoundingClientRect();return [r.x,r.y,r.width,r.height];
    }), [0,0,800,600], 'full-canvas charts must not gain a second offset or clipping box');
    await page.addStyleTag({content:'#shot-content #chart{inset:auto;left:120px;top:90px;width:300px;height:200px}'});
    assert.deepEqual(await page.$eval('#chart', el => {
      const r=el.getBoundingClientRect();return [r.x,r.y,r.width,r.height];
    }), [120,90,300,200], 'explicit worker geometry must retain ownership');
    function fixtureHtml(secondY, hidden=false) {
      return `<style>body{margin:0}#stage{width:800px;height:600px}
        #shot-content{position:relative;width:800px;height:600px}text{font:40px Arial}</style>
        <div id="stage"><div id="shot-content"><b data-manimind-title>已确认标题</b>
        <svg width="800" height="400"><text id="formula" x="100" y="100">f(u) = sin(u)</text>
        <text id="phase" x="100" y="${secondY}" ${hidden?'style="opacity:0"':''}>tau = pi/2</text></svg>
        </div></div>`;
    }
    async function fixture(secondY, hidden=false) {
      await page.setContent(fixtureHtml(secondY,hidden));
      return page.evaluate(inspect);
    }
    const overlap = await fixture(100);
    assert(overlap.text_overlap_warnings.some(pair =>
      [pair.a_selector,pair.b_selector].includes('#formula') &&
      [pair.a_selector,pair.b_selector].includes('#phase')),
      'coincident formula and phase labels must produce a geometric warning');
    assert((await fixture(190)).text_overlap_warnings.length === 0,
      'separate labels must not produce an overlap warning');
    assert((await fixture(100,true)).text_overlap_warnings.length === 0,
      'hidden label must not produce a visible overlap warning');
    assert(overlap.title_present);
    await page.setContent(fixtureHtml(190));
    await page.evaluate(()=>{
      const root=document.querySelector('#shot-content');root.dataset.manimindCaptionTop='500';
      const label=document.createElement('div');label.id='worker-caption';label.textContent='duplicate narration';
      label.style.cssText='position:absolute;top:520px;font:40px Arial';root.append(label);
    });
    const caption=await page.evaluate(inspect);
    assert(caption.text_visibility_warnings.some(p=>p.selector==='#worker-caption' && p.reason==='caption_reserved_area'));
    await page.setContent(fixtureHtml(100));
    await page.evaluate(()=>{
      const g=document.createElementNS('http://www.w3.org/2000/svg','g');
      g.dataset.manimindOverlapGroup='layered typography';document.querySelector('svg').append(g);
      g.append(document.querySelector('#formula'),document.querySelector('#phase'));
    });
    const intentional=await page.evaluate(inspect);
    assert.equal(intentional.text_overlap_warnings.length,0);
    assert(intentional.intentional_text_overlaps.some(p=>p.group==='layered typography'));
    await page.setContent('<svg data-manimind-layout="svg" width="800" height="600">'+
      '<text x="80" y="100">one label</text><text x="80" y="100">another label</text></svg>');
    const svg=await page.evaluate(inspect);
    assert(svg.title_present && svg.text_overlap_warnings.length>0,'standalone SVG must receive the same text diagnostics');
    await page.setContent(fixtureHtml(190));
    await page.evaluate(()=>{
      const panel=document.createElement('div');panel.style.cssText='position:absolute;left:50px;top:30px;width:500px;height:90px;background:#fff;z-index:5';
      document.querySelector('#shot-content').append(panel);
    });
    assert((await page.evaluate(inspect)).text_visibility_warnings.some(p=>p.selector==='#formula' && p.reason==='opaque_panel_occlusion'),
      'a separately painted opaque panel must not silently hide a label');
    const ffmpeg = [process.env.MANIMIND_FFMPEG_PATH,'D:/ffmpeg/bin/ffmpeg.exe','/usr/bin/ffmpeg']
      .find(candidate => candidate && fs.existsSync(candidate));
    assert(ffmpeg,'FFmpeg is required to prove overlap remains non-blocking');
    const scratch = fs.mkdtempSync(path.join(os.tmpdir(),'manimind-layout-check-'));
    try {
      fs.writeFileSync(path.join(scratch,'index.html'),fixtureHtml(100)+
        '<script>window.__timelines={scene:{duration:()=>0.1,seek(seconds){}}};</script>');
      const output = path.join(scratch,'overlap.mp4');
      const result = spawnSync(process.execPath,[path.join(__dirname,'html_to_video.js'),scratch,output,
        '--fps','1','--width','800','--height','600'],{encoding:'utf8',timeout:60000,
        env:{...process.env,MANIMIND_CHROME_PATH:executablePath,MANIMIND_FFMPEG_PATH:ffmpeg}});
      assert.equal(result.status,0,`overlap must not veto export: ${result.stdout}\n${result.stderr}`);
      const report = JSON.parse(fs.readFileSync(path.join(scratch,'overlap.render.json'),'utf8'));
      assert.equal(report.stage,'complete');
      assert(report.layout_samples.some(row=>row.text_overlap_warnings.length>0));
      assert(fs.statSync(output).size>0);
      fs.writeFileSync(path.join(scratch,'index.html'),
        '<style>body{margin:0}#shot-content{position:relative;width:800px;height:600px}' +
        'span{position:absolute;left:100px;top:100px;font:40px Arial}</style>' +
        '<div id="shot-content"><b data-manimind-title>Moving labels</b>' +
        '<span id="first">label</span><span id="second">label</span></div>' +
        '<script>window.__timelines={scene:{duration:()=>1,seek(seconds){' +
        'document.querySelector("#second").style.left=(100+document.querySelector("#first").getBoundingClientRect().width*.82*Math.max(0,1-seconds/.4))+"px";' +
        '}}};</script>');
      const moving=spawnSync(process.execPath,[path.join(__dirname,'html_to_video.js'),scratch,output,
        '--fps','10','--width','800','--height','600'],{encoding:'utf8',timeout:60000,
        env:{...process.env,MANIMIND_CHROME_PATH:executablePath,MANIMIND_FFMPEG_PATH:ffmpeg}});
      assert.equal(moving.status,0,`moving labels must export diagnostics: ${moving.stdout}\n${moving.stderr}`);
      const movement=JSON.parse(fs.readFileSync(path.join(scratch,'overlap.render.json'),'utf8'));
      assert(movement.layout_samples.some(row=>row.text_overlap_warnings.some(p=>p.overlap_fraction>.12 && p.overlap_fraction<=.25)));
      assert(movement.layout_samples.some(row=>row.text_overlap_warnings.some(p=>p.overlap_fraction>.25)),
        'compression must preserve escalation from minor to severe overlap');
    } finally {
      const target = path.resolve(scratch), allowed = path.resolve(os.tmpdir())+path.sep;
      assert(target.startsWith(allowed) && path.basename(target).startsWith('manimind-layout-check-'));
      fs.rmSync(target,{recursive:true,force:true});
    }
    process.stdout.write('HTML layout diagnostics: overlap, separation, hidden text and non-blocking export passed\n');
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode=1; });
