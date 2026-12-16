import test from 'node:test';
import assert from 'node:assert/strict';
import {createProgress} from '../src/progress.mjs';
import {compose} from '../tools/build.mjs';
import {fakeExplorer} from './fixture.mjs';
import {atomic,hash} from '../tools/files.mjs';
import fs from 'node:fs';
import path from 'node:path';
import os from 'node:os';
const p = createProgress();

test('count only checkboxes, not headings, summary tables or examples',()=>{
  const text=['\uFEFF# 项目 5/90','| 已完成 | 9 |','## 当前需要本人','1. 确认', '## 子标题　1 / 3',
    '- [X] 03　[核对](./check.md)　✓　已核对','- [ ] 04　[复测](data:text/html,no)　**待本人**　需要到场',
    '- [ ] 05　采集　**采样中**　等待样本','## 另一组','* [ ] 检查　**待前置**　等待条件','~~~html','- [x] 不计','~~~'].join('\r\n');
  const r=p.markdown(text);
  assert.equal(r.groups.length,2);
  assert.equal(r.groups[0].title,'子标题');
  assert.equal(r.groups[0].items[1].note,'需要到场');
  assert.equal(JSON.stringify(r).includes('data:text'),false);
  assert.deepEqual(r.counts,{done:1,me:1,sampling:1,blocked:1});
  assert.equal(p.pct(r.done,r.total),'25%');
});
test('uncertain and incomplete never report a false completion',()=>{
  assert.equal(p.pct(0,0),'—');
  assert.equal(p.pct(199,200),'99%');
  assert.equal(p.pct(1,1),'100%');
  assert.equal(p.markdown('仅文字'),null);
  assert.equal(p.markdown('x'.repeat(262145)),null);
  assert.equal(p.markdown('- [ ] 已完成但未验收').done,0);
  assert.equal(p.objective('总目标。①核实设备②联调③验收').groups.length,3);
  assert.equal(p.objective('目标\n1. 看板\n2. 筛选').groups.length,2);
  assert.equal(p.objective('目标\n☑ 文件\n☐ 服务').done,1);
  assert.equal(p.objective('无拆分').total,0);
});
test('only one qualified workspace adapter is accepted',()=>{
  const code=fakeExplorer();
  assert.match(compose(code,[]),/local\.goal-details/);
  assert.throws(()=>compose(code.replaceAll('workspaceSession','other'),[]));
  assert.throws(()=>compose(code+code,[]));
  assert.throws(()=>compose(compose(code,[]),[]));
});
test('atomic writer refuses later edits and leaves no temporary file',()=>{
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),'goal-check-'));
  const file=path.join(dir,'own-test.txt');
  try{
    atomic(file,'before');
    const stamp=fs.statSync(file).mtimeMs;
    atomic(file,'before',hash('before'));
    assert.equal(stamp,fs.statSync(file).mtimeMs);
    atomic(file,'after',hash('before'));
    assert.throws(()=>atomic(file,'bad',hash('before')));
    assert.deepEqual(fs.readdirSync(dir),['own-test.txt']);
    assert.equal(fs.readFileSync(file,'utf8'),'after');
  } finally {fs.unlinkSync(file);fs.rmdirSync(dir);}
});
