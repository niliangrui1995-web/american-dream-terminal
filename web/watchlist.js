'use strict';

// Keep symbol and issue together, independently for favorites and visits.
// Apply the user's intent to the latest stored revision under the origin lock.
// Missing issues stay in storage but cannot follow a reused symbol.
function createLocalLists({get,put,locks,changed,notify}){
  const key='localLists';
  let catalog,canAdd,base,data,attached,edits=[],scheduled=false,persistent=true;
  const pair=id=>[id,catalog.get(id)?.securityId||null];
  const same=([a,x],[b,y])=>a===b&&x===y;
  const visible=([id,sid])=>catalog.has(id)&&(id.startsWith('i:')||!!sid&&catalog.get(id).securityId===sid);
  const valid=rows=>Array.isArray(rows)&&rows.every(r=>Array.isArray(r)&&r.length===2&&
    typeof r[0]==='string'&&(r[1]===null||typeof r[1]==='string'));
  const list=name=>data[name].filter(visible).map(([id])=>id);
  function read(){
    const value=get(key,null);
    return value?.version===1&&Number.isSafeInteger(value.revision)&&value.revision>=(base?.revision||0)&&
      valid(value.watch)&&valid(value.recent)?value:base;
  }
  function legacy(defaults){
    const saved=get('savedIssues',{}),old=get('watch',null);
    const migrate=ids=>[...new Set(Array.isArray(ids)?ids:[])].filter(id=>typeof id==='string')
      .map(id=>[id,typeof saved?.[id]==='string'?saved[id]:null]);
    return {version:1,revision:0,watch:old===null?defaults.filter(canAdd).map(pair):migrate(old),
      recent:migrate(get('recent',[]))};
  }
  const project=prior=>edits.reduce((value,edit)=>edit(value),prior);
  function install(next){
    const prior=data;
    data=next;
    if(prior&&JSON.stringify([prior.watch,prior.recent])!==JSON.stringify([data.watch,data.recent]))changed();
  }
  function commit(){
    scheduled=false;
    const current=read(),next=project(current);
    edits=[];
    base=current;
    if(!current.revision||next!==current){
      base={...next,revision:current.revision+1};
      put(key,base);
      persistent=JSON.stringify(get(key,null))===JSON.stringify(base);
      if(!persistent)notify('浏览器未保存本机自选或记录，仅本次有效');
    }
    install(base);
  }
  function edit(change){
    data=change(data);
    edits.push(change);
    if(scheduled)return;
    scheduled=true;
    if(locks?.request)locks.request('atlas.'+key,commit).catch(()=>{if(scheduled)commit()});
    else commit();
  }
  function attach(items,defaults,directoryStatus){
    catalog=items;
    // The initial profile script can predate the deferred terminal scripts.
    canAdd=id=>typeof canListIssue==='function'?canListIssue(id,catalog.get(id),directoryStatus):
      visible(pair(id))&&!catalog.get(id).identityIssue;
    base=read()||legacy(defaults);
    // Only an explicit action against the binding seen when this catalog
    // arrived may replace it. Storage events do not refresh the catalog.
    attached=data=project(base);
    if(!base.revision&&!scheduled)edit(value=>value);
  }
  function reload(){
    if(!catalog)return;
    base=read();
    install(project(base));
  }
  function replaced(){
    return [...new Set([...data.watch,...data.recent].filter(row=>catalog.has(row[0])&&!visible(row)).map(r=>r[0]))];
  }
  function promote(name,id){
    const row=pair(id),known=attached[name].find(r=>r[0]===id);
    if(!canAdd(id))return;
    edit(value=>{
      if(catalog.has(id)&&(!visible(row)||!canAdd(id)))return value;
      const prior=value[name].find(r=>r[0]===id);
      if(prior&&!same(row,prior)&&(name==='recent'||catalog.get(id)?.identityIssue||
          !known||!same(known,prior)))return value;
      const rows=[row,...value[name].filter(r=>r[0]!==id)];
      return {...value,[name]:name==='recent'?rows.slice(0,30):rows};
    });
  }
  function pin(id,remove){
    const row=pair(id);
    if(remove)edit(value=>({...value,watch:value.watch.filter(r=>!same(r,row))}));
    else promote('watch',id);
    return list('watch');
  }
  function visit(id){
    if(id)promote('recent',id);
    else{
      const known=new Map(data.recent.filter(visible));
      edit(value=>({...value,recent:value.recent.filter(([k,sid])=>known.get(k)!==sid)}));
    }
    return list('recent');
  }
  function order(ids){
    const rows=ids.map(pair),known=new Map(rows);
    edit(value=>{
      const current=new Map(value.watch);
      const ordered=rows.filter(([id,sid])=>current.get(id)===sid);
      let i=0;
      return {...value,watch:value.watch.map(r=>known.get(r[0])===r[1]?ordered[i++]:r)};
    });
    return list('watch');
  }
  return {attach,reload,list,replaced,pin,visit,order,persistent:()=>persistent};
}

// Reorder a copy of the visible list. Never change a filtered or stale watchlist.
function moveWatchItem(ids, id, to) {
  const from = ids.indexOf(id);
  if (from < 0 || !Number.isInteger(to) || to < 0 || to >= ids.length || to === from) return null;
  const next = ids.slice();
  next.splice(from, 1);
  next.splice(to, 0, id);
  return next;
}

// The insertion slot is measured before removing the dragged row.
function watchDropIndex(from, hover, offset) {
  const after = Math.abs(offset) < 2 ? hover > from : offset > 0;
  const slot = hover + Number(after);
  return slot > from ? slot - 1 : slot;
}

function setupWatchlist(list, commit) {
  const menu = document.createElement('div');
  menu.id = 'watchMenu';
  menu.className = 'popup';
  menu.setAttribute('role', 'menu');
  menu.tabIndex = -1;
  menu.hidden = true;
  const arrow = '<svg width="16" height="16" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 3h12M5 11l5-5 5 5M10 6v11"/></svg>';
  menu.innerHTML =
    '<div class="watchCaption"><strong></strong><span class="ellipsis"></span></div>' +
    '<button type="button" role="menuitem" data-edge="top">' + arrow + '置顶</button>' +
    '<button type="button" role="menuitem" data-edge="bottom">' + arrow + '置底</button>' +
    '<div class="watchSortHint" hidden>操作后保存当前显示顺序</div>';
  const badge = document.createElement('div');
  badge.id = 'watchDrag';
  badge.hidden = true;
  badge.setAttribute('aria-hidden', 'true');
  document.body.append(menu, badge);

  const buttons = [...menu.querySelectorAll('button')];
  let active = false, sorted = false, rows = [], target = null, drag = null, mark = null;
  let ignoreClick = false, frame = 0;
  const rowFor = el => active && el.closest('.listRow') || null;
  function closeMenu(focus = false) {
    if (!target) return;
    target.classList.remove('watchTarget');
    target.setAttribute('aria-expanded', 'false');
    menu.hidden = true;
    if (focus) target.focus({preventScroll:true});
    target = null;
  }
  function openMenu(row, x, y) {
    closeMenu();
    const i = rows.indexOf(row);
    if (i === -1) return;
    target = row;
    const symbol = row.dataset.id.slice(2);
    row.classList.add('watchTarget');
    row.setAttribute('aria-expanded', 'true');
    menu.querySelector('strong').textContent = symbol;
    menu.querySelector('span').textContent = row.querySelector('small').textContent;
    menu.querySelector('.watchSortHint').hidden = !sorted;
    menu.setAttribute('aria-label', symbol + ' 自选排序');
    buttons[0].disabled = i === 0;
    buttons[1].disabled = i === rows.length - 1;
    menu.hidden = false;
    menu.style.left = Math.max(6, Math.min(x, innerWidth - menu.offsetWidth - 6)) + 'px';
    menu.style.top = Math.max(6, Math.min(y, innerHeight - menu.offsetHeight - 6)) + 'px';
    (buttons.find(b => !b.disabled) || menu).focus({preventScroll:true});
  }
  function move(row, to) {
    if (!active || !list.contains(row)) return;
    const id = row.dataset.id, ids = rows.map(r => r.dataset.id);
    const next = moveWatchItem(ids, id, to);
    if (!next) return;
    closeMenu();
    if (!commit(next, id, to)) return;
    const moved = rows[to];
    moved.focus({preventScroll:true});
    moved.scrollIntoView({block:'nearest'});
  }
  menu.addEventListener('click', e => {
    const action = e.target.closest('button');
    if (target && action && !action.disabled) move(target, action.dataset.edge === 'top' ? 0 : rows.length - 1);
  });
  list.addEventListener('contextmenu', e => {
    const row = rowFor(e.target);
    if (!row || e.target.closest('[data-pin]')) return;
    e.preventDefault();
    if (drag?.moving) return;
    if (drag) ignoreClick = true;
    endDrag();
    openMenu(row, e.clientX, e.clientY);
  });
  list.addEventListener('keydown', e => {
    const row = rowFor(e.target);
    if (!row || drag) return;
    if (e.key === 'ContextMenu' || (e.shiftKey && e.key === 'F10')) {
      e.preventDefault();
      const box = row.getBoundingClientRect();
      openMenu(row, box.left + 32, box.top + box.height / 2);
    } else if (e.ctrlKey && !e.altKey && !e.metaKey) {
      const i = rows.indexOf(row);
      const to = {ArrowUp:i - 1, ArrowDown:i + 1, Home:0, End:rows.length - 1}[e.key];
      if (Number.isInteger(to)) { e.preventDefault(); move(row, to); }
    }
  });
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape' && (drag || target)) {
      e.preventDefault();
      e.stopPropagation();
      endDrag();
      closeMenu(true);
    } else if (target && ['ArrowDown','ArrowUp','Home','End'].includes(e.key)) {
      e.preventDefault();
      const choices = buttons.filter(b => !b.disabled);
      if (!choices.length) return;
      const i = e.key === 'Home' ? 0 : e.key === 'End' ? choices.length - 1 :
        (choices.indexOf(document.activeElement) + (e.key === 'ArrowUp' ? -1 : 1) + choices.length) % choices.length;
      choices[i].focus();
    } else if (target && e.key === 'Tab') closeMenu(true);
  }, true);
  document.addEventListener('pointerdown', e => {
    ignoreClick = false;
    if (!menu.contains(e.target)) closeMenu();
  }, true);
  document.addEventListener('focusin', e => {
    if (!menu.contains(e.target)) closeMenu();
  });
  // A drag can finish above a row or the remove icon. Consume its synthesized
  // click before the normal chart selection handler sees it.
  document.addEventListener('click', e => {
    if (!ignoreClick || e.detail === 0) return;
    ignoreClick = false;
    e.preventDefault();
    e.stopImmediatePropagation();
  }, true);

  function clearMark() {
    mark?.classList.remove('watchBefore', 'watchAfter');
    mark = null;
  }
  function endDrag() {
    if (!drag) return;
    const state = drag;
    drag = null;
    clearTimeout(state.timer);
    cancelAnimationFrame(frame);
    frame = 0;
    clearMark();
    state.row.classList.remove('watchMoving');
    badge.hidden = true;
    if (state.row.hasPointerCapture(state.pointer)) state.row.releasePointerCapture(state.pointer);
  }
  function position() {
    const d = drag, box = list.getBoundingClientRect();
    const inside = d.x >= box.left && d.x < box.right && d.y >= box.top && d.y < box.bottom;
    d.to = -1;
    clearMark();
    if (inside) {
      const row = document.elementFromPoint(d.x, d.y)?.closest('.listRow');
      const i = rows.indexOf(row);
      if (i < 0) d.to = rows.length - 1;
      else {
        const r = row.getBoundingClientRect();
        d.to = watchDropIndex(d.from, i, d.y - r.top - r.height / 2);
      }
      if (d.to !== d.from) {
        mark = rows[d.to];
        mark.classList.add(d.to < d.from ? 'watchBefore' : 'watchAfter');
      }
    }
    badge.textContent = d.row.dataset.id.slice(2) + (inside ? ' · 第 ' + (d.to + 1) + ' 位' : ' · 松开取消');
    badge.style.left = Math.max(6, Math.min(d.x + 14, innerWidth - badge.offsetWidth - 6)) + 'px';
    badge.style.top = Math.max(6, d.y - 40) + 'px';
    // Keep scrolling when the pointer rests near either edge of a long list.
    const dy = inside ? Math.max(0, d.y - box.bottom + 34) - Math.max(0, box.top + 34 - d.y) : 0;
    if (dy && !frame) frame = requestAnimationFrame(() => {
      frame = 0;
      if (drag !== d || d.to < 0) return;
      const before = list.scrollTop;
      list.scrollTop += Math.sign(dy) * Math.ceil(Math.abs(dy) / 4);
      if (list.scrollTop !== before) position();
    });
  }
  list.addEventListener('pointerdown', e => {
    const row = rowFor(e.target);
    if (!row || !e.isPrimary || e.button !== 0 || e.target.closest('[data-pin]') || drag) return;
    const touch = e.pointerType === 'touch';
    const d = drag = {row, pointer:e.pointerId, x:e.clientX, y:e.clientY, from:rows.indexOf(row),
      movable:rows.length > 1 && (!touch || !!e.target.closest('.logo') || list.classList.contains('watchEditing'))};
    row.setPointerCapture(e.pointerId);
    if (touch) d.timer = setTimeout(() => {
      if (d !== drag || d.moving) return;
      ignoreClick = true;
      endDrag();
      openMenu(row, d.x, d.y);
    }, 550);
  });
  list.addEventListener('pointermove', e => {
    if (!drag || drag.pointer !== e.pointerId) return;
    if (!drag.moving) {
      if (Math.hypot(e.clientX - drag.x, e.clientY - drag.y) < 6) return;
      clearTimeout(drag.timer);
      if (!drag.movable) return endDrag();
      drag.moving = ignoreClick = true;
      drag.row.classList.add('watchMoving');
      badge.hidden = false;
    }
    drag.x = e.clientX;
    drag.y = e.clientY;
    position();
  });
  list.addEventListener('pointerup', e => {
    if (!drag || drag.pointer !== e.pointerId) return;
    const d = drag;
    if (d.moving) {
      d.x = e.clientX;
      d.y = e.clientY;
      position();
    }
    endDrag();
    if (d.moving && d.to >= 0) move(d.row, d.to);
  });
  for (const event of ['pointercancel','lostpointercapture']) {
    list.addEventListener(event, e => { if (drag?.pointer === e.pointerId) endDrag(); });
  }
  list.addEventListener('scroll', () => closeMenu());
  for (const event of ['blur','resize']) {
    window.addEventListener(event, () => { endDrag(); closeMenu(); });
  }
  return function refresh(enabled, editing, columnSort) {
    endDrag();
    closeMenu();
    active = enabled;
    sorted = columnSort;
    rows = active ? [...list.querySelectorAll('.listRow')] : [];
    list.classList.toggle('watchOrder', active);
    list.classList.toggle('watchEditing', active && editing);
    for (const row of rows) {
      row.setAttribute('aria-haspopup', 'menu');
      row.setAttribute('aria-keyshortcuts', 'Shift+F10 Control+ArrowUp Control+ArrowDown Control+Home Control+End');
      row.title += ' · 拖动排序，右键置顶或置底';
    }
  };
}
