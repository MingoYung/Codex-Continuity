import test from 'node:test';
import assert from 'node:assert/strict';
import path from 'node:path';
import fs from 'node:fs';
import {randomUUID} from 'node:crypto';
import {spawn} from 'node:child_process';
import {setTimeout as delay} from 'node:timers/promises';
import {atomic,baseDir,read,local,hash,original,digest,requireSafe,candidate,replaceVersion} from '../tools/files.mjs';

async function until(check,msg) {
  for (let i=0;i<65;i++) {
    if (check()) return;
    await delay(100);
  }
  throw Error(msg);
}

test('rehearse original package backup, install, rollback and concurrent writes with disposable files',t=>{
  if (!fs.existsSync(candidate)) return t.skip('no local package');
  const dir=fs.mkdtempSync(path.join(local,'rehearse-'));
  const asset=path.join(dir,'explorer.js'),safe=path.join(dir,'restore.js');
  const old=original(),next=read(candidate);
  try {
    atomic(asset,old);atomic(safe,read(asset));assert.equal(digest(safe),hash(old));
    atomic(asset,next,digest(safe));assert.equal(digest(asset),hash(next));
    atomic(asset,read(safe),hash(next));assert.deepEqual(read(asset),old);
    assert.throws(()=>atomic(asset,next,hash(next)));
    assert.equal(digest(asset),hash(old));
  }finally{for(const p of [asset,safe]) if(fs.existsSync(p))fs.unlinkSync(p);fs.rmdirSync(dir);}
});

test('upgrade preserves the base and rolls back on a concurrent receipt change',()=>{
  fs.mkdirSync(local,{recursive:true});
  const dir=fs.mkdtempSync(path.join(local,'upgrade-'));
  const bundle=path.join(dir,'ui.js'), stampFile=path.join(dir,'stamp.json'), backup=path.join(dir,'base.js');
  const target={bundle,stampFile,backup,base:hash('base')};
  try{
    atomic(bundle,'v1');atomic(stampFile,'stamp1');atomic(backup,'base');
    replaceVersion(target,'v2','stamp2','v1','stamp1');
    assert.equal(digest(bundle),hash('v2'));
    assert.equal(digest(stampFile),hash('stamp2'));
    atomic(stampFile,'external',hash('stamp2'));
    assert.throws(()=>replaceVersion(target,'v3','stamp3','v2','stamp2'));
    assert.equal(digest(bundle),hash('v2'));
    assert.equal(digest(stampFile),hash('external'));
    assert.equal(digest(backup),target.base);
  }finally{
    for(const file of [bundle,stampFile,backup]) if(fs.existsSync(file))fs.unlinkSync(file);
    fs.rmdirSync(dir);
  }
});
test('isolated watcher updates only the bound file, handles replacement, removal, recovery and clean exit',async()=>{
  fs.mkdirSync(local,{recursive:true});
  const dir=fs.mkdtempSync(path.join(local,'watch-test-'));
  requireSafe(dir);
  const src={workspace:path.join(dir,'work'),source:path.join(dir,'external','PROGRESS.md'),thread:randomUUID(),contains:'示例'};
  const inDir=(...args)=>path.join(dir,...args);
  const lease=inDir('local/watch.json'),cache=inDir('work/.codex-goal-'+src.thread+'.json');
  const key=randomUUID();
  let proc;
  try {
    fs.mkdirSync(src.workspace);
    for(const name of ['tools/sync.mjs','tools/files.mjs','src/progress.mjs'])atomic(inDir(name),read(path.join(baseDir,name)));
    atomic(inDir('local/target.json'),JSON.stringify({sources:[src]}));
    atomic(lease,JSON.stringify({key}));
    atomic(src.source,'## 第一组\n- [ ] 验证');
    const last=()=>fs.existsSync(cache)?JSON.parse(read(cache)):null;
    proc=spawn(process.execPath,['tools/sync.mjs','watch',key],{cwd:dir,windowsHide:true,stdio:'ignore'});
    await until(()=>last()?.groups[0].items[0].state==='todo','未创建缓存');
    const done='## 第一组\n- [x] 验证完成';
    atomic(src.source,done,digest(src.source));
    await until(()=>last()?.groups[0].items[0].state==='done','未同步替换后的清单');
    assert.equal(digest(src.source),hash(done));
    fs.unlinkSync(src.source);
    await until(()=>last()?.error,'未标记旧数据');
    atomic(src.source,'## 第二组\n- [x] 复测');
    await until(()=>last()?.groups[0].title==='第二组' && !last().error,'读取恢复失败');
    assert.equal(last().thread,src.thread);
    fs.unlinkSync(lease);
    await until(()=>proc.exitCode!==null,'未结束测试进程');
    assert.equal(proc.exitCode,0);
  }finally{
    if(fs.existsSync(lease))fs.unlinkSync(lease);
    if(proc && proc.exitCode===null)await until(()=>proc.exitCode!==null,'测试监视器仍在运行');
    // Only files created by this test in the fresh, verified subdirectory.
    for(const name of ['tools/sync.mjs','tools/files.mjs','src/progress.mjs','local/target.json','local/cache-'+src.thread+'.json','external/PROGRESS.md','work/.codex-goal-'+src.thread+'.json']){
      if(fs.existsSync(inDir(name)))fs.unlinkSync(inDir(name));
    }
    for(const d of ['tools','src','local','external','work','']) if(fs.existsSync(inDir(d)))fs.rmdirSync(inDir(d));
  }
});
