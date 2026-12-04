// Exercise the renderer's real non-blocking DOM diagnostic on known counterexamples.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const os = require('node:os');
const {spawnSync} = require('node:child_process');
const puppeteer = require('puppeteer-core');

(async () => {
  const renderer = fs.readFileSync(path.join(__dirname, 'html_to_video.js'), 'utf8').replaceAll('\r\n', '\n');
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
    } finally {
      const target = path.resolve(scratch), allowed = path.resolve(os.tmpdir())+path.sep;
      assert(target.startsWith(allowed) && path.basename(target).startsWith('manimind-layout-check-'));
      fs.rmSync(target,{recursive:true,force:true});
    }
    process.stdout.write('HTML layout diagnostics: overlap, separation, hidden text and non-blocking export passed\n');
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode=1; });
