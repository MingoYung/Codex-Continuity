import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import {fileURLToPath} from 'node:url';

export const baseDir=fileURLToPath(new URL('..',import.meta.url));
export const local=path.join(baseDir,'local');
export const dist=path.join(baseDir,'dist');
export const hash=x=>crypto.createHash('sha256').update(x).digest('hex');
export const read=file=>fs.readFileSync(file);
export const json=file=>JSON.parse(read(file));
export const fingerprint=file=>fs.existsSync(file)?hash(read(file)):null;
export function cfg(){
  const file=path.join(local,'target.json');
  if(!fs.existsSync(file))throw Error('请先执行 npm run configure 配置本机界面包。离线预览可直接运行 npm run demo。');
  const data=json(file);
  if(!Array.isArray(data.sources))throw Error('sources 必须是数组');
  return data;
}
export const stampFile=path.join(local,'installation.json');
export const workerId=path.join(local,'watch.json');
export const verified=path.join(local,'verified.json');
export const candidate=path.join(local,'enhanced.js');
export const digest=file=>{let s=fs.statSync(file);if (!s.isFile() || s.size>24*1024*1024)throw Error('文件类型或大小不符');return hash(read(file));};
export function requireSafe(file) {
  if (!path.isAbsolute(file) || path.normalize(file)!==file || file.startsWith('\\\\')) throw Error('只接受本机规范路径 '+file);
  const {root}=path.parse(file);
  let parent=root;
  for(const name of file.slice(root.length).split(path.sep)) {
    if (!name || /[:*?<>"|]/.test(name)) throw Error('路径不合法');
    parent=path.join(parent,name);
    const entry=fs.lstatSync(parent,{throwIfNoEntry:false});
    if (entry?.isSymbolicLink() || (entry?.isFile() && entry.nlink!==1)) throw Error('不操作目录链接或多重链接文件 '+parent);
  }
}
export function atomic(file,content,expected=null) {
  requireSafe(file);
  const directory=path.dirname(file);
  fs.mkdirSync(directory,{recursive:true});
  const data=Buffer.isBuffer(content)?content:Buffer.from(content);
  const next=hash(data);
  if (fingerprint(file)!==expected) throw Error('检测到外部修改，保留现状 '+file);
  if (next===expected) return next;
  const temp=path.join(directory,'.goal-write-'+crypto.randomUUID()+'.tmp');
  const fd=fs.openSync(temp,'wx',0o600);
  try {
    try {fs.writeFileSync(fd,data);fs.fsyncSync(fd);} finally {fs.closeSync(fd);}
    if (fs.statSync(temp).size!==data.length || hash(read(temp))!==next) throw Error('暂存文件校验失败');
    if (fingerprint(file)!==expected) throw Error('文件在写入前有更新，已停止');
    fs.renameSync(temp,file);
    if (fingerprint(file)!==next) throw Error('写入校验失败');
    return next;
  } finally {
    if (fs.existsSync(temp)) fs.unlinkSync(temp);
  }
}
export function output(file,content) {
  return atomic(file,content,fingerprint(file));
}
export function names(c=cfg()) {
  if (!/^\d+\.\d+\.\d+$/.test(c.version) || !/^explorer-v\d+\.\d+\.\d+(?:-(?:left|right))?(?:-\d{1,3}px)?\.js$/.test(c.filename) ||
      !c.filename.startsWith('explorer-v'+c.version+'-') || !/^[0-9a-f]{64}$/.test(c.sha256)) throw Error('请检查界面包的版本、文件名和摘要');
  const home=path.join(process.env.LOCALAPPDATA,'Programs','Code-Codex');
  const bundle=path.join(home,'integration',c.filename);
  const backup=path.join(local,'restore','integration',c.filename);
  const runtime=path.join(home,'versions',c.version,'code-codex-managed.exe');
  for (const p of [bundle,backup,runtime])requireSafe(p);
  return {home,bundle,backup,runtime};
}
export function binding(s) {
  if (!/^[a-f\d-]{36}$/i.test(s.thread) || !s.contains?.trim() || path.basename(s.source).toLowerCase()!=='progress.md') throw Error('绑定信息无效');
  requireSafe(s.workspace);
  requireSafe(s.source);
  return {thread:s.thread,contains:s.contains,file:'.codex-goal-'+s.thread+'.json'};
}
export function original(c=cfg()) {
  const {home,bundle,backup,runtime}=names(c);
  if (read(path.join(home,'current-version')).toString().trim()!==c.version || digest(runtime)!==c.runtimeSHA256)
    throw Error('Code-Codex 版本或受管程序已变化，请先复核');
  const live=digest(bundle);
  if (live===c.sha256) return read(bundle);
  if (fs.existsSync(stampFile) && json(stampFile).installed===live && digest(backup)===c.sha256) return read(backup);
  throw Error('界面包已变化，保留新版本，不覆盖');
}

export function replaceVersion({bundle,stampFile,backup,base},bytes,receipt,before,priorRecord) {
  const expected=hash(before), next=hash(bytes), stamp=priorRecord?hash(priorRecord):null;
  let changed=false;
  try {
    atomic(bundle,bytes,expected);
    changed=true;
    atomic(stampFile,receipt,stamp);
    if (digest(bundle)!==next || digest(backup)!==base || digest(stampFile)!==hash(receipt))
      throw Error('安装后核验失败');
  } catch(error) {
    if (changed && fingerprint(bundle)===next) atomic(bundle,before,next);
    if (priorRecord && changed && fingerprint(stampFile)===hash(receipt)) atomic(stampFile,priorRecord,hash(receipt));
    throw error;
  }
}
