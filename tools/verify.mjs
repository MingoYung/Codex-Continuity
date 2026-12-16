import fs from 'node:fs';
import {execFileSync} from 'node:child_process';
import path from 'node:path';
import {pathToFileURL} from 'node:url';
import {baseDir,verified,output,hash,read,cfg,names,dist} from './files.mjs';
import {build} from './build.mjs';
import {demoHTML} from './demo.mjs';
import {snapshot} from './sync.mjs';

export function clientInfo(c) {
  const shell=path.join(process.env.SystemRoot,'System32/WindowsPowerShell/v1.0/powershell.exe');
  const command=[
    '[Console]::OutputEncoding=[Text.Encoding]::UTF8',
    '$app=Get-AppxPackage -Name OpenAI.Codex',
    '$bundles=@(Get-CimInstance -ClassName Win32_Process -Filter "Name=\'code-codex-managed.exe\'" | ForEach-Object { if($_.CommandLine -match \'--ui-bundle\\s+"([^"]+)"\'){ $Matches[1] } })',
    '[pscustomobject]@{version=$app.Version;path=$app.InstallLocation;bundles=$bundles}|ConvertTo-Json -Compress'
  ].join(';');
  const app=JSON.parse(execFileSync(shell,['-NoProfile','-NonInteractive','-Command',command],{encoding:'utf8',windowsHide:true}).trim().replace(/^\uFEFF/,''));
  if (!app.path || !app.version) throw Error('未识别桌面应用');
  if (app.bundles?.length && !app.bundles.some(s=>s.toLowerCase()===names(c).bundle.toLowerCase())) throw Error('当前启动路径已变化，未覆盖任何文件');
  return app;
}
export function auditApp(app) {
  const file=path.join(app.path,'app/resources/webview.asar');
  const fd=fs.openSync(file,'r');
  const get=(at,size)=>{
    const b=Buffer.alloc(size);
    if(fs.readSync(fd,b,0,size,at)!==size)throw Error('资源包读取不完整');
    return b;
  };
  try {
    const header=get(0,16), start=header.readUInt32LE(4)+8, size=header.readUInt32LE(12);
    if (size>32*1024*1024 || start<size+16) throw Error('不支持的资源包索引');
    const index=JSON.parse(get(16,size).toString('utf8'));
    let goals=0,rails=0,ids=0;
    const all=(data,parts)=>parts.every(t=>data.includes(t));
    function walk(obj) {
      for (const [k,v] of Object.entries(obj.files)) {
        if (v.files) {walk(v);continue;}
        if (!k.endsWith('.js') || v.unpacked || v.size>25*1024*1024) continue;
        const b=get(start+Number(v.offset),v.size);
        if (all(b,['composer.threadGoal.clearTooltip','composer.threadGoal.editDialog.title','composer.threadGoal.pause','thread-goal','truncate-text'])) goals++;
        if (all(b,['data-composer-rail-item','data-composer-rail-placement','DisclosureRow:','DisclosureBody:','aria-expanded'])) rails++;
        if (b.includes('data-above-composer-conversation-id')) ids++;
      }
    }
    walk(index);
    if (!goals || !rails || !ids) throw Error('桌面目标栏接口发生变化，请先复核，未安装');
    return {client:app.version,goals,rails,identity:ids>0};
  } finally {fs.closeSync(fd);}
}
export function sourceHash() {
  const inputs=['src/progress.mjs','src/renderer.mjs','src/panel.mjs','src/goal.css','tools/files.mjs',
    'tools/build.mjs','tools/configure.mjs','tools/manage.mjs','tools/sync.mjs','tools/verify.mjs','local/target.json','tests/fixture.mjs',
    'tests/browser.mjs','tools/demo.mjs','tests/renderer.test.mjs','tests/progress.test.mjs','tests/recovery.test.mjs',
    'tools/runtime-status.mjs','tests/runtime-status.test.mjs','tests/continuity.test.mjs','tests/continuity_handoff.py','continuity/marketplace/plugins/continuity-goals/skills/continuity-goals/scripts/goals.mjs',
    'continuity/marketplace/plugins/continuity-goals/skills/continuity-goals/scripts/progress.mjs'];
  return hash(inputs.map(n=>hash(read(path.join(baseDir,n)))).join('.'));
}
export function verify(){
  const c=cfg();
  const source=sourceHash();
  const app=clientInfo(c), host=auditApp(app);
  console.log('本机目标栏结构',host);
  const info=build();
  for (const s of c.sources) {
    const snap=snapshot(s);
    console.log('清单校验通过',snap.groups.length,'组',snap.groups.reduce((n,g)=>n+g.items.length,0),'项');
  }
  output(path.join(dist,'目标栏交互预览.html'),demoHTML());
  execFileSync(process.execPath,['--test','tests/*.test.mjs'],{cwd:baseDir,stdio:'inherit',windowsHide:true});
  if(source!==sourceHash()) throw Error('源文件在测试期间发生了变化');
  output(verified,JSON.stringify({...info,...host,source,checked:new Date().toISOString()},null,2));
  console.log('候选包检查通过');
}
if (process.argv[1] && import.meta.url===pathToFileURL(process.argv[1]).href)verify();
