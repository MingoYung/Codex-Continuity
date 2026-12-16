import {before,after,test} from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import {browser,pageFor,shot} from './browser.mjs';
import {installFixture,pageMarkup,fakeExplorer} from './fixture.mjs';
import {demoHTML,demoData} from '../tools/demo.mjs';
import {candidate,cfg,read,binding} from '../tools/files.mjs';
import {rendererCode,compose} from '../tools/build.mjs';
import {snapshot} from '../tools/sync.mjs';
let b;
before(async()=>{ b=await browser(); });
after(async()=>{ await b?.close(); });
const id='fixture-id';
const bind=[{thread:id,contains:'资料库',file:'checklist.json'}];
async function setup(source, bindings=bind, thread=id) {
  const p=await pageFor(b,pageMarkup());
  const setupScript='('+installFixture.toString()+')(null,"fixture-id");';
  await p.addScriptTag({content:setupScript});
  await p.evaluate(([data,i])=>{testHost.text=data;testHost.switchTo(i);},[source,thread]);
  await p.addScriptTag({content:compose(fakeExplorer(),bindings)});
  return p;
}
async function finish(p) {
  assert.deepEqual(p.failures,[]);
  await p.context().close();
}
test('real composed Code-Codex bundle loads offline, no workspace degrades to objective details',async t=>{
  if (!fs.existsSync(candidate)) return t.skip('build a local candidate to run');
  const p=await pageFor(b,pageMarkup());
  await p.addScriptTag({content:read(candidate).toString()});
  await p.locator('[data-local-goal-title]').click();
  assert.equal(await p.locator('.fallback').count(),6);
  assert.ok(await p.evaluate(()=>window.__codeCodexRuntimeOwner?.tagName?.startsWith('code-codex-')));
  await finish(p);
});
test('title toggle preserves input position and all original actions, including after remove',async()=>{
  const p=await setup(JSON.stringify(demoData()));
  const heading=p.locator('.heading');
  const footer=p.locator('footer');
  await p.getByText('35%',{exact:true}).first().waitFor();
  const y=(await footer.boundingBox()).y;
  await heading.click();
  await p.locator('details').first().waitFor();
  assert.equal(await p.locator('details').count(),6);
  assert.equal(await p.locator('li.task').count(),46);
  assert.ok(Math.abs((await footer.boundingBox()).y-y)<1);
  await p.locator('.controls button').nth(2).click();
  await p.locator('.controls button').nth(1).click();
  await p.locator('.controls button').first().click();
  assert.deepEqual(await p.evaluate(()=>testHost.activation),['编辑目标','暂停目标','清除目标']);
  await heading.click();
  assert.equal(await heading.getAttribute('aria-expanded'),'false');
  await heading.press('Enter');
  assert.equal(await heading.getAttribute('aria-expanded'),'true');
  await p.keyboard.press('Escape');
  assert.equal(await p.evaluate(()=>document.activeElement===document.querySelector('.heading')),true);
  await p.evaluate(()=>window[Symbol.for('local.goal-details.v1')].dispose());
  assert.equal(await p.locator('[data-local-goal]').count(),0);
  assert.equal(await heading.getAttribute('aria-label'),null);
  await heading.click();
  assert.deepEqual(await p.evaluate(()=>testHost.activation.slice(-1)),['原生标题']);
  await finish(p);
});
test('test with a real external snapshot when configured, only bound relative path, filters use global ratios',async t=>{
  if (!fs.existsSync(candidate)) return t.skip('needs local sources');
  if (!cfg().sources.length) return t.skip('no external source');
  const source=cfg().sources[0];
  const record=snapshot(source);
  const p=await setup(JSON.stringify(record),[binding(source)],source.thread);
  await p.locator('.heading').click();
  const n=record.groups.flatMap(g=>g.items).filter(t=>t.state==='me').length;
  await p.locator('details').first().waitFor();
  assert.equal(await p.locator('details').count(),record.groups.length);
  const first=await p.locator('.count').first().textContent();
  if(n) {
    await p.getByRole('button',{name:'待本人 '+n,exact:true}).click();
    assert.equal(await p.locator('.task').count(),n);
    assert.equal(await p.locator('.task:visible').count(),n);
    await p.locator('[data-focus="tab-all"]').click();
    assert.equal(await p.locator('.count').first().textContent(),first);
  }
  assert.ok(await p.evaluate(file=>testHost.reads.every(([m,f])=>m==='explorer.preview' && f===file),binding(source).file));
  await finish(p);
});
test('demo wide, narrow, touch, light, keyboard and very short viewports',async()=>{
  const p=await pageFor(b,demoHTML());
  await p.locator('details').first().waitFor();
  for (const [width,height] of [[792,570],[414,740],[320,640],[560,375]]) {
    await p.setViewportSize({width,height});
    const metrics = await p.evaluate(()=>{
      const r=document.querySelector('[data-local-goal=detail]').shadowRoot;
      const tabs=r.querySelector('.tabs');
      const list=r.querySelector('.list');
      return [document.documentElement.scrollWidth, tabs.scrollWidth-tabs.clientWidth,list.scrollWidth-list.clientWidth,
         document.querySelector('footer').getBoundingClientRect().bottom, list.clientHeight];
    });
    assert.ok(metrics[0]<=width && metrics[2]<=1 && metrics[3]<=height+1 && metrics[4]>22,JSON.stringify(metrics));
    if (height>490) assert.ok(metrics[1]<2);
    if (width===792 || width===414) await shot(p,width===792?'preview':'narrow');
  }
  await p.setViewportSize({width:410,height:730});
  await p.locator('#theme').click();
  await p.getByRole('button',{name:'待本人 3'}).click();
  await shot(p,'light');
  const summary=p.locator('summary').first();
  await summary.press('Space');
  assert.equal(await p.locator('details[open]').count(),0);
  await finish(p);
  const touch=await pageFor(b,demoHTML(),{viewport:{width:385,height:775},hasTouch:true,isMobile:true});
  await touch.locator('details summary').first().tap();
  assert.ok((await touch.locator('details summary').first().boundingBox()).height>=44);
  await shot(touch,'touch');
  await finish(touch);
});
test('refresh replaces data without resetting the open group, stale and unsafe input are handled',async()=>{
  const data=demoData();
  const p=await setup(JSON.stringify(data));
  await p.locator('.heading').click();
  await p.locator('details summary').first().click();
  await p.waitForFunction(()=>document.querySelector('[data-local-goal=detail]').shadowRoot.querySelector('details').open);
  data.groups[0].items[5].state='done';
  data.groups[0].items[0].title='<img src=x onerror=alert(0)>';
  await p.evaluate(d=>testHost.text=d,JSON.stringify(data));
  await p.locator('[data-focus=reload]').click();
  await p.getByText('17 / 46 项',{exact:true}).waitFor();
  assert.equal(await p.locator('details[open]').count(),1);
  assert.equal(await p.locator('.task img').count(),0);
  assert.equal(await p.locator('.task-title').first().textContent(),data.groups[0].items[0].title);
  await p.evaluate(()=>testHost.text='{');
  await p.locator('[data-focus=reload]').click();
  await p.getByText(/暂时无法读取/).waitFor();
  assert.equal(await p.locator('li.task').count(),46);
  await p.evaluate(()=>document.querySelector('.timer').textContent='1h 20m');
  await p.waitForTimeout(80);
  assert.equal(await p.locator('details[open]').count(),1);
  assert.equal(await p.locator('[data-local-goal=summary]').count(),1);
  await finish(p);
});
test('linked project shows Chinese acceptance details, blockers and corrections as plain text', async()=>{
  const text=['<!-- continuity-goals v1 -->','# 交接验证','## 环境与启动',
    '- [x] 01　对照工程文件　**已完成**','  优先级 P0','  验证方式 文件校验','  证据 SHA-256 摘要一致',
    '- [ ] 02　验证设备上电恢复　**待本人**','  优先级 P1','  验收方式 实机','  更正 仅演练通过，等待实测',
    '- [ ] 03　连续采样并检查结果　**待办**','  优先级 P1','  前置 02','  验收方式 实机'].join('\n');
  const p=await setup(text,[]);
  await p.locator('.heading').click();
  await p.locator('[data-focus=link]').click();
  await p.getByText('1 / 3 项').waitFor();
  await p.locator('.list summary').click();
  const tasks=p.locator('li.task');
  assert.equal(await tasks.count(),3);
  assert.match(await tasks.nth(0).textContent(),/01 P0 .*SHA-256 摘要一致/);
  assert.match(await tasks.nth(1).textContent(),/需实机验收.*仅演练通过/);
  assert.match(await tasks.nth(2).textContent(),/待前置.*等待 02 完成/);
  await shot(p,'continuity-goals');
  await p.setViewportSize({width:360,height:700});
  await p.locator('[data-focus=tab-blocked]').click();
  assert.equal(await tasks.count(),1);
  assert.equal(await tasks.first().evaluate(el=>el.scrollWidth<=el.clientWidth+1),true);
  await shot(p,'continuity-goals-narrow');
  await finish(p);
});
test('generic workspaces opt in, then refresh on file changes without cross-goal leakage',async()=>{
  const p=await setup('## 设计\n- [x] 体验\n- [ ] 复测',[]);
  await p.locator('.heading').click();
  await p.locator('[data-focus=link]').click();
  await p.getByText('1 / 2 项').waitFor();
  await p.evaluate(()=>{testHost.text='## 设计\n- [x] 体验\n- [x] 复测';});
  await p.getByText('2 / 2 项').waitFor({timeout:7500});
  await p.evaluate(()=>document.querySelector('.truncate-text').firstChild.textContent='新目标。①评审②调整');
  await p.locator('[data-local-goal=detail]').waitFor({state:'hidden'});
  await p.locator('.heading').click();
  assert.equal(await p.locator('li.task').count(),0);
  assert.equal(await p.locator('.fallback').count(),2);
  await finish(p);
});
test('ignore late responses during navigation and restore original behavior on markup change', async()=>{
  const p=await pageFor(b,pageMarkup());
  await p.addScriptTag({content:'('+installFixture.toString()+')('+JSON.stringify(JSON.stringify(demoData()))+',"fixture-id");testHost.delay=150;'});
  await p.addScriptTag({content:rendererCode()+'window.stopGoal=mountGoalDetails({progress:createProgress(),createPanel,css:styles,getSession:()=>testHost.session,bindings:'+JSON.stringify(bind)+'})'});
  await p.locator('.heading').click();
  await p.evaluate(()=>{testHost.switchTo('different-task');testHost.text=null;});
  await p.waitForTimeout(270);
  assert.equal(await p.locator('li.task').count(),0);
  assert.equal(await p.locator('[data-local-goal=summary]').textContent(),'');
  await p.evaluate(()=>document.querySelector('.controls button').remove());
  await p.locator('[data-local-goal=summary]').waitFor({state:'detached'});
  await p.locator('.heading').click();
  assert.deepEqual(await p.evaluate(()=>testHost.activation),['原生标题']);
  await finish(p);
});
