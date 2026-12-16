export function createPanel(host, css, actions, progress) {
  const {states, pct} = progress;
  const root = host.attachShadow({mode: 'open'});
  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    return node;
  }
  function icon(type) {
    const svg = document.createElementNS('http://www.w3.org/2000/svg','svg');
    const path = document.createElementNS(svg.namespaceURI, 'path');
    svg.setAttribute('viewBox', '0 0 20 20');
    svg.setAttribute('aria-hidden','true');
    path.setAttribute('d', {
      down:'M7 5l5 5-5 5', close:'M5 5l10 10M15 5L5 15',
      reload:'M16.7 9a6.7 6.7 0 1 0-1.8 5.5M16.7 4.1V9h-5',
      done:'M3.5 10l4.1 4.1L16.5 5',
      open:'M16.5 10A6.5 6.5 0 1 1 3.5 10A6.5 6.5 0 1 1 16.5 10',
      active:'M16.5 10A6.5 6.5 0 1 1 10 3.5M10 6.7V10l2.5 1.5'
    }[type]);
    svg.append(path);
    return svg;
  }
  function button(cls, label, key, fn) {
    const b = el('button',cls);
    b.type = 'button';
    b.dataset.focus = key;
    b.setAttribute('aria-label', label);
    b.title = label;
    b.addEventListener('click',fn);
    return b;
  }
  function marker(state) {
    const m = el('span','dot');
    m.dataset.state = state;
    return m;
  }
  const shell = el('section','shell');
  shell.setAttribute('aria-label','目标与验收进度');
  root.append(el('style','',css),shell);
  let filter = 'all', model, lastKey;
  const expanded = new Set();
  function draw(next, force = false) {
    const key = JSON.stringify(next);
    if (!force && lastKey === key) return;
    const focused = root.activeElement?.dataset.focus;
    const scroll = shell.querySelector('.list')?.scrollTop || 0;
    const tabLeft = shell.querySelector('.tabs')?.scrollLeft || 0;
    model = next;
    const {data, hint, time, linked, changeable, available, waiting} = next;
    const head = el('header','head');
    head.append(el('span','title',data.total ? '验收进度' : '目标内容'));
    const frac = el('span','frac',data.total ? data.done+' / '+data.total+' 项' : data.groups.length ? data.groups.length+' 个子目标' : '');
    frac.setAttribute('role','status');
    head.append(frac,el('span','push'));
    if (time) {
      const date = new Date(time);
      const clock = date.toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit',hour12:false});
      const updated = el('span','source',(date.toDateString() === new Date().toDateString() ? '' : (date.getMonth()+1)+'/'+date.getDate()+' ')+clock+' 更新');
      updated.title = '清单保存于 '+date.toLocaleString('zh-CN');
      head.append(updated);
    }
    if (changeable && (available || linked)) {
      const b = button('small',linked?'取消与项目清单的关联':'使用本项目的 PROGRESS.md','link',actions.toggleSource);
      b.textContent = linked ? '已关联清单' : '关联清单';
      b.setAttribute('aria-pressed',String(linked));
      head.append(b);
    }
    const reload = button('icon','重新读取进度','reload',actions.reload);
    reload.append(icon('reload'));
    reload.disabled = !!waiting;
    const close = button('icon','收起目标','close',actions.close);
    close.append(icon('close'));
    head.append(reload,close);
    const children = [head];
    if (!data.counts[filter]) filter = 'all';
    if (data.total) {
      const tabs = el('div','tabs');
      tabs.setAttribute('role','group');
      tabs.setAttribute('aria-label','按状态筛选');
      for (const state of ['all','me','active','sampling','blocked','check','todo','done']) {
        const count = state === 'all' ? data.total : data.counts[state];
        if (!count) continue;
        const label = (state === 'all'?'全部':states[state])+' '+count;
        const b = button('tab',label,'tab-'+state,()=>{
          filter = state === filter ? 'all' : state;
          draw(model,true);
          const list = shell.querySelector('.list');
          if (list) list.scrollTop = 0;
        });
        if (state !== 'all') b.append(marker(state));
        b.append(label);
        b.setAttribute('aria-pressed',String(filter === state));
        tabs.append(b);
      }
      children.push(tabs);
    }
    if (hint) {
      const h = el('div','status',hint);
      h.setAttribute('role','status');
      children.push(h);
    }
    const list = el('div','list');
    list.dataset.focus = 'list';
    list.setAttribute('aria-label','子目标');
    list.setAttribute('role','region');
    list.tabIndex = 0;
    if (!data.groups.length) list.append(el('p','message',next.text));
    for (const [index,g] of data.groups.entries()) {
      if (!g.total) {
        const line = el('div','fallback');
        const num = el('span','count',String(index+1));
        line.append(num,el('span','name',g.title),el('span','count','未统计'));
        if (g.detail) line.append(el('span','note',g.detail));
        const plain = el('div');
        plain.setAttribute('role','group');
        plain.append(line);
        list.append(plain);
        continue;
      }
      const rows = filter === 'all' ? g.items : g.items.filter(t=>t.state === filter);
      if (!rows.length) continue;
      const details = el('details');
      const title = el('summary');
      const itemKey = index+'-'+g.title;
      title.dataset.focus = 'group-'+index;
      title.append(icon('down'),el('span','name',g.title));
      const bar = el('span','bar');
      const percent = pct(g.done,g.total);
      bar.setAttribute('aria-hidden','true');
      const fill = el('span','fill');
      fill.style.width = percent;
      bar.append(fill);
      title.append(bar,el('span','count',g.done+'/'+g.total),el('span','ratio',percent));
      title.setAttribute('aria-label',g.title+'，已验收 '+g.done+' 项，共 '+g.total+' 项，'+percent+(filter==='all'?'':'，筛出 '+rows.length+' 项'));
      details.append(title);
      const ul = el('ul','rows');
      for (const entry of rows) {
        const row = el('li','task');
        row.dataset.state = entry.state;
        row.append(icon(entry.state==='done'?'done':entry.state==='active'||entry.state==='sampling'?'active':'open'),
          el('span','task-title',entry.title),el('span','tag',states[entry.state] || states.todo));
        const title = row.querySelector('.task-title');
        if (entry.code && (entry.priority || entry.depends || entry.requirement || entry.proof)) {
          const prefix = el('span','task-id',entry.code+' ');
          if (entry.priority) prefix.append(el('span','priority',entry.priority+' '));
          title.prepend(prefix);
        }
        const facts = [];
        if (entry.waiting?.length) facts.push('等待 '+entry.waiting.join('、')+' 完成');
        if (entry.mode) facts.push('已验证 · '+entry.mode);
        else if (entry.requirement) facts.push('需'+entry.requirement+'验收');
        if (facts.length) row.append(el('span','note',facts.join('　')));
        if (entry.note) row.append(el('span','note',entry.note));
        if (entry.proof) row.append(el('span','note','证据　'+entry.proof));
        if (entry.corrections?.length) row.append(el('span','note','更正　'+entry.corrections.at(-1)));
        ul.append(row);
      }
      details.append(ul);
      details.open = filter !== 'all' || expanded.has(itemKey);
      details.addEventListener('toggle',()=>{
        if (!details.isConnected || filter !== 'all') return;
        if (details.open) expanded.add(itemKey);
        else expanded.delete(itemKey);
      });
      list.append(details);
    }
    children.push(list);
    shell.replaceChildren(...children);
    lastKey = key;
    list.scrollTop = scroll;
    const tabs = shell.querySelector('.tabs');
    if (tabs) tabs.scrollLeft = tabLeft;
    if (focused) (shell.querySelector('[data-focus="'+focused+'"]') || list).focus({preventScroll:true});
  }
  root.addEventListener('keydown',event=>{
    if (event.key==='Escape') {event.preventDefault();event.stopPropagation();actions.close();}
  });
  return {draw, focus(){root.querySelector('button:not(:disabled)')?.focus({preventScroll:true});}};
}
