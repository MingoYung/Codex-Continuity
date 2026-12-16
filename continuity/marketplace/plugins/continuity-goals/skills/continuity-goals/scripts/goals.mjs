import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {createHash,randomUUID} from 'node:crypto';
import {parseArgs} from 'node:util';
import {pathToFileURL} from 'node:url';
import {createProgress} from './progress.mjs';

const progress=createProgress();
const marker='<!-- continuity-goals v1 -->';
const digest=data=>createHash('sha256').update(data).digest('hex');
const base=()=>path.join(process.env.CODEX_HOME||path.join(os.homedir(),'.codex'),'continuity-goals');
const checkedPath=file=>{
  const abs=path.resolve(file),root=path.parse(abs).root;
  if(abs.startsWith('\\\\') || abs===root || /[<>:"|?*\x00-\x1f]/.test(abs.slice(root.length))) throw Error('只支持本机常规文件');
  let here=root;
  for (const part of abs.slice(root.length).split(path.sep)){
    here=path.join(here,part);
    const info=fs.lstatSync(here,{throwIfNoEntry:false});
    if(info?.isSymbolicLink() || info?.isFile() && info.nlink>1)throw Error('不读写链接文件或链接目录');
  }
  return abs;
};
function read(file,limit=262144) {
  const stat=fs.statSync(checkedPath(file));
  if(!stat.isFile()||stat.size>limit)throw Error('文件类型或大小不合要求');
  const bytes=fs.readFileSync(file),text=bytes.toString('utf8');
  if(!Buffer.from(text).equals(bytes))throw Error('需要 UTF-8 文件');
  return text;
}
function current(file) {return fs.existsSync(file)?digest(read(file)):null;}
function atomic(file,text,expected) {
  file=checkedPath(file);
  if(Buffer.byteLength(text)>262144)throw Error('内容过长');
  const parent=path.dirname(file);
  fs.mkdirSync(parent,{recursive:true});
  if(current(file)!==expected)throw Error('检测到其他改动，请重新读取');
  if(digest(text)===expected)return;
  const tmp=path.join(parent,'.cg-'+randomUUID()+'.tmp');
  const fd=fs.openSync(tmp,'wx',0o600);
  try {
    try {fs.writeFileSync(fd,text);fs.fsyncSync(fd);} finally {fs.closeSync(fd);}
    if(read(tmp)!==text||current(file)!==expected)throw Error('并发更新或暂存校验失败，已保留原文件');
    if(expected===null) {
      fs.linkSync(tmp,file);
      fs.unlinkSync(tmp);
    } else fs.renameSync(tmp,file);
    if(current(file)!==digest(text))throw Error('写入校验失败');
  } finally {if (fs.existsSync(tmp))fs.unlinkSync(tmp);}
}
function clean(s,max=300) {
  if(typeof s!=='string'||!s.trim()||/[\x00-\x1f\u2028\u2029]/.test(s)||s.length>max)throw Error('请使用长度合适的单行文字');
  return s.trim().replace(/\s+/g,' ');
}
const idOf=n=>String(n).padStart(2,'0');
function row(code,title,state,note) {
  if(!Object.hasOwn(progress.states,state)||state==='unknown')throw Error('不支持的状态');
  return '- ['+(state==='done'?'x':' ')+'] '+code+'　'+clean(title)+'　**'+progress.states[state]+'**'+(note?'　'+clean(note,500):'');
}
export function initialize(plan) {
  let {objective,groups}=plan;
  if(!groups) {
    const parts=progress.objective(objective).groups;
    groups=parts.map(g=>({title:g.title,items:[{title:g.detail||g.title}]}));
    objective=objective.split(/[①-⑳\n]/)[0].trim()||'工程目标';
  }
  const lines=[marker,'# '+clean(objective,450),''];
  if(!Array.isArray(groups)||!groups.length)throw Error('请按目标列出各组验收项，或提供带序号的目标');
  let index=0;
  for(const group of groups) {
    lines.push('## '+clean(group.title,140));
    if(!Array.isArray(group.items)||!group.items.length)throw Error('每组至少一项');
    for(let item of group.items) {
      if(typeof item==='string')item={title:item};
      const priority=item.priority||'P1';
      if(!/^P[012]$/.test(priority))throw Error('优先级仅支持 P0、P1、P2');
      const state=item.state||'todo';
      if(state==='done')throw Error('初建时先核实数据，完成后再附证据勾选');
      lines.push(row(idOf(++index),item.title,state,item.note),'  优先级 '+priority);
      if(item.depends?.length)lines.push('  前置 '+item.depends.map(k=>{
        if(!/^\d{1,5}$/.test(String(k)))throw Error('前置项需要编号');
        return idOf(Number(k));
      }).join(','));
      if(item.requirement)lines.push('  验收方式 '+clean(item.requirement,50));
    }
    lines.push('');
  }
  const text=lines.join('\n');
  const report=inspect(text);
  if(report.issues.length||report.total!==index)throw Error('请修正清单 '+report.issues.join('；'));
  return text;
}
export function inspect(raw) {
  const text=raw.replace(/^\uFEFF/,'');
  const data=progress.markdown(text);
  if (!data) throw Error('未找到可统计的验收项');
  const managed=text.startsWith(marker+'\n')||text.startsWith(marker+'\r\n');
  const objective=text.match(/^#\s+(.+)$/m)?.[1]?.trim()||'工程验收';
  const issues=[],warnings=[],tasks=data.groups.flatMap(g=>g.items.map(t=>({...t,group:g.title})));
  const ids=new Map();
  for(const [n,t] of tasks.entries()) {
    t.key=t.code||'L'+t.line;
    if(ids.has(t.key))issues.push('重复编号 '+t.key);
    if(managed&&t.mismatch)issues.push(t.key+' 勾选状态与文字不一致');
    if(managed&&!t.code)issues.push('缺少编号，第 '+t.line+' 行');
    ids.set(t.key,t);
    if(t.state==='done' && !t.proof && (managed||!t.note))warnings.push(t.key+' 缺少验收依据');
    if(t.state==='done'&&t.requirement && t.mode!==t.requirement)issues.push(t.key+' 验证方式不符合要求');
    if(t.state==='done'&&t.waiting.length)issues.push(t.key+' 已勾选但前置未完成');
    if(t.state==='done' && managed && !t.proof)issues.push(t.key+' 完成项缺少证据');
    if(t.priority&&!/^P[012]$/.test(t.priority))issues.push(t.key+' 优先级错误');
    t.order=n;
  }
  const visited=new Set(),stack=new Set();
  function walk(t) {
    if(stack.has(t.key)){issues.push('循环依赖 '+t.key);return;}
    if(visited.has(t.key))return;
    stack.add(t.key);
    for(const key of t.depends||[]) {
      const dep=ids.get(key);
      if(!dep)issues.push(t.key+' 没有找到前置 '+key);
      else walk(dep);
    }
    stack.delete(t.key);visited.add(t.key);
  }
  tasks.forEach(walk);
  const header=objective.match(/(\d+)\s*\/\s*(\d+)\s*已完成/);
  if(header && (+header[1]!==data.done||+header[2]!==data.total))issues.push('标题与勾选项数量不一致');
  const ranks={active:0,check:1,todo:2};
  const ready=tasks.filter(t=>Object.hasOwn(ranks,t.state)&&!t.waiting.length)
    .sort((a,b)=>(a.priority||'P1').localeCompare(b.priority||'P1')||ranks[a.state]-ranks[b.state]||a.order-b.order);
  const describe=t=>({id:t.key,title:t.title,group:t.group,status:progress.states[t.state],
    priority:t.priority||'P1',waiting:t.waiting,requirement:t.requirement,note:t.note,proof:t.proof,mode:t.mode,corrections:t.corrections});
  const remaining=tasks.filter(t=>t.state!=='done');
  const summary={revision:digest(raw),managed,objective,done:data.done,total:data.total,percent:progress.pct(data.done,data.total),
    counts:data.counts,groups:data.groups.map(g=>({title:g.title,done:g.done,total:g.total})),issues,warnings,
    next:issues.length?null:ready.length?describe(ready[0]):null,
    pending:remaining.filter(t=>['me','blocked','sampling'].includes(t.state)).map(describe),
    verifiedComplete:!remaining.length&&!issues.length&&!warnings.length};
  return {...summary,tasks,items:tasks.map(describe)};
}
export function update(raw,options) {
  const info=inspect(raw);
  if(!info.managed)throw Error('现有清单只读，使用原项目的写入流程');
  if(info.revision!==options.revision)throw Error('清单已变化，请刷新版本号');
  const matching=info.tasks.filter(t=>t.key===options.id);
  if(matching.length!==1)throw Error('任务编号不唯一或不存在');
  const task=matching[0],state=options.state;
  if(task.waiting.length && ['active','check','done'].includes(state))throw Error('前置未通过 '+task.waiting.join(','));
  if(state==='done'){
    if(!options.proof || /^(?:无|无证据|待补|TODO|未验证|N\/A|-)$/i.test(options.proof.trim()))throw Error('勾选前需记录验收证据');
    if(task.requirement&&task.requirement!==options.mode)throw Error('需要匹配验收方式 '+task.requirement);
  } else if(options.proof || options.mode)throw Error('仅通过验收时记录验证方式和证据');
  if(state==='blocked'&&!options.note)throw Error('请记录阻塞原因');
  if(task.state==='done'&&state!=='done'&&!options.correction)throw Error('重新打开已验收项时需记录更正原因');
  const eol=raw.includes('\r\n')?'\r\n':'\n';
  const lines=raw.split(/\r?\n/),idx=task.line-1;
  const old=lines[idx];
  if(!old.startsWith('- [')||!old.includes('] '+task.code+'　'))throw Error('该项已手工改变格式，取消改写');
  const savedTitle=old.split('　')[1];
  const previousNote=old.split('　').slice(3).join('　');
  lines[idx]=row(task.code,savedTitle,state,options.note??(state===task.state?previousNote:''));
  let end=idx+1;
  while(end<lines.length && /^  (优先级|前置|验收方式|验证方式|证据|更正) /.test(lines[end]))end++;
  const meta=lines.slice(idx+1,end).filter(s=>!/^  (证据|验证方式) /.test(s));
  if(options.correction)meta.push('  更正 '+clean(options.correction,400));
  if(options.mode)meta.push('  验证方式 '+clean(options.mode,50));
  if(options.proof)meta.push('  证据 '+clean(options.proof,600));
  lines.splice(idx+1,end-idx-1,...meta);
  const next=lines.join(eol);
  const after=inspect(next);
  if(after.tasks.find(t=>t.key===task.key)?.state!==state)throw Error('写入未反映实际状态，请先核对清单');
  if(after.issues.some(issue=>!info.issues.includes(issue)))throw Error('变更使依赖关系失效 '+after.issues.join('，'));
  return next;
}
export function checkpoint(info,source,phase,extra='') {
  if(!['planning','active','paused','awaiting_user','complete'].includes(phase))throw Error('交接时明确指定 --phase');
  if(phase==='complete' && !info.verifiedComplete)throw Error('仍有未验收项或缺少验收依据，不能声明完成');
  const name=t=>(t.id||t.key)+' '+t.title.slice(0,100);
  const head=info.done+'/'+info.total+' 已勾选，'+info.percent;
  const next=info.issues.length?'先核实清单 '+info.issues.slice(0,3).join('，'):info.next?name(info.next)+(info.next.requirement?'，需'+info.next.requirement:''):
    info.warnings.length?'复核缺失的验收依据':info.verifiedComplete?'已逐项记录验收依据':'核对待本人、待前置或采样中的项目，等待实际条件变化';
  const evidence=info.items.filter(t=>t.status==='已完成'&&(t.proof||t.note)).slice(-4)
    .map(t=>name(t)+' '+(t.proof||t.note).slice(0,130));
  const fixes=info.items.flatMap(t=>(t.corrections||[]).map(v=>t.id+' '+v.slice(0,130))).slice(-3);
  return {phase,objective:info.objective.slice(0,650),
    next_action:(extra?clean(extra,320):next),
    unresolved:[...info.issues,...info.warnings,...info.items.filter(t=>t.status!=='已完成').map(t=>name(t)+' · '+t.status+
      (t.waiting.length?'，前置 '+t.waiting.join(','):'')+(t.note?'，'+t.note.slice(0,70):''))].slice(0,35),
    verification:[head,'核对清单 '+source,'版本 '+info.revision.slice(0,12),...fixes.map(x=>'更正记录 '+x),...evidence],
    safe_to_handoff:false};
}
export function run(argv) {
  const spec={};
  for(const opt of ['file','plan','objective','id','state','proof','mode','revision','correction','note','phase','next'])spec[opt]={type:'string'};
  const {values:v,positionals}=parseArgs({args:argv,options:spec,allowPositionals:true});
  const cmd=positionals[0]||'report';
  if(positionals.length>1)throw Error('命令格式有误');
  const file=checkedPath(v.file||'PROGRESS.md');
  if(!file.endsWith('.md'))throw Error('只处理 Markdown 清单');
  if(cmd==='init'){
    const plan=v.plan?JSON.parse(read(v.plan).replace(/^\uFEFF/,'')):{objective:v.objective};
    if(!plan.objective)throw Error('请提供 --plan 或 --objective');
    atomic(file,initialize(plan),null);
  }
  let raw=read(file);
  const home=path.join(base(),'backups',digest(file.toLowerCase()));
  if(cmd==='set'){
    const body=update(raw,v);
    if(body!==raw){
      const save=path.join(home,'PROGRESS.md');
      atomic(save,raw,current(save));
      if(current(save)!==v.revision)throw Error('备份核对失败');
      const receipt=path.join(home,'record.json');
      atomic(receipt,JSON.stringify({path:file,batch:randomUUID(),backup:save,before:digest(raw),after:digest(body)}),current(receipt));
      atomic(file,body,v.revision);
      raw=read(file);
    }
  }
  const info=inspect(raw);
  if(cmd==='checkpoint'){
    const sid=process.env.CODEX_THREAD_ID;
    if(!/^[a-f0-9-]{36}$/i.test(sid||''))throw Error('需在当前 Codex 会话内生成检查点');
    const packet=checkpoint(info,file,v.phase,v.next);
    const body=JSON.stringify(packet,null,2);
    if(Buffer.byteLength(body)>95000)throw Error('检查点内容过长');
    const target=path.join(base(),'checkpoints',sid,digest(body)+'.json');
    if(current(file)!==info.revision)throw Error('请重新读取清单');
    if(current(target)!==digest(body))atomic(target,body,null);
    return {prepared:true,file:target,checkpoint:packet};
  }
  if(!['init','report','set','list'].includes(cmd))throw Error('支持 init、report、list、set 和 checkpoint');
  const {tasks,items,...summary}=info;
  if(cmd==='list')return {...summary,items};
  return {...summary,pending:summary.pending.slice(0,8),remaining:info.total-info.done};
}
if(process.argv[1]&&pathToFileURL(process.argv[1]).href===import.meta.url){
  try{console.log(JSON.stringify(run(process.argv.slice(2)),null,2));}
  catch(error){console.error(error.message);process.exitCode=1;}
}
