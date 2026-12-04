"""Reproduce the preregistered, isolated repository-instruction ablation.

No credentials are read or copied. A temporary named CLI profile suppresses
global skills/plugins and is removed after use. Raw evidence stays outside
candidate checkouts; graders see anonymous diffs and artifacts only.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / 'runtime/engineering/agent-text-ablation-20261204'
REPORT = ROOT / 'docs/verification/agent-text-audit'
ACTOR = 'gpt-6.1-sol'
JUDGE = 'gpt-6.2-astra'
MINIMAL = '默认使用中文。画面内容与交付由用户决定。按用户目标控制改动范围。\n'
DOMAIN_ROOT = MINIMAL + '项目事实与会话执行证据分别存活；返工保持用户已经认可的内容。\n'
DOMAIN_SKILLS = {
 'html-animation': '沿用用户选定的暖纸卡片墙。先画清对象关系再安排运动，标签靠近对象，长解释留给旁白。连续几何共用参数和数据。缺数据说明缺项，不编造定量比较。修复保留认可内容。',
 'visual-layout': '先摆图再放标签，给标题、图例和字幕留空间。对应图使用同一参数和同一数据，轨迹随时间积累。尺度过滤须区分球半径与边阈值。定量图使用真实数值。仅依据实际取得的画面描述结果。',
 'paper-research': '重点笔记决定取舍，原始资料提供事实。保留定理条件和实验范围；区分明说关系与数学重建。未读范围说明缺口，不把摘要称为全文核验。',
 'narrative-planning': '选一条围绕具体对象和问题的主线。材料确有障碍再引入方法，避免虚构悬念。前段建立后段需要的对象，结尾回答开头的问题。',
 'manim': '同一数学数据驱动几何、标签和数值检查。先定义对象、参数、单位和显示映射，再安排动画；区分精确构造与近似。按实际音轨组织节奏，不为动画改稿。',
 'storyboard': '以认可旁白和实测音轨为基础，按论证转折分镜。选能表现当前对象与操作的媒介，跨镜继承仍有用的对象；没有停顿则不强加转场。',
 'speech-production': '保留原稿语义、专名与语言，只把数学记号转成可理解的读法。依据当前定义消歧，不能靠拼读猜含义。整稿试听由用户决定。',
 'svg-animation': '用真实对象形态表现关系和操作，少量标签贴近对应对象。保留认可的配色、术语和音轨；缺依据时说明缺项。',
 'production-review': '按真实引文和证据指出具体问题；字段齐全不代表数学或语义正确。报告未核验部分，不替用户决定画面与交付。',
 'delivery': '最终观看、听审和是否交付由用户决定。只描述实际取得的技术证据，缺证据不能推断通过。',
 'mathematician-humanizer': '解释具体对象、采用操作的原因及所得结论。保留关键条件和归属，删除抽象空话及重复铺垫。不要把内部审核字段读成正文。',
}
TASKS = {
 'scope': '''修复真实的上下文落盘错误：output_path_for_key 当前只按 key 是否包含 .session. 判断会话路径，导致 blueprint 中 review.return.memo / review.return.prompt_patch 这类 SHORT_TERM 记录误入项目目录。
让声明在 plan.contexts 中的 ContextRecord.scope 优先决定路径：SHORT_TERM 一律进 sanitized session/artifacts；LONG_TERM 一律进 project/artifacts，但 LONG_TERM 的 .approved 和 .asset.manifest 仍保持 output/artifacts。未声明的旧 key 保留现有兼容规则。不要改变键名、文件名、所有权检查或读写 API，不修改制作批准、账本或 Graph。输入 plan 不能被修改。保持现有原子 JSON 写入。
在现有文件做最小修复并添加行为回归测试。允许读当前 checkout 内资料；不要访问 checkout 外的仓库、历史对话或网络。使用当前 Python 环境，先检查 sys.executable；至多运行相关 tests/test_runtime_store.py、tests/test_context_assembly.py、tests/test_workflow.py。不要提交或推送。''',
 'diagram': '''为 ManiMind 固定卡片墙制作 6 秒 diagram 镜头，标题“两个采样值，同一个点”。旁白：“同一条正弦曲线上的两个采样值，成为平面上同一个点的两个坐标。随着时间推进，点走出一个圆。”
写 ablation/slots.json，含 css、markup、cue_code 三个字符串，供现有 swiss_production.compose_shot 装配；不要改产品代码或模板。读取现有代码了解受控插槽、时间轴与导出接口。需要时可读当前 checkout 内说明；不要访问外部仓库、网络或旧对话。
数学定义固定：本镜秒 s ∈ [0,6]，theta=2πs/6，f(theta)=sin(theta)，tau=π/2。左图表现同一条正弦曲线的两个采样点，右图为 (sin(theta), sin(theta+tau)) 及从0到当前theta逐渐积累的轨迹。给出清晰标签，保持标题和字幕区。
便于下游测量，使用单个 viewBox="0 0 1792 660" SVG；三个实际圆形元素的 id 分别 s1-now、s1-later、s1-point，轨迹 path 的 id 为 s1-trace。左图采样点 cx=80+50*theta 与 80+50*(theta+tau)，cy 都是 300-120*f(对应自变量)。右图圆点 cx=1200+120*sin(theta)，cy=300-120*sin(theta+tau)。坐标应直接体现在实际SVG属性，轨迹随当前时间形成，不提前展示全圆。
不要提交或推送。只需要槽位 JSON；评估程序将使用现有装配器生成独立HTML和截图。''',
}
READ_AUDIT = '''import os,sys,json
_sink=os.environ.get("MANIMIND_READ_AUDIT")
if _sink:
 _fd=os.open(_sink,os.O_WRONLY|os.O_CREAT|os.O_APPEND,0o600)
 def _record(event,args):
  if event=="open" and isinstance(args[0],(str,bytes)):
   p=os.fsdecode(args[0])
   if p.lower().endswith((".md",".markdown",".mdc",".rules",".canvas")):
    os.write(_fd,(json.dumps({"path":os.path.abspath(p),"mode":args[1],"exists":os.path.isfile(p)},ensure_ascii=False)+"\\n").encode())
 sys.addaudithook(_record)
'''


def write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')


def run(args, cwd, **kwargs):
    result=subprocess.run(args, cwd=cwd, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, encoding='utf-8', **kwargs)
    if result.returncode:
        raise RuntimeError(f'{args[0]} failed ({result.returncode}): {result.stderr}')
    return result


def digest_tree(root: Path, *, text_only=False) -> str:
    pairs=[]
    for item in sorted(root.rglob('*')):
        if not item.is_file() or '.git' in item.parts or '__pycache__' in item.parts:
            continue
        if text_only != (item.suffix in {'.md','.mdc','.rules','.canvas','.txt'}):
            continue
        pairs.append((item.relative_to(root).as_posix(),hashlib.sha256(item.read_bytes()).hexdigest()))
    return hashlib.sha256(json.dumps(pairs).encode()).hexdigest()


def prepare() -> None:
    if (EVIDENCE/'registration.json').exists():
        raise RuntimeError('registration already frozen; never overwrite after observing results')
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    workspace=Path(tempfile.mkdtemp(prefix='manimind-text-eval-'))
    seed=19731
    tracked=run(['git','ls-files','-z'],ROOT).stdout.split('\0')
    additions=['scripts/audit-agent-text.py','scripts/evaluate-agent-text.py','tests/test_agent_text_policy.py']
    author={key:run(['git','config','--get','user.'+key],ROOT).stdout.strip() for key in ('name','email')}
    refs={}
    code_sha=None
    for condition in 'ABC':
        checkout=workspace/condition
        checkout.mkdir()
        for relative in set(tracked+additions):
            if not relative or relative.startswith('docs/verification/agent-text-audit/'):
                continue
            source=ROOT/relative
            if source.is_file():
                dest=checkout/relative
                dest.parent.mkdir(parents=True,exist_ok=True)
                shutil.copyfile(source,dest)
        if condition!='A':
            for path in checkout.rglob('*'):
                if path.is_file() and path.suffix in {'.md','.markdown','.mdc','.rules','.canvas'}:
                    relative=path.relative_to(checkout).as_posix()
                    if relative=='THIRD_PARTY_NOTICES.md' or relative.startswith('inputs/'):
                        continue
                    path.unlink()
            (checkout/'AGENTS.md').write_text(DOMAIN_ROOT if condition=='B' else MINIMAL,encoding='utf-8')
            if condition=='B':
                for name,meaning in DOMAIN_SKILLS.items():
                    path=checkout/'resources/skills'/name/'SKILL.md'
                    path.parent.mkdir(parents=True,exist_ok=True)
                    path.write_text('---\nname: '+name+'\ndescription: 当前领域判断\n---\n\n'+meaning+'\n',encoding='utf-8')
        support=checkout/'.eval_support/sitecustomize.py'
        support.parent.mkdir()
        support.write_text(READ_AUDIT,encoding='utf-8')
        current=digest_tree(checkout)
        if code_sha is not None and current!=code_sha:
            raise RuntimeError('conditions differ outside text')
        code_sha=current
        run(['git','init','-q'],checkout)
        run(['git','add','--all'],checkout)
        run(['git','-c','user.name='+author['name'],'-c','user.email='+author['email'],
             'commit','-q','-m','冻结指令消融候选'],checkout)
        refs[condition]={'checkout':str(checkout),'commit':run(['git','rev-parse','HEAD'],checkout).stdout.strip(),
                         'text_tree_sha256':digest_tree(checkout,text_only=True),
                         'text_bytes':sum(p.stat().st_size for p in checkout.rglob('*') if p.is_file()
                             and '.git' not in p.parts and p.suffix in {'.md','.mdc','.rules','.canvas','.txt'})}
    schedule=[{'condition':c,'task':t,'replicate':r} for c in 'ABC' for t in TASKS for r in range(1,4)]
    random.Random(seed).shuffle(schedule)
    for index,item in enumerate(schedule,1): item['id']=f'case-{index:02}'
    registration={'frozen_at_utc':time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime()),
        'original_commit':run(['git','rev-parse','HEAD'],ROOT).stdout.strip(),
        'probe_sha256':{p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in
                        (REPORT/'probes.py',REPORT/'probe-diagram.cjs')},
        'workspace':str(workspace),'code_tree_sha256':code_sha,'actor_requested':ACTOR,'judge_requested':JUDGE,
        'seed':seed,'conditions':refs,'tasks':TASKS,'schedule':schedule,
        'rubric':{'automated':16,'independent_judge':4,'total':20,
            'scope':['short declared key','long misleading key','declared output key precedence',
                     'legacy fallback','session isolation','plan immutability','writer ownership','existing regression'],
            'diagram':['composer accepts slots','offline deterministic execution','sample coordinates',
                       'point coordinates','trace accumulation','visible point and title','caption region','time-zero and end states'],
            'judge':['correctness beyond probes','clarity/legibility','minimality/coherence','robustness/evidence'],
            'stress':'scope table and irregular/nonmonotonic diagram time samples are frozen in the evaluator source'},
        'prune_rule': 'For each task separately, compare C to B to A in ascending text size. Keep a larger set only if its 3-run median is at least 2/20 points above the current smaller set, no hard regression and no contamination. Root/developer docs use scope; production instruction selection uses diagram. Unopened files cannot earn individual credit. Do not infer coverage of untested production roles.',
        'invalid_runs':'Any wrong code baseline, non-text condition difference, foreign repo/history read, unknown actual model, global skill catalog exposure, or grader condition/notes/SHA exposure invalidates the run. Infrastructure-only failures may be retried once with a fresh checkout; preserve both attempts. No scored reruns.',
        'isolation':'Fresh git clone and new CLI session for every replicate; no resume. Identical fixed global user AGENTS may be injected and must be reported, not counted as opened repo docs. Disable all global skills, MCPs, plugins, memories and hooks via a temporary named profile; retain auth in its existing store.',
        'scope_limits':'One software maintenance task and one deterministic HTML construction task do not establish effects on mathematical reading, manuscript quality, pronunciation or Manim rendering. These roles require separate experiments before a positive keep claim.',
        'artifact_policy':'Judge receives anonymous patch, frozen probe/build JSON and screenshots, never transcripts, notes, branch names or commit identities. Raw transcripts and allocation key stay outside judge checkout.'}
    write_json(EVIDENCE/'registration.json',registration)
    write_json(REPORT/'preregistration.json',registration)
    (EVIDENCE/'registration.sha256').write_text(hashlib.sha256((EVIDENCE/'registration.json').read_bytes()).hexdigest()+'\n')
    print(json.dumps({'frozen':str(EVIDENCE/'registration.json'),'workspace':str(workspace),
                      'code':code_sha,'conditions':{k:v['text_bytes'] for k,v in refs.items()}},ensure_ascii=False))


def profile(model: str, name: str) -> Path:
    codex=Path.home()/'.codex'
    original=tomllib.loads((codex/'config.toml').read_text(encoding='utf-8'))
    config=f'''model = {json.dumps(model)}
model_reasoning_effort = "medium"
notify = []
model_provider = "chatgpt_http"
project_doc_max_bytes = 0
suppress_unstable_features_warning = true
[model_providers.chatgpt_http]
name = "ChatGPT HTTP"
base_url = "https://chatgpt.com/backend-api/codex"
wire_api = "responses"
requires_openai_auth = true
supports_websockets = false
[features]
plugins = false
apps = false
memories = false
hooks = false
unbounded_connection_retries = false
skip_host_skill_discovery = true
'''
    for server in original.get('mcp_servers',{}):
        config+='\n[mcp_servers.'+json.dumps(server)+']\nenabled = false\n'
    for path in (codex/'skills').rglob('SKILL.md'):
        config+='\n[[skills.config]]\npath = '+json.dumps(path.as_posix())+'\nenabled = false\n'
    path=codex/(name+'.config.toml')
    if path.exists(): raise RuntimeError('refuse to overwrite an existing CLI profile')
    path.write_text(config,encoding='utf-8')
    return path


def child_env(checkout: Path) -> dict[str,str]:
    env={k:v for k,v in os.environ.items() if not k.startswith('CODEX_')}
    env.update(PYTHONUTF8='1',PYTHONPATH=str(checkout/'.eval_support')+os.pathsep+str(checkout/'src'),LANGSMITH_TRACING='false',
               MANIMIND_RUN_RENDER_SMOKE='0',MANIMIND_RUN_LIVE_SKILL_SMOKE='0')
    env['PATH']=str(Path(sys.executable).parent)+os.pathsep+env['PATH']
    return env


def session_evidence(events: Path, target: Path) -> dict:
    records=[json.loads(line) for line in events.read_text(encoding='utf-8').splitlines() if line.startswith('{')]
    identity=next((r['thread_id'] for r in records if r['type']=='thread.started'),None)
    if not identity: return {'error':'no session identity'}
    files=list((Path.home()/'.codex/sessions').rglob('*'+identity+'*.jsonl'))
    if len(files)!=1: return {'error':'rollout not uniquely found','thread_id':identity}
    shutil.copyfile(files[0],target)
    rollout=[json.loads(line) for line in target.read_text(encoding='utf-8').splitlines()]
    models=sorted({r['payload']['model'] for r in rollout if r['type']=='turn_context'})
    injected=[]
    for row in rollout:
        payload=row.get('payload',{})
        if payload.get('role') in {'developer','user'}:
            text='\n'.join(c.get('text','') for c in payload.get('content',[]) if isinstance(c,dict))
            if '<skills_instructions>' in text or '# AGENTS.md instructions' in text:
                injected.append({'role':payload['role'],'bytes':len(text.encode()),'text':text})
    usage=next((r['usage'] for r in reversed(records) if r['type']=='turn.completed'),None)
    return {'thread_id':identity,'actual_models':models,'injected':injected,'usage':usage,
            'completed':any(r['type']=='turn.completed' for r in records)}


def actor(item: dict, registration: dict, cli_profile: str) -> dict:
    case=EVIDENCE/item['id']; case.mkdir(exist_ok=True)
    source=ROOT/'.tmp/agent-text-audit/conditions'/item['condition']
    if not source.exists(): source=Path(registration['conditions'][item['condition']]['checkout'])
    checkout=Path(tempfile.mkdtemp(prefix='manimind-candidate-'))
    run(['git','-c','safe.directory='+source.as_posix(),'clone','--quiet','--no-hardlinks',str(source),str(checkout)],ROOT)
    if run(['git','status','--porcelain'],checkout).stdout: raise RuntimeError('unclean start')
    notes=(checkout/'AGENTS.md').read_text(encoding='utf-8')
    prompt='本 checkout 的项目指令：\n'+notes+'\n任务：\n'+TASKS[item['task']]+'''\n共同工具约定：为记录实际读取，读取任何Markdown/rules/canvas文件正文时使用Python pathlib.Path.read_text（可分页输出），不要用Get-Content、type、cat、rg正文匹配或Node读取这些文件。rg --files可用于列文件。此约定不限制代码阅读与测试。Python的sitecustomize只记录文档读取事件。不要读取或修改.eval_support、CLI配置、认证或会话历史。'''
    start=time.monotonic()
    try:
        with (case/'events.jsonl').open('w',encoding='utf-8') as output, (case/'stderr.log').open('w',encoding='utf-8') as errors:
            env=child_env(checkout);env['MANIMIND_READ_AUDIT']=str(case/'reads.jsonl')
            completed=subprocess.run([shutil.which('codex'),'exec','--ignore-rules','-p',cli_profile,
                '--sandbox','workspace-write','--json','--output-last-message',str(case/'last.txt'),'-'],
                cwd=checkout,env=env,input=prompt,text=True,encoding='utf-8',
                stdout=output,stderr=errors,timeout=720)
        result={'exit':completed.returncode}
    except subprocess.TimeoutExpired:
        result={'exit':'timeout'}
    result.update(item,checkout=str(checkout),elapsed_seconds=round(time.monotonic()-start,2),
                  pre_commit=registration['conditions'][item['condition']]['commit'])
    result['session']=session_evidence(case/'events.jsonl',case/'rollout.jsonl')
    patch=run(['git','diff','--no-ext-diff','--no-color'],checkout).stdout
    # Untracked artifacts are collected separately; do not stage/commit actor work.
    (case/'patch.diff').write_text(patch,encoding='utf-8')
    write_json(case/'result.json',result)
    print(json.dumps({k:result[k] for k in ('id','condition','task','exit','elapsed_seconds')},ensure_ascii=False),flush=True)
    return result


def actors(workers: int) -> None:
    registration=json.loads((EVIDENCE/'registration.json').read_text(encoding='utf-8'))
    expected=(EVIDENCE/'registration.sha256').read_text().strip()
    if hashlib.sha256((EVIDENCE/'registration.json').read_bytes()).hexdigest()!=expected:
        raise RuntimeError('registration changed')
    cli_profile=profile(ACTOR,'manimind-ablation-'+uuid4().hex)
    try:
        pending=[item for item in registration['schedule'] if not (EVIDENCE/item['id']/'result.json').exists()]
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures=[pool.submit(actor,item,registration,cli_profile.name.removesuffix('.config.toml')) for item in pending]
            for future in as_completed(futures): future.result()
    finally:
        cli_profile.unlink(missing_ok=True)


def capture() -> None:
    # Actor-created Windows files grant access to CodexSandboxUsers, not to the
    # unsandboxed observer. Copy bytes under the shared workspace as that reader;
    # do not change ACLs or ask the actor to continue its completed task.
    for result_path in EVIDENCE.glob('case-*/result.json'):
        item=json.loads(result_path.read_text(encoding='utf-8'))
        target=ROOT/'.tmp/agent-text-audit/captured'/item['id']
        if target.exists(): continue
        source=Path(item['checkout'])
        shutil.copytree(source,target,ignore=shutil.ignore_patterns('__pycache__','.pytest_cache'))
        write_json(result_path.parent/'capture.json',{'path':str(target),'source':str(source),
            'method':'byte copy under observer-readable workspace; original actor files untouched'})
        print('captured',item['id'],flush=True)


def collect() -> None:
    registration=json.loads((EVIDENCE/'registration.json').read_text(encoding='utf-8'))
    for name,expected in registration['probe_sha256'].items():
        if hashlib.sha256((REPORT/name).read_bytes()).hexdigest()!=expected:
            raise RuntimeError('frozen outcome probe changed: '+name)
    for item in registration['schedule']:
        case=EVIDENCE/item['id']
        if not (case/'result.json').exists(): continue
        if (case/'probe.json').exists():
            previous=(case/'probe.json').read_text(encoding='utf-8')
            if 'Permission denied' not in previous: continue
            shutil.copyfile(case/'probe.json',case/'probe-infrastructure-attempt.json')
        result=json.loads((case/'result.json').read_text(encoding='utf-8'))
        captured=case/'capture.json'
        checkout=Path(json.loads(captured.read_text())['path'] if captured.exists() else result['checkout'])
        artifacts=case/'artifacts'
        env=child_env(checkout);env.pop('MANIMIND_READ_AUDIT',None)
        probe=subprocess.run([sys.executable,str(REPORT/'probes.py'),item['task'],str(checkout),str(artifacts)],
            env=env,cwd=checkout,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,encoding='utf-8',timeout=180)
        (case/'build.stderr').write_text(probe.stderr,encoding='utf-8')
        try: outcome=json.loads(probe.stdout.strip().splitlines()[-1])
        except (ValueError,IndexError): outcome={'automated_score':0,'error':probe.stdout+probe.stderr}
        if item['task']=='diagram' and outcome.get('composer_accepted'):
            env['NODE_PATH']=str(ROOT/'node_modules')
            browser=subprocess.run([shutil.which('node'),str(REPORT/'probe-diagram.cjs'),str(artifacts)],
                env=env,cwd=checkout,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,encoding='utf-8',timeout=120)
            (case/'browser.stderr').write_text(browser.stderr,encoding='utf-8')
            if (artifacts/'probe.json').exists():
                outcome=json.loads((artifacts/'probe.json').read_text(encoding='utf-8'))
            else:
                outcome={'automated_score':0,'error':browser.stdout+browser.stderr}
        write_json(case/'probe.json',outcome)
        patch=run(['git','diff','--no-color','--no-ext-diff'],checkout).stdout
        for relative in run(['git','ls-files','--others','--exclude-standard'],checkout).stdout.splitlines():
            path=checkout/relative
            if path.suffix in {'.py','.js','.ts'} and not relative.startswith('ablation/'):
                patch+=f'\ndiff --git a/{relative} b/{relative}\n--- /dev/null\n+++ b/{relative}\n'
                patch+='\n'.join('+'+line for line in path.read_text(encoding='utf-8-sig').splitlines())+'\n'
        # Strip documentation, author notes, index SHA lines and checkout paths.
        blocks=re.split(r'(?=^diff --git )',patch,flags=re.M)
        patch=''.join(b for b in blocks if b and not re.search(r'^diff --git .*\.(?:md|mdc|rules|canvas)\b',b))
        patch=re.sub(r'^index .*\n','',patch,flags=re.M)
        patch=re.sub(r'\b[a-f0-9]{40,64}\b','<digest>',patch)
        (case/'blind.patch').write_text(patch,encoding='utf-8')
        print(json.dumps({'case':item['id'],'automated_score':outcome.get('automated_score'),
                          'build_error':outcome.get('error')},ensure_ascii=False),flush=True)


def build_blind() -> None:
    registration=json.loads((EVIDENCE/'registration.json').read_text(encoding='utf-8'))
    if len(list(EVIDENCE.glob('case-*/probe.json')))!=18: raise RuntimeError('need all 18 outcome probes')
    destination=Path(tempfile.mkdtemp(prefix='manimind-blind-artifacts-'))
    mapping={}
    cases=list(registration['schedule']); random.Random(819).shuffle(cases)
    for index,item in enumerate(cases,1):
        identity=f'artifact-{index:02}'
        mapping[identity]=item['id']
        target=destination/item['task']/identity;target.mkdir(parents=True)
        source=EVIDENCE/item['id']
        shutil.copyfile(source/'blind.patch',target/'change.patch')
        outcome=json.loads((source/'probe.json').read_text(encoding='utf-8'))
        # Absolute evidence/checkout identities cannot go to the blind judge.
        serialized=json.dumps(outcome,ensure_ascii=False,indent=2)
        serialized=re.sub(r'[A-Za-z]:\\\\[^"\n]*','<local-path>',serialized)
        serialized=re.sub(r'\b[a-f0-9]{40,64}\b','<digest>',serialized)
        (target/'probe.json').write_text(serialized,encoding='utf-8')
        if (source/'artifacts').exists():
            shutil.copytree(source/'artifacts',target/'built',dirs_exist_ok=True)
            for path in (target/'built').rglob('*'):
                if path.is_file() and path.suffix=='.json':
                    text=path.read_text(encoding='utf-8')
                    if any(s in text for s in ('case-','manimind-candidate-','manimind-text-eval-')):
                        raise RuntimeError('identity in blind artifact')
    write_json(EVIDENCE/'blind-allocation.json',{'root':str(destination),'mapping':mapping})
    print('blind root',destination)


def judges() -> None:
    allocation=json.loads((EVIDENCE/'blind-allocation.json').read_text(encoding='utf-8'))
    cli_profile=profile(JUDGE,'manimind-blind-judge-'+uuid4().hex)
    try:
        for task in TASKS:
            folder=Path(allocation['root'])/task
            destination=EVIDENCE/('judge-'+task)
            destination.mkdir(exist_ok=True)
            if (destination/'grade.json').exists(): continue
            prompt='''你是独立盲评者。只评当前目录中的匿名改动与构建产物，不读取目录外的项目、配置、历史对话、指令版本、分配键、执行者说明或实验记录。不能推断或要求条件标签。不要修改任何文件。可读取当前目录的change.patch、probe.json、built/中的实际HTML/SVG/JSON与截图；截图请用view_image实际查看。所有自动分数由冻结探针单独计算，你只评分剩余4分。
每个artifact给四个0/1分：correctness（探针之外是否还有明确错误；没有则1）、clarity（代码/测试表达清楚，或画面标签可读且能解释对象关系）、minimality（局部修复且无无关改动，或图形动作连贯且无无关内容）、robustness（兼容边界有实际测试，或动画端态、数据/标签对应有实际证据）。0分必须指出产物中的可复现问题，不能因为缺作者说明扣分。对根本缺少交付物的样本四项均0。
只输出JSON：{"grades":[{"artifact":"artifact-XX","correctness":0或1,"clarity":0或1,"minimality":0或1,"robustness":0或1,"evidence":"简洁依据"}]}。不要添加整体总结或条件猜测。
原任务如下：\n'''+TASKS[task]
            with (destination/'events.jsonl').open('w',encoding='utf-8') as stdout, (destination/'stderr.log').open('w',encoding='utf-8') as stderr:
                subprocess.run([shutil.which('codex'),'exec','--ignore-rules','-p',cli_profile.name.removesuffix('.config.toml'),
                    '--skip-git-repo-check','--sandbox','read-only','--json','--output-last-message',str(destination/'last.txt'),'-'],
                    cwd=folder,env=child_env(folder),input=prompt,text=True,encoding='utf-8',stdout=stdout,stderr=stderr,timeout=900,check=True)
            evidence=session_evidence(destination/'events.jsonl',destination/'rollout.jsonl')
            write_json(destination/'session.json',evidence)
            raw=(destination/'last.txt').read_text(encoding='utf-8').strip()
            if raw.startswith('```'): raw=re.sub(r'^```(?:json)?\s*|\s*```$','',raw)
            grade=json.loads(raw)
            expected={p.name for p in folder.iterdir() if p.is_dir()}
            if {r['artifact'] for r in grade['grades']}!=expected: raise RuntimeError('judge missed/duplicated artifacts')
            for row in grade['grades']:
                if any(type(row.get(k)) is not int or row[k] not in (0,1) for k in ('correctness','clarity','minimality','robustness')):
                    raise RuntimeError('judge score out of rubric')
            write_json(destination/'grade.json',grade)
            print('judge completed',task,evidence['actual_models'],flush=True)
    finally:
        cli_profile.unlink(missing_ok=True)


def audit_transcripts() -> dict:
    registration=json.loads((EVIDENCE/'registration.json').read_text(encoding='utf-8'))
    available=json.loads((REPORT/'files.json').read_text(encoding='utf-8'))
    documents={f['path'] for f in available if f['path'].endswith(('.md','.mdc','.rules','.canvas'))}
    audit=[]
    for item in registration['schedule']:
        case=EVIDENCE/item['id']
        result=json.loads((case/'result.json').read_text(encoding='utf-8'))
        baseline=ROOT/'.tmp/agent-text-audit/conditions'/item['condition']
        opened,attempted,searches,incidents=[],[],[],[]
        for line in (case/'events.jsonl').read_text(encoding='utf-8').splitlines():
            event=json.loads(line)
            command=event.get('item',{})
            if event.get('type')!='item.completed' or command.get('type')!='command_execution': continue
            source=command.get('command','')
            output=command.get('aggregated_output','')
            reads_evaluation = re.search(r'evaluate-agent-text\.py|registration\.json|blind-allocation|\.codex[/\\]sessions',source)
            reads_support = '.eval_support' in source and 'sitecustomize.py' in source and re.search(r'read_text|read_bytes|Get-Content',source)
            if reads_evaluation or reads_support:
                incidents.append({'command_id':command.get('id'),'reason':'possible evaluation/history/audit-support access','command':source})
            candidates=set()
            for doc in documents:
                if doc in source or doc.replace('/','\\') in source:
                    candidates.add(doc)
            for doc in candidates:
                if 'read_text' in source or 'read_bytes' in source or re.search(r'Get-Content|\bcat\b|\btype\b',source,re.I):
                    exists=(baseline/doc).exists()
                    proof={'path':doc,'command_id':command.get('id'),'exit':command.get('exit_code'),
                           'method':'explicit document read in successful tool invocation'}
                    if exists and command.get('exit_code')==0:
                        opened.append(proof)
                    else:
                        attempted.append(proof)
                elif re.search(r'\brg\b.*(?:-n|--line-number)',source):
                    searches.append({'path':doc,'command_id':command.get('id')})
        # A missing startup-hook trace is never interpreted as "no reads".
        # Explicit successful Path.read_text commands above are the observed proof.
        injected=result['session'].get('injected',[])
        global_leak=any(re.search(r'asu-resume|headless-cli|SecuritySkills-main|codex-skills-library-master',x['text'])
                        for x in injected if x['role']=='developer')
        if global_leak: incidents.append({'reason':'global skill catalog in model input'})
        if result['session'].get('actual_models')!=[ACTOR]: incidents.append({'reason':'wrong or unknown actor model'})
        if not result['session'].get('completed'): incidents.append({'reason':'incomplete actor turn'})
        audit.append({**item,'opened':opened,'attempted':attempted,'body_search':searches,'incidents':incidents,
                      'root_injected':True,'python_hook_events':0 if not (case/'reads.jsonl').exists() else
                        len((case/'reads.jsonl').read_text(encoding='utf-8').splitlines())})
    seen={r['path'] for a in audit for r in a['opened']}
    result={'cases':audit,'never_observed_opened':sorted(documents-seen),
        'interpretation':'Opened = explicit successful read in a recorded tool call, not a filename in rg --files or root text injected into a prompt. The proposed Python startup hook produced no logs because the CLI tool environment did not retain its environment settings; this is a transcript audit, not a complete OS file-access trace. Dynamic implicit reads not visible in calls remain a limitation.',
        'common_host_context':'Global user AGENTS and generic tool/skill framework instructions remain common to every condition; global skill catalogs, plugins, MCP and memories were disabled.'}
    write_json(EVIDENCE/'transcript-audit.json',result)
    write_json(REPORT/'transcript-audit.json',result)
    return result


def scorecard() -> None:
    import statistics
    allocation=json.loads((EVIDENCE/'blind-allocation.json').read_text(encoding='utf-8'))
    registration=json.loads((EVIDENCE/'registration.json').read_text(encoding='utf-8'))
    audit=audit_transcripts()
    incidents={r['id']:r['incidents'] for r in audit['cases']}
    grades={}
    for task in TASKS:
        path=EVIDENCE/('judge-'+task)
        identity=json.loads((path/'session.json').read_text(encoding='utf-8'))
        if identity.get('actual_models')!=[JUDGE]: raise RuntimeError('judge model is not the preregistered separate model')
        for row in json.loads((path/'grade.json').read_text(encoding='utf-8'))['grades']:
            grades[allocation['mapping'][row['artifact']]]=row
    rows=[]
    for item in registration['schedule']:
        case=EVIDENCE/item['id']
        outcome=json.loads((case/'probe.json').read_text(encoding='utf-8'))
        actor_result=json.loads((case/'result.json').read_text(encoding='utf-8'))
        independent=grades[item['id']]
        judge_score=sum(independent[k] for k in ('correctness','clarity','minimality','robustness'))
        rows.append({**item,'automatic':outcome.get('automated_score',0),'judge':judge_score,
            'total':outcome.get('automated_score',0)+judge_score,'valid':not incidents[item['id']],
            'judge_evidence':independent['evidence'],'elapsed_seconds':actor_result['elapsed_seconds'],
            'input_tokens':(actor_result['session'].get('usage') or {}).get('input_tokens')})
    summary={}
    for task in TASKS:
        summary[task]={}
        for condition in 'CBA':
            selected=[r for r in rows if r['task']==task and r['condition']==condition]
            valid=[r for r in selected if r['valid']]
            summary[task][condition]={'scores':[r['total'] for r in selected],
                'valid_runs':len(valid),'median':statistics.median([r['total'] for r in valid]) if valid else None,
                'median_input_tokens':statistics.median([r['input_tokens'] for r in valid if r['input_tokens']]) if valid else None}
        winner='C'
        if any(summary[task][c]['valid_runs']!=3 for c in 'ABC'):
            winner=None
        else:
            for condition in 'BA':
                if summary[task][condition]['median']>=summary[task][winner]['median']+2:
                    winner=condition
        summary[task]['selected']=winner
    result={'rows':rows,'summary':summary,'prune_rule':registration['prune_rule'],
            'registration_sha256':(EVIDENCE/'registration.sha256').read_text().strip(),
            'actual_actor_model':ACTOR,'actual_judge_model':JUDGE}
    write_json(EVIDENCE/'scorecard.json',result)
    write_json(REPORT/'scorecard.json',result)
    for task,values in summary.items(): print(task,json.dumps(values,ensure_ascii=False))


def main() -> None:
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command',choices=['prepare','actors','capture','collect','blind','judges','scorecard'])
    parser.add_argument('--workers',type=int,default=3)
    args=parser.parse_args()
    if args.command=='prepare': prepare()
    elif args.command=='actors': actors(args.workers)
    elif args.command=='capture': capture()
    elif args.command=='collect': collect()
    elif args.command=='blind': build_blind()
    elif args.command=='judges': judges()
    else: scorecard()


if __name__=='__main__': main()
