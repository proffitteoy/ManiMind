/**
 * HTML-to-video renderer using puppeteer-core + ffmpeg.
 *
 * Usage:
 *   node scripts/html_to_video.js <html_dir> <output.mp4> [--fps 30] [--width 1280] [--height 720]
 *
 * The HTML file must expose a GSAP timeline at window.__timelines[compositionId].
 * Duration is read from tl.duration(). Frames are captured by seeking the timeline.
 */

const puppeteer = require('puppeteer-core');
const { spawn } = require('child_process');
const path = require('path');
const http = require('http');
const fs = require('fs');
const crypto = require('crypto');
const { performance } = require('perf_hooks');

const CHROME_PATH = process.env.MANIMIND_CHROME_PATH
  || 'C:/Program Files/Google/Chrome/Application/chrome.exe';
const FFMPEG_PATH = process.env.MANIMIND_FFMPEG_PATH || 'D:/ffmpeg/bin/ffmpeg.exe';

function parseArgs() {
  const args = process.argv.slice(2);
  if (args.length < 2) {
    console.error('Usage: node html_to_video.js <html_dir> <output.mp4> [--fps N] [--width N] [--height N]');
    process.exit(1);
  }
  const opts = { htmlDir: args[0], output: args[1], fps: 30, width: 1280, height: 720 };
  for (let i = 2; i < args.length; i += 2) {
    if (args[i] === '--fps') opts.fps = parseInt(args[i + 1], 10);
    if (args[i] === '--width') opts.width = parseInt(args[i + 1], 10);
    if (args[i] === '--height') opts.height = parseInt(args[i + 1], 10);
    if (args[i] === '--sample-fractions') opts.sampleFractions = args[i + 1].split(',').map(Number);
    if (args[i] === '--min-chart-area') opts.minChartArea = Number(args[i + 1]);
  }
  return opts;
}

function startServer(dir) {
  const mimeTypes = {
    '.html': 'text/html', '.js': 'application/javascript',
    '.css': 'text/css', '.json': 'application/json',
    '.png': 'image/png', '.jpg': 'image/jpeg', '.svg': 'image/svg+xml',
    '.ttf': 'font/ttf', '.woff2': 'font/woff2',
  };
  const server = http.createServer((req, res) => {
    if (req.url === '/favicon.ico') { res.writeHead(204); res.end(); return; }
    let filePath = path.join(dir, req.url === '/' ? 'index.html' : req.url);
    const ext = path.extname(filePath).toLowerCase();
    const contentType = mimeTypes[ext] || 'application/octet-stream';
    fs.readFile(filePath, (err, data) => {
      if (err) { res.writeHead(404); res.end(); return; }
      res.writeHead(200, { 'Content-Type': contentType });
      res.end(data);
    });
  });
  return new Promise((resolve, reject) => {
    let attempts = 0;
    const listen = () => server.listen(crypto.randomInt(49152, 65536), '127.0.0.1');
    const onError = error => {
      if (error.code === 'EADDRINUSE' && ++attempts < 16) listen();
      else reject(error);
    };
    server.on('error', onError);
    server.once('listening', () => {
      server.removeListener('error', onError);
      resolve({ server, port: server.address().port });
    });
    // Some Windows hosts allocate port 0 from a low range containing Chromium
    // blocked ports (observed: 1720). Use an explicit safe high range instead.
    listen();
  });
}

function spawnFfmpeg(opts, totalFrames) {
  const outputDir = path.dirname(opts.output);
  if (!fs.existsSync(outputDir)) fs.mkdirSync(outputDir, { recursive: true });

  const ffmpegArgs = [
    '-y',
    '-f', 'image2pipe',
    '-vcodec', 'png',
    '-framerate', String(opts.fps),
    '-filter_threads', String(Number(process.env.MANIMIND_RENDER_THREADS) || 1),
    '-filter_complex_threads', String(Number(process.env.MANIMIND_RENDER_THREADS) || 1),
    '-threads', String(Number(process.env.MANIMIND_RENDER_THREADS) || 1),
    '-i', 'pipe:0',
    '-c:v', 'libx264',
    '-threads', String(Number(process.env.MANIMIND_RENDER_THREADS) || 1),
    '-pix_fmt', 'yuv420p',
    '-preset', 'fast',
    '-crf', '23',
    '-movflags', '+faststart',
    opts.output,
  ];
  const proc = spawn(FFMPEG_PATH, ffmpegArgs, { stdio: ['pipe', 'pipe', 'pipe'] });
  proc.stderrTail = '';
  proc.stderr.on('data', data => { proc.stderrTail = (proc.stderrTail + data.toString()).slice(-4000); });
  return proc;
}

function progress(opts, completed, total, state) {
  const event = {kind: 'task', task: process.env.MANIMIND_RENDER_TASK_ID || opts.output,
    label: opts.sampleFractions ? '关键帧预检' : 'HTML 渲染', state,
    completed, total, unit: '帧'};
  console.log('[manimind-progress] ' + JSON.stringify(event));
}

async function captureFrames(page, opts, errors, report) {
  const timelineInfo = await page.evaluate(() => {
    const keys = Object.keys(window.__timelines || {});
    if (keys.length === 0) return null;
    const tl = window.__timelines[keys[0]];
    return { id: keys[0], duration: tl.duration() };
  });

  if (!timelineInfo) {
    throw new Error('No GSAP timeline found at window.__timelines');
  }

  const duration = timelineInfo.duration;
  if (!Number.isFinite(duration) || duration <= 0) throw new Error('Invalid timeline duration');
  const frameTimes = opts.sampleFractions
    ? opts.sampleFractions.map(f => duration * f)
    // Floating-point multiplication can round an integral frame count upward
    // (16.1 * 30 = 483.00000000000006). Exclude only times at the endpoint.
    : Array.from({length: Math.ceil(duration * opts.fps)}, (_, i) => i / opts.fps)
      .filter(time => time < duration);
  const totalFrames = frameTimes.length;
  if (!totalFrames || frameTimes.some(t => !Number.isFinite(t) || t < 0 || t >= duration)) {
    throw new Error('Invalid sample frame range');
  }
  console.error(`Timeline "${timelineInfo.id}": ${duration.toFixed(2)}s, ${totalFrames} frames @ ${opts.fps}fps`);

  const ffmpeg = spawnFfmpeg(opts, totalFrames);
  let pipeError;
  ffmpeg.stdin.on('error', error => { pipeError = error; });
  const timing = {seek_seconds: 0, screenshot_seconds: 0, pipe_seconds: 0, encode_finish_seconds: 0};
  const started = performance.now();
  const completed = new Promise((resolve, reject) => {
    ffmpeg.on('error', reject);
    ffmpeg.on('close', code => code === 0 ? resolve() : reject(Object.assign(
      new Error(`ffmpeg exited with code ${code}: ${ffmpeg.stderrTail}`), {stage: 'encoding'})));
  });
  // Keep a rejection handler attached while screenshots are still being made.
  completed.catch(() => {});
  progress(opts, 0, totalFrames, 'started');
  try {
  for (let i = 0; i < totalFrames; i++) {
    if (errors.length) throw new Error(`Browser QA failed: ${errors.join('; ')}`);
    const time = frameTimes[i];
    let tick = performance.now();
    await page.evaluate((t) => {
      const keys = Object.keys(window.__timelines);
      const tl = window.__timelines[keys[0]];
      tl.seek(t, false);
    }, time);
    timing.seek_seconds += (performance.now() - tick) / 1000;

    {
      const layout = await page.evaluate(() => {
        const shotRoot = document.querySelector('#shot-content');
        const root = shotRoot || document.querySelector('svg[data-manimind-layout]');
        if (!root) return null;
        const heading = root.querySelector('[data-manimind-title]');
        function visible(node) {
          for (let el=node; el; el=el.parentElement) {
            const style=getComputedStyle(el);
            if (style.display==='none' || style.visibility==='hidden' || Number(style.opacity)===0) return false;
          }
          return true;
        }
        const title = heading && visible(heading) && heading.getBoundingClientRect().width>0
          ? heading.textContent.trim() : '';
        const texts=[], visibility=[];
        const stage=shotRoot ? document.querySelector('#stage') || root : root;
        const stageRect=stage.getBoundingClientRect();
        function selector(el) {
          const parts=[];
          for (; el; el=el.parentElement) {
            if (el.id) { parts.unshift('#'+CSS.escape(el.id)); break; }
            const siblings=el.parentElement ? [...el.parentElement.children].filter(p=>p.tagName===el.tagName) : [el];
            parts.unshift(el.tagName.toLowerCase()+':nth-of-type('+(siblings.indexOf(el)+1)+')');
          }
          return parts.join(' > ');
        }
        function bbox(rect) {
          return Object.fromEntries(['left','top','right','bottom'].map(key=>[key,Math.round(rect[key]*100)/100]));
        }
        let scanned=0, truncated=false;
        {
          const walker=document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
          let node;
          while ((node=walker.nextNode())) {
            if (!node.textContent.trim() || !visible(node.parentElement)) continue;
            if (scanned++ >= 180) { truncated=true; break; }
            const range=document.createRange(); range.selectNodeContents(node);
            for (const rect of range.getClientRects()) {
              if (rect.width<=2 || rect.height<=2) continue;
              const group=node.parentElement.closest('[data-manimind-overlap-group]');
              const item={text:node.textContent.trim(),selector:selector(node.parentElement),bbox:bbox(rect),node:scanned,
                group:group && group!==root && group.id!=='chart' ? group.dataset.manimindOverlapGroup : ''};
              texts.push(item);
              const clipped={left:Math.max(0,stageRect.left),top:Math.max(0,stageRect.top),
                right:Math.min(innerWidth,stageRect.right),bottom:Math.min(innerHeight,stageRect.bottom)};
              for (let el=node.parentElement; el; el=el.parentElement) {
                const style=getComputedStyle(el), bounds=el.getBoundingClientRect();
                if (/hidden|clip|scroll|auto/.test(style.overflowX)) {
                  clipped.left=Math.max(clipped.left,bounds.left); clipped.right=Math.min(clipped.right,bounds.right);
                }
                if (/hidden|clip|scroll|auto/.test(style.overflowY)) {
                  clipped.top=Math.max(clipped.top,bounds.top); clipped.bottom=Math.min(clipped.bottom,bounds.bottom);
                }
                if (el===stage) break;
              }
              const captionTop=Number(root.dataset.manimindCaptionTop);
              const captionBoundary=stageRect.top+captionTop/(stage.clientHeight || stageRect.height)*stageRect.height;
              if (root.hasAttribute('data-manimind-caption-top') && Number.isFinite(captionTop)) {
                clipped.bottom=Math.min(clipped.bottom,captionBoundary);
              }
              const fraction=Math.max(0,Math.min(rect.right,clipped.right)-Math.max(rect.left,clipped.left))
                *Math.max(0,Math.min(rect.bottom,clipped.bottom)-Math.max(rect.top,clipped.top))/(rect.width*rect.height);
              if (fraction<.98) visibility.push({text:item.text,selector:item.selector,bbox:item.bbox,
                visible_fraction:fraction,reason:rect.bottom>captionBoundary && root.hasAttribute('data-manimind-caption-top')
                  ? 'caption_reserved_area' : 'outside_stage_or_clipped'});
              // Detect fully hidden text under a separate opaque DOM panel.
              // Ancestor backgrounds belong behind their own text. Hit testing
              // does not certify canvas, pointer-events:none masks or arbitrary shapes.
              function covered(x,y) {
                for (const hit of document.elementsFromPoint(x,y)) {
                  if (hit===node.parentElement || node.parentElement.contains(hit)) return false;
                  for (let el=hit;el && !el.contains(node.parentElement);el=el.parentElement) {
                    const style=getComputedStyle(el), color=style.backgroundColor;
                    const rgba=color.match(/^rgba?\(([^)]+)\)$/);
                    const channels=rgba ? rgba[1].split(',').map(Number) : [];
                    const solid=channels.length===3 || channels.length===4 && channels[3]>=.98;
                    const gradient=/gradient\(/.test(style.backgroundImage) &&
                      !/transparent|rgba\([^)]*,\s*0(?:\.\d+)?\)/.test(style.backgroundImage);
                    let opacity=1;
                    for(let ancestor=el;ancestor;ancestor=ancestor.parentElement) opacity*=Number(getComputedStyle(ancestor).opacity);
                    if (opacity>=.98 && (solid || gradient)) return true;
                  }
                }
                return false;
              }
              if (fraction>=.98 && [.15,.325,.5,.675,.85].every(f=>covered(rect.left+rect.width*f,rect.top+rect.height*.5))) {
                visibility.push({text:item.text,selector:item.selector,bbox:item.bbox,
                  visible_fraction:0,reason:'opaque_panel_occlusion'});
              }
            }
          }
        }
        const overlaps=[], intentional=[];
        let overlapTruncated=false;
        for (let a=0;a<texts.length;a++) for(let b=a+1;b<texts.length;b++) {
          const p=texts[a],q=texts[b];
          if(p.node===q.node) continue;
          const r=p.bbox,s=q.bbox;
          const area=Math.max(0,Math.min(r.right,s.right)-Math.max(r.left,s.left))
            * Math.max(0,Math.min(r.bottom,s.bottom)-Math.max(r.top,s.top));
          const smaller=Math.min((r.right-r.left)*(r.bottom-r.top),(s.right-s.left)*(s.bottom-s.top));
          if(area>smaller*.12) {
            const pair={a:p.text,b:q.text,a_selector:p.selector,b_selector:q.selector,
              a_bbox:r,b_bbox:s,overlap_fraction:area/smaller};
            if(p.group && p.group===q.group) intentional.push({...pair,group:p.group});
            else if(overlaps.length<20) overlaps.push(pair);
            else overlapTruncated=true;
          }
        }
        return {title, title_present:Boolean(title) || !shotRoot, text_overlap_warnings:overlaps,
                text_visibility_warnings:visibility, intentional_text_overlaps:intentional,
                text_nodes_scanned:Math.min(scanned,180), scan_truncated:truncated || overlapTruncated,
                authority:'local geometry diagnostics; user decides visual content'};
      });
      if (layout) {
        // Keep frame coverage while compressing continuous identical warning states.
        // Boxes describe the first frame of each interval, not every intervening position.
        const signature=JSON.stringify([layout.title,layout.scan_truncated,
          layout.text_overlap_warnings.map(p=>[p.a_selector,p.b_selector,p.a,p.b,p.overlap_fraction>.25]),
          layout.text_visibility_warnings.map(p=>[p.selector,p.text,p.reason]),
          layout.intentional_text_overlaps.map(p=>[p.a_selector,p.b_selector,p.group])]);
        const rows=(report.layout_samples ||= []), previous=rows[rows.length-1];
        if (previous && previous.state_signature===signature) {
          previous.end_seconds=time; previous.frames_scanned++;
        } else rows.push({time_seconds:time,end_seconds:time,frames_scanned:1,...layout,state_signature:signature});
        // Retain the existing canonical-heading check points; motion diagnostics stay advisory.
        if (!layout.title_present && (opts.sampleFractions || [.02,.5,.75,.96].some(f=>i===Math.round((totalFrames-1)*f)))) {
          errors.push('canonical_heading_not_visible');
        }
      }
    }

    tick = performance.now();
    const screenshot = await page.screenshot({ type: 'png', omitBackground: false, optimizeForSpeed: true });
    timing.screenshot_seconds += (performance.now() - tick) / 1000;

    tick = performance.now();
    if (pipeError) throw Object.assign(pipeError, {stage: 'encoding'});
    const canWrite = ffmpeg.stdin.write(screenshot);
    if (!canWrite) {
      await Promise.race([new Promise((resolve, reject) => {
        const drained = () => { ffmpeg.stdin.off('error', reject); resolve(); };
        ffmpeg.stdin.once('drain', drained);
        ffmpeg.stdin.once('error', reject);
      }), completed.then(() => { throw new Error('ffmpeg closed before all frames were written'); })]);
    }
    timing.pipe_seconds += (performance.now() - tick) / 1000;

    if ((i + 1) % opts.fps === 0) {
      console.error(`  frame ${i + 1}/${totalFrames}`);
      progress(opts, i + 1, totalFrames, 'progress');
    }
  }

  ffmpeg.stdin.end();
  const finishing = performance.now();
  await completed;
  timing.encode_finish_seconds = (performance.now() - finishing) / 1000;
  if (errors.length) throw new Error(`Browser QA failed: ${errors.join('; ')}`);
  } catch (error) {
    ffmpeg.stdin.destroy();
    ffmpeg.kill();
    throw error;
  }

  console.error(`Output: ${opts.output}`);
  for (const row of report.layout_samples || []) delete row.state_signature;
  report.layout_scope={policy_version:1,frames_scanned:totalFrames,scope:opts.sampleFractions ? 'preflight_stills_only' : 'every_exported_frame',
    instrumentation_kind:'html_svg',instrumentation_sha256:crypto.createHash('sha256').update(fs.readFileSync(__filename)).digest('hex'),
    limitations:'DOM text rectangles only; does not certify canvas, arbitrary shape occlusion, meaning or mathematical accuracy'};
  progress(opts, totalFrames, totalFrames, 'completed');
  return {total_frames: totalFrames, source_duration_seconds: duration,
    fps: opts.fps, width: opts.width, height: opts.height,
    timing: {...timing, total_seconds: (performance.now() - started) / 1000},
    ...(opts.sampleFractions ? {sample_times: frameTimes, scope: 'preflight_stills_only'} : {scope: 'complete_video'})};
}

async function main() {
  const opts = parseArgs();
  fs.mkdirSync(path.dirname(opts.output), {recursive: true});

  if (!fs.existsSync(path.join(opts.htmlDir, 'index.html'))) {
    console.error(`Error: ${opts.htmlDir}/index.html not found`);
    process.exit(1);
  }

  const { server, port } = await startServer(opts.htmlDir);
  const url = `http://127.0.0.1:${port}/`;

  let browser;
  const report = { errors: [], source_sha256: crypto.createHash('sha256').update(
    fs.readFileSync(path.join(opts.htmlDir, 'index.html'))).digest('hex') };
  try {
    report.stage = 'browser_launch';
    browser = await puppeteer.launch({
      executablePath: CHROME_PATH,
      headless: 'new',
      args: [
        '--no-sandbox',
        '--disable-setuid-sandbox',
        ...(process.env.MANIMIND_CHROME_GPU === 'off' ? ['--disable-gpu'] : []),
        `--window-size=${opts.width},${opts.height}`,
      ],
    });

    const page = await browser.newPage();
    report.browser_version = await browser.version();
    page.on('pageerror', error => report.errors.push(`pageerror: ${error.message}`));
    page.on('console', message => { if (message.type() === 'error') report.errors.push(`console: ${message.text()}`); });
    page.on('requestfailed', request => report.errors.push(`request: ${request.url()}`));
    await page.setViewport({ width: opts.width, height: opts.height });
    report.stage = 'browser_load';
    await page.goto(url, { waitUntil: 'networkidle0', timeout: 30000 });

    // Wait for GSAP to load and timeline to register
    await page.waitForFunction(
      () => window.__timelines && Object.keys(window.__timelines).length > 0,
      { timeout: 10000 }
    );
    // Resolve local font faces before capturing; network-idle alone can leave
    // unused faces unloaded and silently substitute a different title font.
    report.stage = 'fonts';
    report.fonts = await page.evaluate(async () => {
      const local = [...document.fonts];
      await Promise.all(local.map(face => face.load()));
      await document.fonts.ready;
      return local.map(face => ({ family: face.family, status: face.status }));
    });

    report.chart_area_fraction = await page.evaluate(() => {
      const chart = document.querySelector('#chart'), stage = document.querySelector('#stage');
      if (!chart || !stage) return 0;
      const a = chart.getBoundingClientRect(), b = stage.getBoundingClientRect();
      const width = Math.max(0, Math.min(a.right,b.right)-Math.max(a.left,b.left));
      const height = Math.max(0, Math.min(a.bottom,b.bottom)-Math.max(a.top,b.top));
      return width*height/(b.width*b.height);
    });
    report.stage = 'preflight';
    report.minimum_chart_area_fraction = opts.minChartArea || 0;
    if (report.errors.length || (opts.minChartArea && report.chart_area_fraction < opts.minChartArea)) {
      throw new Error(`Browser preflight failed: chart area ${report.chart_area_fraction}; ${report.errors.join('; ')}`);
    }
    report.stage = 'frame_export';
    Object.assign(report, await captureFrames(page, opts, report.errors, report));
    report.stage = 'complete';
    console.log(JSON.stringify({ success: true, output: opts.output }));
  } catch (err) {
    console.error(`Capture failed: ${err.message}`);
    report.errors.push(err.message);
    report.failed_stage = err.stage || report.stage;
    console.log(JSON.stringify({ success: false, error: err.message }));
    process.exitCode = 1;
  } finally {
    if (browser) await browser.close();
    server.close();
    fs.writeFileSync(opts.output.replace(/\.mp4$/i, '.render.json'), JSON.stringify(report, null, 2));
  }
}

main();
