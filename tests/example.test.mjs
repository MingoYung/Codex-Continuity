import test from 'node:test';
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {cpSync, mkdtempSync, readFileSync, realpathSync, rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import path from 'node:path';

const readJSON = file => JSON.parse(readFileSync(file, 'utf8'));
const root = path.resolve(import.meta.dirname, '..');
const market = path.join(root, 'continuity', 'marketplace');

test('the published goals plugin can run the README example outside the checkout', t => {
  const registry = readJSON(path.join(market, '.agents/plugins/marketplace.json'));
  const entry = registry.plugins.find(plugin => plugin.name === 'continuity-goals');
  assert.equal(entry?.source.source, 'local');
  const source = path.resolve(market, entry.source.path);
  assert.equal(source, path.join(market, 'plugins', entry.name));

  const parent = realpathSync(tmpdir());
  const sandbox = mkdtempSync(path.join(parent, 'continuity-trial-'));
  t.after(() => {
    assert.equal(path.dirname(realpathSync(sandbox)), parent);
    assert.ok(path.basename(sandbox).startsWith('continuity-trial-'));
    rmSync(sandbox, {recursive: true});
  });

  // Only the published plugin and the example travel to the isolated project.
  const plugin = path.join(sandbox, entry.name);
  cpSync(source, plugin, {recursive: true});
  const manifest = readJSON(path.join(plugin, '.codex-plugin/plugin.json'));
  assert.equal(manifest.name, entry.name);
  const cli = path.join(plugin, manifest.skills, entry.name, 'scripts/goals.mjs');
  const plan = 'examples/release.json';
  cpSync(path.join(root, plan), path.join(sandbox, plan));
  assert.equal(readJSON(path.join(sandbox, plan)).groups.length, 2);

  const file = 'local/trial/PROGRESS.md';
  const run = (...args) => JSON.parse(execFileSync(process.execPath, [cli, ...args, '--file', file], {
    cwd: sandbox,
    env: {...process.env, CODEX_HOME: path.join(sandbox, 'profile')},
    encoding: 'utf8',
    windowsHide: true,
    timeout: 10000
  }));

  run('init', '--plan', plan);
  const before = run('list');
  assert.equal(before.items.length, 4);
  assert.equal(before.percent, '0%');
  assert.equal(before.next.id, '01');
  assert.deepEqual(before.items[1].waiting, ['01']);
  const proof = 'release.json 解析成功，已核对两组任务';
  run('set', '--id', '01', '--revision', before.revision, '--state', 'done',
      '--mode', '文件检查', '--proof', proof);

  const after = run('report');
  assert.equal(after.percent, '25%');
  assert.equal(after.next.id, '02');
  assert.equal(after.counts.me, 1);
  assert.equal(run('list').items[0].proof, proof);
});
