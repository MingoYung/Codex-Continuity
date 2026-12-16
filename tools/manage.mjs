import fs from 'node:fs';
import path from 'node:path';
import {randomUUID} from 'node:crypto';
import {execFileSync} from 'node:child_process';
import {setTimeout as delay} from 'node:timers/promises';
import {baseDir,local,cfg,names,verified,candidate,stampFile,workerId,original,read,json,
        atomic,hash,output,digest,fingerprint,requireSafe,replaceVersion} from './files.mjs';
import {runtimeStatus} from './runtime-status.mjs';
import {sourceHash,clientInfo,auditApp} from './verify.mjs';
import {sync,location,removeProjection} from './sync.mjs';

function alive(pid){
  if (!Number.isSafeInteger(pid)||pid<=0) return false;
  try {process.kill(pid,0);return true;}catch{return false;}
}
function worker() {
  return fs.existsSync(workerId)?json(workerId):{};
}
async function stopWatcher() {
  const {pid}=worker();
  if (!fs.existsSync(workerId)) return;
  requireSafe(workerId);
  fs.unlinkSync(workerId);
  // Only signal our own watcher via its lease. No app process is ever killed.
  for(let i=0;i<35 && alive(pid);i++) await delay(100);
  if (alive(pid))throw Error('同步进程仍在退出中，未删除缓存');
}
async function startWatcher(sources) {
  if (!sources.length) return;
  if (alive(worker().pid)) return;
  const key=randomUUID();
  output(workerId,JSON.stringify({key}));
  const command='Start-Process -FilePath $env:GOAL_NODE -WindowStyle Hidden -WorkingDirectory $env:GOAL_DIR -ArgumentList @("tools/sync.mjs","watch",$env:GOAL_LEASE)';
  execFileSync(path.join(process.env.SystemRoot,'System32/WindowsPowerShell/v1.0/powershell.exe'),
    ['-NoLogo','-NoProfile','-NonInteractive','-Command',command],
    {windowsHide:true,env:{...process.env,GOAL_NODE:process.execPath,GOAL_DIR:baseDir,GOAL_LEASE:key}});
  for (let i=0;i<50;i++) {
    await delay(100);
    const current=worker();
    if (current.key===key && alive(current.pid)) return;
  }
  throw Error('本机清单同步未能启动');
}
const c=cfg();
const {bundle,backup}=names(c);
const action=process.argv[2]||'status';
const previousPath=path.join(local,'before','integration',c.filename);
const previousStamp=path.join(local,'before','integration','installation.json');
const target={bundle,stampFile,backup,base:c.sha256};
function revertUpdate() {
  for(const file of [previousPath,previousStamp,stampFile]) requireSafe(file);
  const current=read(stampFile), old=read(previousStamp), prior=read(previousPath), live=read(bundle);
  const installed=JSON.parse(current),record=JSON.parse(old);
  if (installed.previous!==hash(prior) || installed.previousRecord!==hash(old) ||
      installed.installed!==hash(live) || record.installed!==hash(prior) ||
      installed.bundle!==bundle || record.bundle!==bundle || installed.original!==c.sha256 ||
      record.original!==c.sha256 || record.backup!==backup || digest(backup)!==c.sha256)
    throw Error('前一版与当前安装不能配对，已保留现状');
  original(c);
  replaceVersion(target,prior,old,live,current);
}
function status() {
  const installed=fs.existsSync(stampFile)?json(stampFile):null;
  const actual=fingerprint(bundle);
  const state=actual===c.sha256?'原界面包':actual===installed?.installed?'已安装目标增强':'外部版本';
  console.log(JSON.stringify({state,desktop:runtimeStatus(names(c),!!installed && actual===installed.installed),bundle,actual,backupValid:fingerprint(backup)===c.sha256,
    syncing:alive(worker().pid),sources:c.sources.map(s=>{
      const dest=location(s);
      if (!fs.existsSync(dest))return {ready:false};
      const data=json(dest);
      const items=data.groups?.flatMap(g=>g.items)||[];
      return {ready:data.thread===s.thread && !data.error,groups:data.groups?.length,
        done:items.filter(t=>t.state==='done').length,total:items.length,updated:new Date(data.mtime).toLocaleString('zh-CN')};
    })},null,2));
}
async function install() {
  const prior=original(c), before=read(bundle), live=hash(before);
  const priorRecord=fs.existsSync(stampFile)?read(stampFile):null;
  const installed=priorRecord&&JSON.parse(priorRecord);
  const report=json(verified), next=digest(candidate);
  if (report.candidate!==next || report.base!==hash(prior) || report.source!==sourceHash()) throw Error('需要先运行 npm run check');
  const app=clientInfo(c);
  if (app.version!==report.client) throw Error('桌面应用刚刚更新，请重新运行检查');
  auditApp(app);
  if (live!==c.sha256 && (installed?.installed!==live || installed.original!==c.sha256 ||
      installed.bundle!==bundle || installed.backup!==backup)) throw Error('已有另一版增强，保留现有改动');
  if (digest(bundle)!==live || hash(prior)!==c.sha256) throw Error('安装前基线变化');
  if (fs.existsSync(backup) && digest(backup)!==c.sha256) throw Error('备份与已核验的原包不一致');
  const hadWorker=alive(worker().pid);
  const absent=c.sources.filter(s=>!fs.existsSync(location(s)));
  if (live===next) {
    for(const s of c.sources)sync(s);
    await startWatcher(c.sources);
    return;
  }
  // Keep the original under this project's local/restore, outside all launcher search paths.
  if (!fs.existsSync(backup)) atomic(backup,prior);
  if (digest(backup)!==c.sha256 || read(backup).length!==prior.length) throw Error('备份未通过验证');
  const batch=randomUUID();
  const receipt={batch,when:new Date().toISOString(),client:app.version,bundle,backup,original:c.sha256,installed:next};
  if (live!==c.sha256) {
    receipt.previous=output(previousPath,before);
    receipt.previousRecord=output(previousStamp,priorRecord);
    if (digest(previousPath)!==live || digest(previousStamp)!==hash(priorRecord)) throw Error('上一版校验失败');
  }
  try {
    for (const s of c.sources) sync(s);
    await startWatcher(c.sources);
    const bytes=read(candidate);
    if (hash(bytes)!==next || report.source!==sourceHash()) throw Error('候选包发生变化');
    replaceVersion(target,bytes,JSON.stringify(receipt,null,2),before,priorRecord);
  } catch (error) {
    if (!hadWorker) await stopWatcher();
    for (const s of absent) removeProjection(s);
    throw error;
  }
}
async function restore() {
  const record=json(stampFile), actual=digest(bundle);
  if (record.bundle!==bundle || record.backup!==backup || record.original!==c.sha256 || digest(backup)!==record.original) throw Error('无法验证回退依据');
  if (actual!==record.installed && actual!==record.original) throw Error('安装后界面包被修改，保留现有改动');
  if (actual!==record.original) atomic(bundle,read(backup),actual);
  await stopWatcher();
  for (const s of c.sources) removeProjection(s);
  console.log('已核对并还原原始界面包。进度源文件保持原样。');
}
try {
  if (action==='install') await install();
  else if (action==='restore') await restore();
  else if (action==='revert-update') revertUpdate();
  else if (action==='watch') {
    if (digest(bundle)!==json(stampFile).installed) throw Error('当前界面包未绑定本增强');
    for(const s of c.sources)sync(s);
    await startWatcher(c.sources);
  } else if(action==='stop') await stopWatcher();
  else if(action!=='status') throw Error('不支持的操作');
  status();
} catch(err) {console.error(err.message);process.exitCode=1;}
