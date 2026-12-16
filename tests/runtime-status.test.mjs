import {test} from 'node:test';
import assert from 'node:assert/strict';
import {describeDesktop} from '../tools/runtime-status.mjs';

const spec={runtime:'C:/Code-Codex/versions/0.6.27/code-codex-managed.exe',
  bundle:'C:/Code-Codex/integration/goal.js',modified:1,installed:true};
const desktop={pid:33,parent:22,time:5,role:'desktop'};
const starter={pid:22,parent:11,time:3,role:'managed',binary:spec.runtime,ui:spec.bundle};

test('installed UI plus a live sync job does not imply that CodexLink used Code-Codex',()=>{
  const direct={pid:22,time:2,role:'assistant'};
  const status=describeDesktop([direct,desktop,{...starter,pid:44}],spec);
  assert.equal(status.route,'direct');
  assert.match(status.status,/未加载/);
});
test('only an exact launcher path and bundle started before the desktop qualify',()=>{
  assert.equal(describeDesktop([desktop,{...starter,ui:spec.bundle.toUpperCase()}],spec).route,'managed');
  assert.equal(describeDesktop([desktop,{...starter,binary:spec.runtime.replace('-managed',''),role:'ordinary'}],spec).route,'ordinary');
  assert.equal(describeDesktop([desktop,{...starter,ui:'D:/other.js'}],spec).route,'other');
  assert.equal(describeDesktop([desktop,{...starter,time:6}],spec).route,'unknown');
  assert.match(describeDesktop([desktop,starter],{...spec,modified:7}).status,/旧版/);
  assert.match(describeDesktop([desktop,starter],{...spec,installed:false}).status,/未确认/);
});
test('do not infer rendering when the host is absent or ambiguous',()=>{
  assert.equal(describeDesktop([],spec).route,'closed');
  assert.equal(describeDesktop([desktop],spec).route,'absent');
  assert.equal(describeDesktop([desktop,{...desktop,pid:40},starter],spec).route,'multiple');
});
