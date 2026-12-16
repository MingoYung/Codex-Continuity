import fs from 'node:fs';
import path from 'node:path';
import {pathToFileURL} from 'node:url';
import {atomic,digest,hash,local,names,read,requireSafe} from './files.mjs';
import {compose} from './build.mjs';

// Capture a clean, user-selected installation locally. No program is launched.
export function selectBundle(folder,version,requested){
  requireSafe(folder);
  if(!/^\d+\.\d+\.\d+$/.test(version))throw Error('请核对 Code-Codex 的版本');
  const choices=fs.readdirSync(folder).filter(s=>s.startsWith('explorer-v'+version+'-') &&
    /^explorer-v\d+\.\d+\.\d+-(left|right)(?:-\d{1,3}px)?\.js$/.test(s));
  if(requested && choices.includes(requested))return requested;
  if(!requested && choices.length===1)return choices[0];
  throw Error('请将已确认的界面文件名传给 npm run configure -- <文件名>。可用文件 '+(choices.join('、')||'无'));
}
export function configure(requested){
  if(process.platform!=='win32'||!process.env.LOCALAPPDATA)throw Error('安装界面增强需要 Windows。离线预览可用 npm run demo');
  const target=path.join(local,'target.json');
  requireSafe(target);
  if(fs.existsSync(target))throw Error('已存在 local/target.json，保留原配置。请先核对原安装和备份。');
  const home=path.join(process.env.LOCALAPPDATA,'Programs','Code-Codex');
  const marker=path.join(home,'current-version');
  requireSafe(marker);
  const version=read(marker).toString('utf8').trim();
  const filename=selectBundle(path.join(home,'integration'),version,requested);
  const {bundle,runtime}=names({version,filename,sha256:'0'.repeat(64)});
  const sha256=digest(bundle),runtimeSHA256=digest(runtime);
  const text=read(bundle).toString('utf8');
  if(hash(text)!==sha256 || text.includes('__goalPanelCapture'))throw Error('需要原始 UTF-8 界面包，已拒绝覆盖现有增强。');
  compose(text,[]);
  if(digest(runtime)!==runtimeSHA256||digest(bundle)!==sha256)throw Error('配置期间界面包出现变化');
  atomic(target,JSON.stringify({version,filename,sha256,runtimeSHA256,sources:[]},null,2)+'\n');
  console.log('已生成 local/target.json。仅记录本地基线，请核对文件来源后运行 npm run check。');
}
if(process.argv[1] && import.meta.url===pathToFileURL(process.argv[1]).href){
  try{
    if(process.argv.length>3)throw Error('最多指定一个界面文件名');
    configure(process.argv[2]);
  }catch(err){ console.error(err.message);process.exitCode=1; }
}
