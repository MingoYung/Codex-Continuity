import path from 'node:path';
import vm from 'node:vm';
import {pathToFileURL} from 'node:url';
import {createProgress} from '../src/progress.mjs';
import {createPanel} from '../src/panel.mjs';
import {mountGoalDetails} from '../src/renderer.mjs';
import {baseDir,dist,cfg,read,original,hash,candidate,binding,output} from './files.mjs';

export function rendererCode() {
  const css=read(path.join(baseDir,'src/goal.css')).toString('utf8');
  return [createProgress,createPanel,mountGoalDetails].join('\n')+'\nconst styles='+JSON.stringify(css)+';\n';
}
// The adapter receives only the current workspace's preview capability. No new RPC, network port or global bridge.
function runExtension(sessionRefs, bindings, createProgress,createPanel,mountGoalDetails,css) {
  const key = Symbol.for('local.goal-details.v1');
  let previous, facade;
  function getSession() {
    const owner = window.__codeCodexRuntimeOwner;
    if (!owner?.tagName) return;
    const element=document.querySelector(owner.tagName);
    const s=element && sessionRefs.get(element);
    if (!s?.context || !s.bridge?.available || s.threadId!==s.context.threadId) return;
    if (s===previous && facade?.context===s.context && facade?.generation===s.generation && facade?.threadId===s.threadId) return facade;
    const {threadId, generation,context,bridge}=s;
    function valid() {
      return element.isConnected && s.context===context && s.threadId===threadId && s.generation===generation && s.bridge===bridge && bridge.available;
    }
    previous=s;
    facade={threadId,generation,context,bridge:{
      get available(){return valid();},
      async request(method,{relativePath}) {
        if (method!=='explorer.preview' || (relativePath!=='PROGRESS.md' &&
            !bindings.some(b=>b.thread===threadId && b.file===relativePath)) || !valid()) throw Error('Workspace unavailable');
        const result=await bridge.request(method,{relativePath});
        if (!valid()) throw Error('Workspace changed');
        return result;
      }
    }};
    return facade;
  }
  window[key]?.dispose?.();
  const dispose = mountGoalDetails({progress:createProgress(),createPanel,css,getSession,bindings});
  window[key]={dispose,version:'1.1.0'};
}
export function compose(source,bindings) {
  // One typed session field is shared by both host controllers. Require a unique initializer.
  // The installed build contains user layout changes. Keep every other byte of it intact.
  const ids=[...source.matchAll(/get workspaceSession\(\)\{return [\w$]+\.(#[\w$]+)\}/g)].map(m=>m[1]);
  if (ids.length<2 || new Set(ids).size!==1 || !source.includes('explorer.preview') ||
      !source.includes('window.__codeCodexRuntimeOwner') || source.includes('__goalPanelCapture')) throw Error('不支持的文件树接口，未安装');
  const id=ids[0];
  const matches=[...source.matchAll(/(#[\w$]+)=(new [\w$]+);/g)].filter(m=>m[1]===id);
  if (matches.length!==1) throw Error('无法唯一定位工作区会话');
  const [full,field,init]=matches[0];
  const edit=field+'=__goalPanelCapture(this,'+init+');';
  const body=source.replace(full,()=>edit);
  if (body.replace(edit,()=>full)!==source) throw Error('原包核对失败');
  const start='"use strict";\n(()=>{\nconst __goalPanelSessions = new WeakMap();\n'+
    'function __goalPanelCapture(host, session){__goalPanelSessions.set(host,session);return session;}\n';
  const end='\n;try {(()=>{\n'+rendererCode()+'\n('+runExtension.toString()+')(__goalPanelSessions,'+
    JSON.stringify(bindings)+',createProgress,createPanel,mountGoalDetails,styles);\n})();}catch{console.warn("目标详情暂不可用，已保留原生目标栏。");}\n})();\n';
  const result=start+body+end;
  new vm.Script(result,{filename:'goal-details-integration.js'});
  if (Buffer.byteLength(result)>16*1024*1024) throw Error('超过启动器界面包上限');
  return result;
}
export function build() {
  const c=cfg(), data=original(c);
  const source=data.toString('utf8');
  if (hash(source)!==c.sha256) throw Error('原始界面包编码不符');
  const bindings=c.sources.map(binding);
  const code=compose(source,bindings);
  output(candidate,code);
  output(path.join(dist,'goal-details.js'),rendererCode());
  const info={base:hash(data),candidate:hash(code),version:c.version};
  console.log('已构建独立候选包',info.candidate);
  return info;
}
if (process.argv[1] && import.meta.url===pathToFileURL(process.argv[1]).href) build();
