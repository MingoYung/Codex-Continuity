import {execFileSync} from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';

// Only compare the desktop, its direct parent and the installed launcher. Never
// export command lines, tunnel settings, account details or conversation data.
const inventory=String.raw`
$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[Text.Encoding]::UTF8
$pkg=Get-AppxPackage -Name OpenAI.Codex | Select-Object -First 1
if (!$pkg) { throw 'Package unavailable' }
$app=Join-Path $pkg.InstallLocation 'app'
$session=[Diagnostics.Process]::GetCurrentProcess().SessionId
$where="SessionId=$session AND (Name='ChatGPT.exe' OR Name='Codex.exe' OR Name='code-codex-managed.exe' OR Name='code-codex.exe' OR Name='CodexLink.exe')"
$rows=@(Get-CimInstance -ClassName Win32_Process -Filter $where | ForEach-Object {
  $proc=$_
  $name=$proc.Name
  $desktop=$name -in @('ChatGPT.exe','Codex.exe')
  if ($desktop -and ($proc.ExecutablePath -ne (Join-Path $app $name) -or $proc.CommandLine -match '(?:^|\s)--type=')){return}
  $managed=$name -eq 'code-codex-managed.exe'
  $launcher=$managed -or $name -eq 'code-codex.exe'
  $ui=$null
  if ($launcher -and $proc.CommandLine -match '(?:^|\s)--ui-bundle(?:=|\s+)(?:"([^"]+)"|(\S+))'){
    $ui=if($Matches[1]){$Matches[1]}else{$Matches[2]}
  }
  [pscustomobject]@{pid=$proc.ProcessId;parent=$proc.ParentProcessId;time=([DateTimeOffset]$proc.CreationDate).ToUnixTimeMilliseconds()
    role=$(if($desktop){'desktop'}elseif($managed){'managed'}elseif($launcher){'ordinary'}else{'assistant'})
    ui=$ui;binary=$(if($launcher){$proc.ExecutablePath})}
})
ConvertTo-Json -InputObject $rows -Compress
`;
const same=(a,b)=>!!a && !!b && path.win32.normalize(a).toLowerCase()===path.win32.normalize(b).toLowerCase();

export function describeDesktop(rows,{bundle,runtime,modified,installed}){
  const desktops=rows.filter(r=>r.role==='desktop');
  if(!desktops.length)return {route:'closed',status:'未检测到本次登录的 Codex 桌面进程'};
  if(desktops.length!==1)return {route:'multiple',status:'有多个桌面进程，需按窗口核实'};
  const [app]=desktops;
  const parent=rows.find(r=>r.pid===app.parent && r.time<=app.time);
  if(parent?.role==='assistant')
    return {route:'direct',status:'专线助手直接启动了 Codex，当前窗口未加载 Code-Codex 壁纸和目标栏增强'};
  if(!['managed','ordinary'].includes(parent?.role)){
    if(rows.some(r=>['managed','ordinary'].includes(r.role)))return {route:'unknown',status:'发现启动器，无法确认是否属于当前窗口'};
    return {route:'absent',status:'未检测到 Code-Codex 启动器，无法确认当前界面'};
  }
  const managed=parent.role==='managed';
  const expected=managed?runtime:path.win32.join(path.win32.dirname(runtime),'code-codex.exe');
  if(!same(expected,parent.binary) || !same(bundle,parent.ui))
    return {route:'other',status:'当前启动器或界面包路径与本项目不匹配'};
  const route=parent.role;
  if(!installed)return {route,status:'已使用 Code-Codex，磁盘上的目标增强版本未确认'};
  if(modified>parent.time)return {route,status:'界面包在启动之后更新，当前窗口可能仍为旧版'};
  return {route,status:(managed?'受管':'普通')+'启动器使用本项目的界面包，实际显示请以窗口为准'};
}

export function runtimeStatus({bundle,runtime},installed) {
  try {
    const exe=path.join(process.env.SystemRoot,'System32/WindowsPowerShell/v1.0/powershell.exe');
    const rows=JSON.parse(execFileSync(exe,['-NoProfile','-NonInteractive','-Command',inventory],{
      encoding:'utf8',windowsHide:true,timeout:8000,stdio:['ignore','pipe','pipe']
    }).replace(/^\uFEFF/,''));
    return describeDesktop(rows,{bundle,runtime,modified:fs.statSync(bundle).mtimeMs,installed});
  } catch {
    return {route:'unknown',status:'无法核实当前启动方式，磁盘检查结果仍可用'};
  }
}
