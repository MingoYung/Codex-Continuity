// Pure functions, shared by the renderer, the local file reader and tests.
export function createProgress() {
  const states = {
    done: '已完成', active: '推进中', sampling: '采样中', me: '待本人',
    blocked: '待前置', check: '待验证', todo: '待办', unknown: '未统计'
  };
  const clean = value => String(value ?? '')
    .replace(/!?\[([^\]]*)\]\((?:[^\n()]|\([^)]*\))*\)/g, '$1')
    .replace(/[*~\x60]/g, '').replace(/\s+/g, ' ').trim();
  const status = s => {
    if (/^(?:待本人|待你|等本人|需本人|待用户|需确认|waiting for you)/i.test(s)) return 'me';
    if (/^(?:采样|观察中|监测中|sampling)/i.test(s)) return 'sampling';
    if (/^(?:阻塞|受阻|被阻|待前置|待条件|等前置|等待|blocked|waiting)/i.test(s)) return 'blocked';
    if (/^(?:待验证|待验收|待核实|待复核|待测|待实测)/.test(s)) return 'check';
    if (/^(?:推进中|进行中|执行中|处理中|运行中|in.?progress|doing|active)/i.test(s)) return 'active';
    return 'todo';
  };
  function tally(groups) {
    const counts = {};
    let done = 0, total = 0;
    for (const g of groups) {
      g.total = g.items.length;
      g.done = 0;
      for (const t of g.items) {
        if (t.state === 'done') g.done++;
        counts[t.state] = (counts[t.state] || 0) + 1;
      }
      done += g.done;
      total += g.total;
    }
    return {groups, counts, done, total};
  }
  function markdown(text) {
    if (typeof text !== 'string' || text.length > 262144) return null;
    let heading = '', group = null, fence = '', number = 0;
    const groups = [];
    const lines = text.replace(/^\uFEFF/, '').split(/\r?\n/);
    // Prefer second-level groups. Never count a summary table or a fenced example.
    const managed = /^<!-- continuity-goals v1 -->\r?\n/.test(text.replace(/^\uFEFF/, ''));
    const hasSub = lines.some(line => /^##\s+/.test(line));
    for (const [index, line] of lines.entries()) {
      const delimiter = line.match(/^\s{0,3}([\x60~]{3,})/);
      if (delimiter) {
        if (!fence) fence = delimiter[1][0];
        else if (delimiter[1][0] === fence) fence = '';
        continue;
      }
      if (fence) continue;
      const extra = line.match(/^ {2}(优先级|前置|验收方式|验证方式|证据|更正)\s+(.+)$/);
      if (extra && group?.items.length) {
        const t = group.items.at(-1), v=extra[2].trim();
        if (extra[1]==='优先级') t.priority=v;
        if (extra[1]==='前置') t.depends=v.split(/[,，、\s]+/).filter(Boolean);
        if (extra[1]==='验收方式') t.requirement=v;
        if (extra[1]==='验证方式') t.mode=v;
        if (extra[1]==='证据') t.proof=v;
        if (extra[1]==='更正') (t.corrections??=[]).push(v);
        continue;
      }
      const h = line.match(/^\s{0,3}(#{1,6})\s+(.+)$/);
      if (h) {
        if (h[1].length <= (hasSub ? 2 : 1) || !heading) {
          heading = clean(h[2].replace(/[\s　（(｜|·-]+\d+\s*\/\s*\d+.*$/, '')).slice(0, 140);
          group = null;
        }
        continue;
      }
      const m = line.match(/^\s*(?:(?:[-+*]|\d+[.)、])\s+)?(?:\[([ xX~-])\]|([☐☑✅□]))\s*(.+)$/);
      if (!m) continue;
      if (++number > 1200) return null;
      const checked = /[xX]/.test(m[1] || '') || /[☑✅]/.test(m[2] || '');
      let value = m[3].trim();
      const bold = value.match(/^\*\*([^*\n]{1,14})\*\*[\s：:]+(?=\S)/);
      const upfront = bold && status(bold[1]) !== 'todo' ? bold[1] : '';
      if (upfront) value = value.slice(bold[0].length);
      const planned = managed && value.match(/^(\d{2,5})　(.+?)　\*\*([^*]+)\*\*(?:　(.+))?$/);
      if (planned) {
        if (!group) {
          group = {title:heading || '验收清单',items:[]};
          groups.push(group);
        }
        const label = planned[3], state = checked ? 'done' : status(label);
        group.items.push({line:index+1,code:planned[1],title:planned[2].slice(0,300),
          state,note:(planned[4]||'').slice(0,650),mismatch:states[state]!==label});
        continue;
      }
      const fields = value.split(/(?:\u3000+|\t+|\s+\|\s+|\s{2,})/);
      const code = fields.length > 1 && /^\d{1,5}[.、]?$/.test(fields[0]) ? fields.shift() : '';
      let title = clean(fields.shift());
      const prefix = title.match(/^(?:【|\[|（)([^】\]）]{1,10})[】\]）]\s*/);
      const tag = clean(upfront || prefix?.[1] || fields[0] || '');
      const state = checked ? 'done' : /[~-]/.test(m[1] || '') ? 'active' : status(tag);
      if (prefix && status(tag) !== 'todo') title = title.slice(prefix[0].length);
      if (!prefix && !upfront && /^(?:✓|✔|已完成|完成|待本人|待你|待验证|待验收|待前置|待条件|受阻|阻塞|推进中|进行中|采样中|待办|未开始|done|active|in.?progress|pending|blocked)$/i.test(tag)) fields.shift();
      if (!title) continue;
      if (!group) {
        group = {title: heading || '验收清单', items: []};
        groups.push(group);
      }
      group.items.push({line:index+1,code, title: title.slice(0, 300), state, note: clean(fields.join('　')).slice(0, 650)});
    }
    const byId = new Map(groups.flatMap(g=>g.items.filter(x=>x.code).map(t=>[t.code,t])));
    for (const g of groups) for (const t of g.items) {
      t.waiting=(t.depends??[]).filter(k=>byId.get(k)?.state!=='done');
      if (t.waiting.length && ['todo','check','active'].includes(t.state)) {
        t.state='blocked';
        t.deferred=true;
      }
    }
    return groups.length ? tally(groups) : null;
  }
  function objective(text) {
    const checked = markdown(text);
    if (checked) return checked;
    const rows = String(text || '').replace(/[①-⑳]/g, '\n• ').split(/\r?\n/);
    const parts = rows.map(line => line.match(/^\s*(?:[•·\-+*]|\d{1,2}[、.．)）]|[（(]\d+[）)])\s*(\S.*)$/)?.[1])
      .filter(Boolean).slice(0, 40);
    const groups = parts.map(part => {
      const [title, ...rest] = part.split(/[：:]/);
      return {title: clean(title), detail: clean(rest.join('：')), items: []};
    });
    return tally(groups);
  }
  function summary(groups, name) {
    const data = tally(groups);
    return {...data, source: name};
  }
  function pct(done, total) {
    if (!total) return '—';
    return (done >= total ? 100 : Math.min(99, Math.round(done * 100 / total))) + '%';
  }
  return {states, markdown, objective, summary, pct};
}
