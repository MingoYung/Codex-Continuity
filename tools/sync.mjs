import fs from 'node:fs';
import path from 'node:path';
import {pathToFileURL} from 'node:url';
import {atomic,binding,read,hash,json,fingerprint,cfg,workerId,requireSafe,local} from './files.mjs';
import {createProgress} from '../src/progress.mjs';
const progress=createProgress();
export function location(source) {
  const spec=binding(source);
  const dest=path.join(source.workspace,spec.file);
  requireSafe(dest);
  return dest;
}
export function snapshot(source) {
  const spec=binding(source);
  const stat=fs.statSync(source.source);
  if (!stat.isFile() || stat.size>262144) throw Error('进度文件不可用');
  const text=read(source.source).toString('utf8');
  const data=progress.markdown(text);
  if (!data?.total) throw Error('未找到可统计的验收项');
  const header=text.replace(/^\uFEFF/,'').split(/\r?\n/,1)[0];
  const advertised=header.match(/^# .+?(\d+)\s*\/\s*(\d+)\s*已完成/);
  if (advertised && (+advertised[1]!==data.done || +advertised[2]!==data.total)) throw Error('等待清单标题和勾选项一致');
  // No Markdown paths, command links, credentials, message text or raw thread history are needed.
  return {schema:1,thread:spec.thread,mtime:Math.floor(stat.mtimeMs),groups:data.groups.map(({title,items})=>({
    title,items:items.map(({title,state,note})=>({title,state,note}))
  }))};
}
function receiptFor(source) {return path.join(local,'cache-'+binding(source).thread+'.json');}
export function sync(source,allowStale=false) {
  const file=location(source), receipt=receiptFor(source);
  if (!fs.statSync(source.workspace).isDirectory()) throw Error('会话目录不可用');
  const before=fingerprint(file), prior=fingerprint(receipt);
  if (before && (!prior || json(receipt).file!==file || json(receipt).hash!==before)) throw Error('同名文件并非上次生成的缓存，已停止写入');
  let value;
  try {value=snapshot(source);} catch(e) {
    if (!before || !allowStale) throw e;
    value={...json(file),error:true};
  }
  const body=JSON.stringify(value);
  if (Buffer.byteLength(body)>262144) throw Error('数据过长');
  if (before!==hash(body)) {
    const next=atomic(file,body,before);
    atomic(receipt,JSON.stringify({file,hash:next}),prior);
  }
  return {count:value.groups.length,mtime:value.mtime,stale:!!value.error};
}
export function removeProjection(source) {
  const file=location(source), receipt=receiptFor(source);
  if (!fs.existsSync(receipt)) return;
  const data=json(receipt);
  if (data.file!==file || (fs.existsSync(file) && fingerprint(file)!==data.hash)) throw Error('保留外部改动的缓存');
  if (fs.existsSync(file)) fs.unlinkSync(file);
  fs.unlinkSync(receipt);
}
export function watch(key) {
  const saved=json(workerId);
  if (!key || key!==saved.key || saved.pid) return;
  const sources=cfg().sources;
  const control=atomic(workerId,JSON.stringify({key,pid:process.pid,started:Date.now()}),hash(JSON.stringify(saved)));
  const state=new Map();
  function poll(){
    if (fingerprint(workerId)!==control) {process.exitCode=0;clearInterval(handle);return;}
    for (const source of sources) {
      try {
        const f=fs.statSync(source.source,{throwIfNoEntry:false});
        const version=f ? f.mtimeMs+'/'+f.size : 'not-found';
        if (state.get(source.thread)===version)continue;
        const {stale}=sync(source,true);
        if (!stale || !f) state.set(source.thread,version);
      } catch { /* A busy writer or unavailable file is retried. Never write to the source. */ }
    }
  }
  const handle=setInterval(poll,2500);
  poll();
}
if (process.argv[1] && import.meta.url===pathToFileURL(process.argv[1]).href) {
  if (process.argv[2]==='watch') watch(process.argv[3]);
  else for(const source of cfg().sources) console.log(sync(source));
}
