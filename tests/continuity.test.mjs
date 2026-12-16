import test from 'node:test';
import assert from 'node:assert/strict';
import os from 'node:os';
import path from 'node:path';
import fs from 'node:fs';
import {execFileSync} from 'node:child_process';
import {randomUUID} from 'node:crypto';
import {baseDir,read,hash} from '../tools/files.mjs';
import {createProgress} from '../src/progress.mjs';
import {inspect,initialize,update,checkpoint} from '../continuity/marketplace/plugins/continuity-goals/skills/continuity-goals/scripts/goals.mjs';

const script=path.join(baseDir,'continuity/marketplace/plugins/continuity-goals/skills/continuity-goals/scripts/goals.mjs');
const project={objective:'联调',groups:[{title:'部署',items:[
  {title:'确认输入',priority:'P1'},
  {title:'验收启动',priority:'P0',requirement:'实机',depends:['01']},
  {title:'监测中',state:'sampling'},
  {title:'用户确认',state:'me'},
  {title:'次要事项',priority:'P2'}
]}]};
const set=(raw,changes)=>update(raw,{revision:inspect(raw).revision,...changes});
test('same parser in UI and plugin with both prefix and column tags',()=>{
  assert.equal(hash(read(path.join(baseDir,'src/progress.mjs'))),hash(read(path.join(path.dirname(script),'progress.mjs'))));
  const data=createProgress().markdown('## 复测\n- [ ] **待本人** 核实\n- [ ] **待前置** 继续\n- [ ] 观察　**采样中**　继续采样');
  assert.deepEqual(data.counts,{me:1,blocked:1,sampling:1});
  assert.equal(data.groups[0].items[0].title,'核实');
});
test('a project label or a pipe inside a title cannot hide an owner-only step',()=>{
  const text=initialize({objective:'环境',groups:[{title:'设备',items:[
    {title:'【设备】DNS | 网络确认',state:'me',note:'等待到场'}
  ]}]});
  assert.equal(inspect(text).next,null);
  assert.equal(inspect(text).items[0].title,'【设备】DNS | 网络确认');
  const after=set(text,{id:'01',state:'done',proof:'已到场确认'});
  assert.equal(inspect(after).items[0].note,'');
  assert.ok(inspect(text.replace('**待本人**','**已完成**')).issues.length);
});
test('a high-priority task becomes actionable only after its prerequisite is proved',()=>{
  const text=initialize(project);
  assert.deepEqual(inspect(text).counts,{todo:2,blocked:1,sampling:1,me:1});
  assert.equal(inspect(text).next.id,'01');
  assert.throws(()=>set(text,{id:'02',state:'active'}),/前置/);
  const next=set(text,{id:'01',state:'done',proof:'输入核验通过'});
  assert.equal(inspect(next).next.id,'02');
  assert.throws(()=>set(next,{id:'02',state:'done',mode:'演练',proof:'模拟正常'}),/匹配/);
  assert.throws(()=>set(next,{id:'02',state:'done',mode:'实机'}),/证据/);
  const both=set(next,{id:'02',state:'done',mode:'实机',proof:'已在实机验收启动'});
  assert.equal(inspect(both).done,2);
  assert.throws(()=>set(both,{id:'01',state:'todo',correction:'输入发生变化'}),/依赖/);
  const corrected=set(both,{id:'02',state:'check',correction:'重新核对上电恢复'});
  const draft=checkpoint(inspect(corrected),'PROGRESS.md','active');
  assert.match(draft.verification.join(' '),/重新核对上电恢复/);
  assert.equal(draft.safe_to_handoff,false);
  assert.throws(()=>checkpoint(inspect(corrected),'PROGRESS.md','complete'),/未验收/);
});
test('no duplicate or invalid dependencies, no artificial completion, no writes to legacy files',()=>{
  for(const d of ['01','04'])assert.throws(()=>initialize({objective:'核验',groups:[{title:'组',items:[{title:'检查',depends:[d]}]}]}),/修正/);
  assert.throws(()=>set('## 现有项目\n- [ ] 不替换',{id:'01',state:'done',proof:'test'}),/只读/);
  const one=initialize({objective:'发布①验证安装'});
  assert.equal(inspect(one).total,1);
  assert.ok(inspect(one.replace('- [ ]','- [x]')).issues.length);
  assert.ok(inspect(one+one).issues.some(v=>v.startsWith('重复')));
  const done=set(one,{id:'01',state:'done',proof:'输出报告已验收'});
  assert.equal(checkpoint(inspect(done),'PROGRESS.md','complete').phase,'complete');
});
test('CLI creates a readable checklist, rejects concurrent edits, retains its backup and exports a scoped handoff',()=>{
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),'continuity-goals-case-'));
  const command=(...argv)=>JSON.parse(execFileSync(process.execPath,[script,...argv],
    {cwd:dir,stdio:['ignore','pipe','pipe'],encoding:'utf8',windowsHide:true,env:{...process.env,CODEX_HOME:dir,CODEX_THREAD_ID:sid}}));
  const sid=randomUUID(),file=path.join(dir,'PROGRESS.md');
  try{
    const first=command('init','--objective','上线①验证文件②复测');
    const initial=read(file);
    const rev=first.revision;
    assert.throws(()=>command('init','--objective','另一项①检查'));
    const args=['set','--revision',rev,'--id','01','--state','done','--proof','清单对比通过'];
    const after=command(...args);
    assert.equal(after.percent,'50%');
    assert.throws(()=>command(...args));
    const receipt=path.join(dir,'continuity-goals/backups',hash(file.toLowerCase()),'PROGRESS.md');
    assert.deepEqual(read(receipt),initial);
    const draft=command('checkpoint','--phase','active');
    assert.equal(path.basename(path.dirname(draft.file)),sid);
    assert.deepEqual(JSON.parse(read(draft.file)),draft.checkpoint);
    assert.match(draft.checkpoint.next_action,/复测/);
    assert.match(draft.checkpoint.verification.join(' '),/清单对比通过/);
    assert.equal(hash(read(file)),after.revision);
  }finally {
    if(fs.realpathSync(dir)===dir && path.dirname(dir)===os.tmpdir() && path.basename(dir).startsWith('continuity-goals-case-'))
      fs.rmSync(dir,{recursive:true});
  }
});
