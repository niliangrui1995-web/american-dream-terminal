'use strict';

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
