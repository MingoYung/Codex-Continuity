// Match semantics, not translated text of the objective, coordinates or React internals.
export function mountGoalDetails({progress, createPanel, css, getSession, bindings, env = window}) {
  const doc = env.document;
  const owned = 'data-local-goal';
  const itemSel = '[data-composer-rail-item="present"]';
  const hidden = '[data-app-shell-active-page="false"],[inert],[aria-hidden="true"],[hidden]';
  const visible = node => !node.closest(hidden);
  const attr = (scope, name) => [...scope.querySelectorAll('['+name+']')].filter(visible).map(n=>n.getAttribute(name));
  const normalize = text => (text || '').replace(/\s+/g,' ').trim();
  const labels = {
    edit: /^(编辑目标|編輯目標|Edit goal)$/i,
    clear: /^(清除目标|删除目标|清除目標|刪除目標|Clear goal|Delete goal)$/i,
    pause: /^(暂停目标|恢复目标|暫停目標|繼續目標|恢復目標|Pause goal|Resume goal)$/i
  };
  const tracked = new Map();
  let timer, scheduled, disposed = false;
  const controller = new AbortController();
  const options = {signal: controller.signal};
  function identify(item) {
    if (!visible(item) || !item.closest('[data-composer-rail]')) return null;
    const controls = [...item.querySelectorAll('button[aria-label]')].filter(b=>!b.closest('['+owned+']'));
    const get = kind => controls.filter(b=>labels[kind].test(b.getAttribute('aria-label').trim()));
    const edits = get('edit'), clears = get('clear');
    if (edits.length !== 1 || clears.length !== 1 || get('pause').length > 1) return null;
    const edit = edits[0];
    // Title is always a separate button from the destructive and edit actions.
    let row = edit.parentElement, button = null;
    while (row && row !== item) {
      const choices = [...row.children].filter(b=>b.tagName==='BUTTON' &&
        (!b.hasAttribute('aria-label') || b.hasAttribute('data-local-goal-title')) && !b.hasAttribute(owned) && normalize(b.textContent));
      if (row.contains(clears[0]) && choices.length === 1) { button = choices[0]; break; }
      row = row.parentElement;
    }
    if (!button || button.hasAttribute('aria-expanded') && !button.hasAttribute('data-local-goal-title')) return null;
    const bullet = [...button.querySelectorAll('span[aria-hidden="true"]')].find(n=>normalize(n.textContent)==='•');
    const objective = bullet?.parentElement ?? button.querySelector('span.truncate-text');
    if (!objective || !button.contains(objective)) return null;
    const text = normalize(objective.textContent).replace(/\s*•$/, '').trim();
    if (!text) return null;
    return {button, row, item, edit, text, raw:objective.textContent.replace(/\s*•\s*$/, '')};
  }
  function identity(item) {
    const page = item.closest('[data-app-shell-active-page="true"],main') || doc;
    const ids = new Set(attr(page, 'data-above-composer-conversation-id').filter(Boolean).map(s=>s.replace(/^local:/,'')));
    const side = [...doc.querySelectorAll('[data-app-action-sidebar-thread-active="true"]')].filter(visible);
    for (const n of side) {
      const id = n.getAttribute('data-app-action-sidebar-thread-id');
      if (id?.startsWith('local:') && !id.startsWith('local:client-new-thread:')) ids.add(id.slice(6));
    }
    const s = getSession();
    if (ids.size > 1 || !s?.context || !s.threadId || s.threadId !== s.context.threadId ||
        !s.bridge?.available || !ids.has(s.threadId)) return null;
    return s;
  }
  function makeKey(thread, value) {
    let hash = 2166136261;
    for (const c of value) hash = Math.imul(hash ^ c.codePointAt(0),16777619) >>> 0;
    return 'local-goal:md:v1:'+thread+':'+hash.toString(16);
  }
  function mount(match, session) {
    const {button, row, item, text, raw} = match;
    const id = session?.threadId, generation = session?.generation, context = session?.context;
    const binding = bindings.find(b=>b.thread === id && (!b.contains || text.toLowerCase().includes(b.contains.toLowerCase())));
    const sourceKey = makeKey(id,text);
    let linked = false;
    try { linked = !!id && env.localStorage.getItem(sourceKey)==='yes'; } catch {}
    const fallback = progress.objective(raw);
    let isOpen = false, removed = false, lastAttempt = 0, pending = false, cycle = 0;
    let candidate = null, panel;
    const actions = new AbortController();
    const original = new Map(['aria-label','aria-expanded','aria-controls','title'].map(k=>[k,button.getAttribute(k)]));
    const box = doc.createElement('div');
    box.setAttribute(owned,'detail');
    box.hidden = true;
    box.id = 'goal-details-'+Math.random().toString(36).slice(2);
    const badge = doc.createElement('span');
    badge.setAttribute(owned,'summary');
    badge.setAttribute('aria-hidden','true');
    badge.style.cssText='display:inline-flex;align-items:center;flex:none;gap:5px;white-space:nowrap;font-size:.92em;font-variant-numeric:tabular-nums;color:var(--color-text-primary,inherit);font-weight:550;pointer-events:none';
    const value = doc.createElement('span');
    const arrow = doc.createElementNS('http://www.w3.org/2000/svg','svg');
    arrow.setAttribute('viewBox','0 0 16 16');
    arrow.style.cssText='width:14px;height:14px;opacity:.8;fill:none;stroke:currentColor;stroke-width:1.65;stroke-linecap:round;stroke-linejoin:round';
    const path = doc.createElementNS(arrow.namespaceURI,'path');
    path.setAttribute('d','M3.5 10L8 5.5l4.5 4.5');
    arrow.append(path);
    badge.append(value,arrow);
    const startHint = !id ? '正在读取目标。未连接项目时仅显示目标内容。' :
      binding ? '正在读取验收进度…' : '未关联清单时只显示目标内容。';
    let state = {text: raw, data: fallback, hint:startHint, linked, changeable:!binding};
    function update() {
      const {data} = state;
      const str = data.total ? progress.pct(data.done,data.total) : '';
      if (value.textContent !== str) value.textContent = str;
      value.hidden = !str;
      arrow.style.transform = isOpen?'rotate(180deg)':'none';
      const label = (isOpen?'收起':'展开')+'目标详情'+(data.total?'，已完成 '+data.done+' / '+data.total+' 项，'+str:'');
      if (button.title !== label) button.title = label;
      const aria = label+'，'+text.slice(0,110);
      if (button.getAttribute('aria-label') !== aria) button.setAttribute('aria-label',aria);
      button.setAttribute('aria-expanded',String(isOpen));
      if (isOpen) panel.draw(state);
    }
    function same() {
      return !removed && button.isConnected && row.isConnected && box.parentNode===row.parentNode &&
        badge.parentNode===button && (!session || (identity(item)===session && session.threadId===id &&
          session.generation===generation && session.context===context)) && identify(item)?.text===text;
    }
    function show(next) {
      state = {data:fallback, changeable:!binding, linked, text:raw, ...next};
      update();
    }
    function showCandidate() {
      if (!candidate) return;
      if (binding || linked) show({data:candidate.data, time:candidate.time, available:true, hint:candidate.hint});
      else show({available:true, hint:'项目内有 PROGRESS.md，关联后按勾选项统计进度。'});
    }
    async function refresh(force=false) {
      if (!session || removed || pending || doc.hidden || (!isOpen && !binding && !linked)) return;
      const now = Date.now();
      if (!force && now - lastAttempt < (isOpen ? 3000 : binding || linked ? 8000 : 60000)) return;
      lastAttempt = now;
      const run = ++cycle;
      pending = true;
      try {
        if (!same()) return;
        const read = session.bridge.request('explorer.preview',{relativePath:binding?.file ?? 'PROGRESS.md'});
        let timeout;
        let result;
        try {
          result = await Promise.race([read,new Promise((_,reject)=>{
            timeout=env.setTimeout(()=>reject(new Error('timeout')),6500);
          })]);
        } finally {env.clearTimeout(timeout);}
        if (cycle!==run || !same()) return;
        if (result?.kind!=='text' || typeof result.text!=='string' || result.truncated || result.text.length>262144)
          throw new Error('invalid');
        let data, time, hint;
        if (binding) {
          const record = JSON.parse(result.text);
          if (record.schema!==1 || record.thread!==id || !Number.isFinite(record.mtime) || !Array.isArray(record.groups) || !record.groups.length)
            throw new Error('different goal');
          for (const g of record.groups) {
            if (typeof g.title!=='string' || !Array.isArray(g.items) || g.items.some(t=>
              typeof t.title!=='string' || !Object.hasOwn(progress.states,t.state) || typeof t.note!=='string')) throw new Error('invalid group');
          }
          data = progress.summary(record.groups, 'PROGRESS.md');
          if (!data.total) throw new Error('empty');
          time = record.mtime;
          if (record.error) hint='原清单暂时不可用，显示上次保存的记录。';
        } else {
          data = progress.markdown(result.text);
          if (!data) throw new Error('no items');
        }
        candidate = {data,time,hint};
        showCandidate();
      } catch {
        if (run!==cycle || !same()) return;
        const hint = binding || linked ? '暂时无法读取清单。请检查文件后刷新。' :
          fallback.total ? '' : '可在项目根目录的 PROGRESS.md 中按子目标列出勾选项。';
        show({hint,available:!!candidate,data:(binding||linked)&&candidate?candidate.data:fallback,time:candidate?.time});
      } finally {pending=false;}
    }
    function resize() {
      if (!isOpen || !box.isConnected) return;
      const rowBottom = row.getBoundingClientRect().bottom;
      const footer = Math.max(0,env.innerHeight-rowBottom);
      const room = Math.max(120,env.innerHeight-footer-64);
      box.style.setProperty('--room',room+'px');
      const channels = getComputedStyle(button).color.match(/[\d.]+/g);
      box.toggleAttribute('light', channels && +channels[0]*.3 + +channels[1]*.59 + +channels[2]*.11 < 135);
    }
    function toggle(open, focus) {
      isOpen = open;
      box.hidden = !open;
      if (open) {
        resize();
        if (!panel) panel=createPanel(box,css,{
          close:()=>toggle(false,true),
          toggleSource:()=>{
            linked = !linked;
            try {
              if (linked) env.localStorage.setItem(sourceKey,'yes');
              else env.localStorage.removeItem(sourceKey);
            } catch {}
            if (candidate) showCandidate(); else {show({hint:'已取消关联。'}); refresh(true);}
          },
          reload:()=>refresh(true)
        },progress);
      }
      update();
      if (open) { refresh(true); if (focus) panel.focus(); }
      else if (focus) button.focus({preventScroll:true});
    }
    function destroy() {
      if (removed) return;
      removed = true;
      cycle++;
      actions.abort();
      badge.remove();
      box.remove();
      button.removeAttribute('data-local-goal-title');
      for (const [key,v] of original) {
        if (v==null) button.removeAttribute(key); else button.setAttribute(key,v);
      }
    }
    try {
      row.before(box);
      button.append(badge);
      button.dataset.localGoalTitle = '';
      button.setAttribute('aria-controls',box.id);
      button.addEventListener('click',event=>{
        if (button.disabled || event.altKey || event.ctrlKey || event.metaKey) return;
        try {
          if (!same()) {destroy();return;}
          toggle(!isOpen, event.detail===0);
          event.preventDefault();
          event.stopImmediatePropagation();
        } catch { destroy(); }
      }, {capture:true,signal:actions.signal});
      button.addEventListener('keydown',event=>{
        if (event.key==='Escape' && isOpen) {event.preventDefault();event.stopPropagation();toggle(false,true);}
      },{signal:actions.signal});
      update();
      if (session && (binding || linked)) refresh(true);
    } catch {destroy();return null;}
    return {button,text,session,generation,context,box,badge,destroy,resize,refresh,
      matches:(m,s)=>!removed && m.text===text && m.button===button && s===session &&
        session?.generation===generation && session?.context===context && session?.threadId===id &&
        box.parentNode===row.parentNode && badge.parentNode===button};
  }
  function scan() {
    if (disposed || doc.hidden) return;
    const current = new Set();
    try {
      for (const item of doc.querySelectorAll(itemSel)) {
        const found = identify(item);
        if (!found) continue;
        const session=identity(item);
        current.add(item);
        const prev=tracked.get(item);
        if (prev && prev.matches(found,session)) continue;
        prev?.destroy();
        tracked.delete(item);
        const view=mount(found,session);
        if (view) tracked.set(item,view);
      }
    } catch {current.clear();}
    for (const [item,v] of tracked) if (!current.has(item)) {v.destroy();tracked.delete(item);}
  }
  function schedule() {
    if (!scheduled && !disposed) scheduled=env.requestAnimationFrame(()=>{scheduled=0;scan();});
  }
  const targets = itemSel+',[data-composer-rail],[data-above-composer-conversation-id]';
  const observer = new MutationObserver(records=>{
    for (const mutation of records) {
      if (mutation.type==='attributes' || mutation.target.parentElement?.closest(itemSel)) { schedule();return; }
      for (const n of [...mutation.addedNodes,...mutation.removedNodes]) {
        if (n.nodeType===1 && (n.matches(targets)||n.querySelector(targets))) {schedule();return;}
      }
    }
  });
  observer.observe(doc,{subtree:true,childList:true,attributes:true,attributeFilter:['data-composer-rail-item',
    'data-app-shell-active-page','data-app-action-sidebar-thread-active','data-above-composer-conversation-id']});
  function tick() {
    if (doc.hidden || disposed) return;
    scan();
    for (const view of tracked.values()) view.refresh();
  }
  timer=env.setInterval(tick,2000);
  env.addEventListener('resize',()=>{for(const v of tracked.values())v.resize();},options);
  doc.addEventListener('visibilitychange',tick,options);
  function stop() {
    if (disposed) return;
    disposed=true;
    controller.abort();
    observer.disconnect();
    env.clearInterval(timer);
    env.cancelAnimationFrame(scheduled);
    for (const v of tracked.values()) v.destroy();
    tracked.clear();
  }
  env.addEventListener('pagehide',e=>{if(!e.persisted)stop();},options);
  scan();
  return stop;
}
