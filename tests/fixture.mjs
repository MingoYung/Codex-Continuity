// Local UI fixture. The host is a real button with sibling action buttons and a separate timer span.
// No live account, app automation or debug connection is involved.
export function pageMarkup() {
  return '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'+
  '<meta name="viewport" content="width=device-width,initial-scale=1"><title>目标栏 · 交互预览</title><style>'+
  'body{margin:0;background:radial-gradient(ellipse 70% 125% at 11% 85%,#414254,transparent),linear-gradient(130deg,#191b21,#252632 65%,#1f2730);'+
  'font:14px/1.5 "Segoe UI","Microsoft YaHei UI",sans-serif;color:#f1f1f5;--color-background-primary:#262731;--color-text:#f1f1f5;--color-text-primary:#eeeef4}'+
  '*{box-sizing:border-box}main{width:min(760px,calc(100% - 24px));margin:auto;min-height:100dvh;display:flex;flex-direction:column;justify-content:end;padding-bottom:16px}'+
  '.railtop{margin:0 4px -12px;border:1px solid #ffffff17;border-radius:17px 17px 0 0;background:#3c3c4ce8;overflow:hidden;padding-bottom:13px}'+
  '.row{display:flex;align-items:center;min-width:0;justify-content:space-between;gap:7px;padding:2px 10px}button{color:inherit;font:inherit;border:0;background:none;padding:0;cursor:pointer}'+
  '.heading{display:flex;align-items:center;gap:7px;min-width:0;flex:1;text-align:start;min-height:32px}.heading>div{display:flex;align-items:center;min-width:0;flex:1;overflow:hidden}'+
  '.heading span:not(.truncate-text){flex:none} .truncate-text{overflow:hidden;white-space:nowrap;min-width:0;text-overflow:ellipsis;opacity:.72;margin-left:5px}'+
  '.timer{opacity:.75;margin-left:6px;font-variant-numeric:tabular-nums}.controls{flex:none;display:flex;gap:2px}.controls button{width:26px;height:28px;display:grid;place-items:center;opacity:.75;border-radius:7px}.controls button:hover{background:#ffffff15}'+
  'svg{width:15px;height:15px;display:block;fill:none;stroke:currentColor;stroke-width:1.45;stroke-linecap:round;stroke-linejoin:round}'+
  'footer{background:#41414f;border:1px solid #ffffff1c;border-radius:18px;padding:13px 14px 12px;z-index:1}footer>span{opacity:.55}footer div{margin-top:28px;font-size:13px;display:flex;align-items:center;justify-content:space-between;opacity:.86}'+
  '.preview{font-size:13px;opacity:.7;padding:10px 4px 20px;display:flex;justify-content:space-between;align-items:center;gap:10px}'+
  'body.light{background:#ededef;color:#212327;--color-background-primary:#fff;--color-text:#212327;--color-text-primary:#212327}.light .railtop,.light footer{background:#fff;border:1px solid #dedede}'+
  '@media(max-width:455px){body{font-size:13px}.row{padding-inline:6px;gap:3px}.heading{gap:4px}.controls{gap:0}.controls button{width:24px}.timer{margin-left:3px} main{width:calc(100% - 12px)}}'+
  '</style></head><body><main class="main-surface" data-app-shell-active-page="true">'+
  '<div class="preview"><span>本地交互预览　·　示例清单</span><button id="theme" type="button">切换明暗</button></div>'+
  '<div data-above-composer-conversation-id="fixture-id"></div><div data-codex-composer-root><div data-composer-rail data-composer-rail-placement="above" class="railtop">'+
  '<div data-composer-rail-item="present" data-composer-rail-placement="above"><div><div class="wrap"><div class="row">'+
  '<button type="button" class="heading"><span><svg viewBox="0 0 20 20"><circle cx="10" cy="10" r="7.8"/><circle cx="10" cy="10" r="4.3"/><path d="M10 10l7-7"/></svg></span>'+
  '<div><span class="state">进行中的目标</span><span class="truncate-text">发布资料库 1.0，按清单完成验收。①导入与校验②搜索与筛选③性能观察④无障碍检查⑤导出与备份⑥正式发布<span aria-hidden="true"> •</span></span><span class="timer">32m 17s</span></div></button>'+
  '<div class="controls"><button type="button" aria-label="清除目标"><svg viewBox="0 0 20 20"><path d="M3 6h14M8 3h4M5 6l1 11h8l1-11M8 9v5M12 9v5"/></svg></button>'+
  '<button type="button" aria-label="暂停目标"><svg viewBox="0 0 20 20"><circle cx="10" cy="10" r="7.4"/><path d="M8 7v6m4-6v6"/></svg></button>'+
  '<button type="button" aria-label="编辑目标"><svg viewBox="0 0 20 20"><path d="M4 12l9-9 4 4-9 9-5 1zM11 5l4 4"/></svg></button></div>'+
  '</div></div></div></div></div><footer><span>和 Codex 一起工作</span><div><span>＋　 完全访问</span><span>GPT-6.3 Astra Persistent　 ◉</span></div></footer></div>'+
  '</main></body></html>';
}
export function installFixture(source, id) {
  const threadNode=document.querySelector('[data-above-composer-conversation-id]');
  const obj={text:source,reads:[],activation:[],delay:0};
  window.testHost=obj;
  obj.switchTo=(next)=>{
    threadNode.setAttribute('data-above-composer-conversation-id',next);
    const context={threadId:next};
    obj.session={context,threadId:next,generation:(obj.session?.generation || 0)+1,bridge:{
      available:true,async request(method,params){
        obj.reads.push([method,params.relativePath]);
        const data=obj.text;
        if (obj.delay) await new Promise(ok=>setTimeout(ok,obj.delay));
        if (data===null) throw Error('missing');
        return {kind:'text',text:data,truncated:false};
      }
    }};
  };
  obj.switchTo(id);
  document.querySelector('#theme').onclick=()=>{document.body.classList.toggle('light');window.dispatchEvent(new Event('resize'));};
  document.querySelector('.row').addEventListener('click',e=>obj.activation.push(e.target.closest('button')?.classList.contains('heading')?'原生标题':e.target.closest('button')?.getAttribute('aria-label')));
}
// Exercise the same build adapter as the real UI bundle, including its isolated workspace reference.
export function fakeExplorer() {
  return '(()=>{class FakeSession{constructor(){return window.testHost.session}}'+
    'class Explorer extends HTMLElement{#s=new FakeSession;get adapters(){const h=this;return [{get workspaceSession(){return h.#s}},{get workspaceSession(){return h.#s}}]}}'+
    'window.__codeCodexRuntimeOwner={tagName:"goal-test-owner"}; void "explorer.preview";'+
    'customElements.define("goal-test-owner",Explorer);document.body.append(new Explorer());})();';
}
