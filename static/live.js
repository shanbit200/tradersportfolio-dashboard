// Connects mockup screens to the real API: live prices (watchlist, ticker), the Market scanner over
// every NSE/BSE share, Paper trading, Trading journal, Alerts and Backtesting.
// Setups/signals on the other screens are still sample data.

// ---------- Shared helpers ----------
window.tf = (() => {
  async function api(path, options = {}) {
    const res = await fetch(path, {
      headers: { 'Content-Type': 'application/json' },
      ...options,
    });
    const body = res.status === 204 ? null : await res.json().catch(() => null);
    if (!res.ok) {
      const d = body && body.detail;
      const errors = d && d.errors ? d.errors
        : Array.isArray(d) ? d.map((e) => `${e.loc.at(-1)}: ${e.msg}`)
        : [typeof d === 'string' ? d : `Request failed (${res.status})`];
      throw Object.assign(new Error(errors.join(' ')), { errors });
    }
    return body;
  }
  const signed = (n) => `<span class="${n > 0 ? 'up' : n < 0 ? 'down' : ''}">${n > 0 ? '+' : n < 0 ? '−' : ''}${money(Math.abs(n))}</span>`;
  const esc = (t) => String(t).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
  // created_at is UTC from the server; show it in IST.
  const utc = (iso) => new Date(/Z|[+-]\d\d:\d\d$/.test(iso) ? iso : iso + 'Z');
  const placedDay = (iso) => utc(iso).toLocaleDateString('en-IN', { day: '2-digit', month: 'short', timeZone: 'Asia/Kolkata' });
  const placedDateTime = (iso) => utc(iso).toLocaleString('en-IN', { day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit', timeZone: 'Asia/Kolkata' });
  // Candle times are already IST strings ("YYYY-MM-DDTHH:MM:SS").
  const istDay = (iso) => (iso ? new Date(iso + 'Z').toLocaleDateString('en-IN', { day: '2-digit', month: 'short', timeZone: 'UTC' }) : '');
  // Find a mockup card on a screen by its heading text.
  const cardByTitle = (screen, title) => [...document.querySelectorAll(`#${screen} section.card`)]
    .find((c) => c.querySelector('.cardhead h2')?.textContent === title);
  // Turn a mockup symbol <select> into a search box over every intraday-tradable share.
  // `onPick(stock)` runs when a listed symbol is chosen.
  function symbolPicker(id, initial, onPick) {
    const old = document.getElementById(id);
    if (!old || old.dataset.picker) return;
    const input = document.createElement('input');
    const list = document.createElement('datalist');
    list.id = `${id}-list`;
    Object.assign(input, { id, value: initial, autocomplete: 'off', placeholder: 'Search symbol or name' });
    input.setAttribute('list', list.id);
    input.dataset.picker = '1';
    old.replaceWith(input, list);
    let found = [];
    let wait = null;
    const pick = () => {
      const s = found.find((r) => r.symbol === input.value.trim().toUpperCase());
      if (s) { input.value = s.symbol; onPick?.(s); }
      return Boolean(s);
    };
    const search = async () => {
      const text = input.value.trim();
      if (!text) return;
      try {
        const r = await api(`/api/market/stocks?intraday=true&size=10&search=${encodeURIComponent(text)}`);
        if (input.value.trim() !== text) return; // typed on since
        found = r.rows;
        list.innerHTML = found.map((x) => `<option value="${esc(x.symbol)}">${esc(x.name)} · ${money(x.ltp)}</option>`).join('');
      } catch { /* prices unavailable: the symbol can still be typed and is checked on save */ }
    };
    input.addEventListener('input', () => {
      clearTimeout(wait);
      if (!pick()) wait = setTimeout(search, 250);
    });
    input.addEventListener('change', async () => { if (!pick()) { await search(); pick(); } });
  }
  return { api, signed, esc, placedDay, placedDateTime, istDay, cardByTitle, symbolPicker };
})();

// ---------- Paper trading ----------
// Orders are saved on the server and filled from stored 5-minute candles (see app/paper.py).
(() => {
  let active = [];   // PENDING + FILLED
  let history = [];  // CLOSED + EXPIRED + CANCELLED
  let summary = null;

  const { api, signed } = window.tf;
  const hhmm = (iso) => (iso ? iso.slice(11, 16) : '');
  const day = window.tf.istDay;
  const { placedDay } = window.tf;
  const STATUS_PILL = { PENDING: 'gold', FILLED: 'green', CLOSED: '', EXPIRED: '', CANCELLED: '' };
  const REASON = { TARGET: ['Target', 'green'], STOP: ['Stop', 'red'], EOD: ['15:15 exit', ''] };

  function openPnl(o) {
    if (o.status !== 'FILLED' || o.last_price == null) return null;
    return (o.last_price - o.fill_price) * o.qty * (o.side === 'BUY' ? 1 : -1);
  }

  // Replaces the mockup's in-memory table; render() calls this too.
  window.orderTable = function () {
    if (!active.length) {
      return '<div class="empty">No active orders. Use the order ticket to create one.</div>';
    }
    return table(
      ['#', 'Symbol', 'Side', 'Qty', 'Entry', 'Stop', 'Target', 'Fill', 'Open P&L', 'Status', ''],
      active.map((o) => {
        const p = openPnl(o);
        return [
          o.id,
          `<b>${o.symbol}</b>`,
          pill(o.side, o.side === 'BUY' ? 'green' : 'red'),
          o.qty,
          money(o.entry),
          money(o.stop),
          money(o.target),
          o.fill_price != null ? `${money(o.fill_price)}<br><span class="muted">${day(o.fill_time_ist)} ${hhmm(o.fill_time_ist)}</span>` : '<span class="muted">—</span>',
          p == null ? '<span class="muted">—</span>' : signed(p),
          pill(o.status, STATUS_PILL[o.status]),
          o.status === 'PENDING' ? `<button class="link" onclick="cancel(${o.id})">Cancel</button>` : '',
        ];
      }),
    );
  };

  function historyTable() {
    if (!history.length) {
      return '<div class="empty">No closed trades yet. Fills are matched against stored 5-minute candles.</div>';
    }
    return table(
      ['#', 'Date', 'Symbol', 'Side', 'Qty', 'Fill', 'Exit', 'Result', 'Net P&L'],
      history.map((o) => {
        const r = REASON[o.exit_reason];
        return [
          o.id,
          day(o.exit_time_ist || o.fill_time_ist) || placedDay(o.created_at),
          `<b>${o.symbol}</b>`,
          pill(o.side, o.side === 'BUY' ? 'green' : 'red'),
          o.qty,
          o.fill_price != null ? `${money(o.fill_price)} <span class="muted">${hhmm(o.fill_time_ist)}</span>` : '<span class="muted">—</span>',
          o.exit_price != null ? `${money(o.exit_price)} <span class="muted">${hhmm(o.exit_time_ist)}</span>` : '<span class="muted">—</span>',
          r ? pill(r[0], r[1]) : pill(o.status === 'EXPIRED' ? 'Not filled' : 'Cancelled'),
          o.pnl != null ? signed(o.pnl) : '<span class="muted">—</span>',
        ];
      }),
    );
  }

  function cardSub(title) {
    return [...document.querySelectorAll('#paper .cardhead')]
      .find((h) => h.querySelector('h2')?.textContent === title);
  }

  function ensureExtras() {
    const head = cardSub('Simulated orders');
    if (head && !head.querySelector('[data-update-fills]')) {
      head.querySelector('p').textContent = 'Saved on the server · filled from stored 5-minute candles';
      head.insertAdjacentHTML('beforeend',
        '<button class="mini" data-update-fills onclick="updateFills()">Update fills</button>');
    }
    const grid = document.querySelector('#paper .grid.two');
    if (grid && !document.querySelector('#paperhistory')) {
      grid.insertAdjacentHTML('afterend', card('Closed trades', 'Exits at stop, target or the 15:15 square-off · net of ₹40 assumed costs',
        '<div id="paperhistory"></div>'));
    }
  }

  function setMetric(i, value, sub, cls = '') {
    const m = document.querySelectorAll('#paper .grid.four .metric')[i];
    if (!m) return;
    const v = m.querySelector('.value');
    v.innerHTML = value;
    v.className = 'value ' + cls;
    m.querySelector('.sub').textContent = sub;
  }

  function refreshView() {
    ensureExtras();
    const t = document.querySelector('#ordertable');
    if (t) t.innerHTML = orderTable();
    const h = document.querySelector('#paperhistory');
    if (h) h.innerHTML = historyTable();
    // Keep the mockup's own counter in step (used when render() rebuilds the screen).
    orders.length = 0;
    orders.push(...active);
    if (summary) {
      const s = summary;
      setMetric(0, money(s.balance), `Started at ${money(s.starting_capital)} · plus realized P&L`);
      setMetric(1, `<span id="ordercount">${s.pending + s.filled}</span>`, `${s.pending} pending · ${s.filled} filled`);
      setMetric(2, (s.realized_pnl > 0 ? '+' : s.realized_pnl < 0 ? '−' : '') + money(Math.abs(s.realized_pnl)),
        s.closed_trades ? `${s.closed_trades} closed trades · ${s.win_rate_pct}% winners` : 'No closed trades yet',
        s.realized_pnl > 0 ? 'up' : s.realized_pnl < 0 ? 'down' : '');
      setMetric(3, money(s.risk_per_trade), s.filled
        ? `Open P&L ${s.unrealized_pnl >= 0 ? '+' : '−'}${money(Math.abs(s.unrealized_pnl))}` : 'Per simulated trade');
    }
  }

  function showErrors(errors) {
    const btn = document.querySelector('#paper button.primary[onclick="place()"]');
    if (!btn) return;
    let box = document.querySelector('#oerrors');
    if (!box) {
      btn.insertAdjacentHTML('beforebegin', '<div id="oerrors" class="notice" role="alert" style="margin:0"></div>');
      box = document.querySelector('#oerrors');
    }
    box.style.display = errors.length ? 'block' : 'none';
    box.innerHTML = errors.map((e) => `<div class="down">• ${window.tf.esc(e)}</div>`).join('');
  }

  async function reload() {
    [active, history, summary] = await Promise.all([
      api('/api/paper/orders?view=active'),
      api('/api/paper/orders?view=history&limit=50'),
      api('/api/paper/summary'),
    ]);
    refreshView();
  }

  // Match active orders against stored candles, then refresh everything.
  window.updateFills = async function (quiet = false) {
    try {
      const r = await api('/api/paper/process', { method: 'POST' });
      await reload();
      if (!quiet) {
        toast(r.changed ? `${r.changed} order${r.changed > 1 ? 's' : ''} updated from candles`
          : 'No new fills. Orders fill once candles after their placement time are stored.');
      }
    } catch (e) {
      toast('Could not update paper orders: ' + e.message);
    }
  };

  window.place = async function () {
    const v = (id) => document.querySelector(id).value;
    const body = {
      symbol: v('#osymbol').trim().toUpperCase(),
      side: v('#oside'),
      qty: Number(v('#oqty')),
      entry: Number(v('#oentry')),
      stop: Number(v('#ostop')),
      target: Number(v('#otarget')),
    };
    if (!Number.isInteger(body.qty)) {
      showErrors(['Quantity must be a whole number.']);
      return;
    }
    try {
      const order = await api('/api/paper/orders', { method: 'POST', body: JSON.stringify(body) });
      showErrors([]);
      await reload();
      toast(`Simulated order #${order.id} placed (pending). No real order sent.`);
    } catch (e) {
      showErrors(e.errors || [e.message]);
      toast('Order rejected by risk checks');
    }
  };

  window.cancel = async function (id) {
    try {
      await api(`/api/paper/orders/${id}/cancel`, { method: 'POST' });
      await reload();
      toast(`Simulated order #${id} cancelled`);
    } catch (e) {
      toast('Cancel failed: ' + e.message);
    }
  };

  function fillTicket(s) {
    const set = (id, v) => { document.querySelector(id).value = v.toFixed(2); };
    const buy = document.querySelector('#oside').value === 'BUY';
    set('#oentry', s.ltp);
    set('#ostop', s.ltp * (buy ? 0.995 : 1.005));
    set('#otarget', s.ltp * (buy ? 1.01 : 0.99));
    orderRisk();
  }
  // Open the order ticket for a share (used by the scanner).
  window.tf.orderFor = (s) => {
    document.querySelector('#osymbol').value = s.symbol;
    fillTicket(s);
    showErrors([]);
    go('paper');
    document.querySelector('#osymbol').scrollIntoView({ block: 'center' });
  };

  // render() rebuilds the screen (e.g. after "Inspect"); re-apply server data afterwards.
  const originalRender = window.render;
  window.render = function (...args) {
    const r = originalRender.apply(this, args);
    window.tf.symbolPicker('osymbol', document.querySelector('#osymbol').value, fillTicket);
    refreshView();
    return r;
  };

  window.tf.symbolPicker('osymbol', document.querySelector('#osymbol').value, fillTicket);
  updateFills(true);
})();

// ---------- Trading journal ----------
// Built from closed paper trades: review each trade, keep notes, see stats and mistakes.
(() => {
  const { api, signed, esc, placedDateTime, istDay, cardByTitle } = window.tf;
  let period = 'month';
  let summary = null;
  let trades = [];
  let notes = [];
  let loaded = false;

  const REASON = { TARGET: ['Target', 'green'], STOP: ['Stop', 'red'], EOD: ['15:15 exit', ''] };
  const tradeLabel = (t) => `#${t.id} ${t.symbol} ${istDay(t.exit_time_ist)}`;

  function replaceBody(card, id) {
    let box = card.querySelector('#' + id);
    if (!box) {
      [...card.children].slice(1).forEach((n) => n.remove());
      card.insertAdjacentHTML('beforeend', `<div id="${id}"></div>`);
      box = card.querySelector('#' + id);
    }
    return box;
  }

  function setMetric(i, value, sub, cls = '', label = null) {
    const m = document.querySelectorAll('#journal .grid.four .metric')[i];
    if (!m) return;
    if (label) m.querySelector('label').textContent = label;
    m.querySelector('.value').innerHTML = value;
    m.querySelector('.value').className = 'value ' + cls;
    m.querySelector('.sub').textContent = sub;
  }

  function tradesHtml() {
    if (!trades.length) {
      return `<div class="empty">No closed paper trades ${period === 'month' ? 'this month' : 'yet'}.
        Trades appear here once paper orders fill and exit.</div>`;
    }
    const tags = summary ? summary.review_tags : [];
    return table(
      ['Date', 'Symbol', 'Side', 'Qty', 'Fill / exit', 'Result', 'Net P&L', 'Review'],
      trades.map((t) => {
        const r = REASON[t.exit_reason] || [t.exit_reason || '—', ''];
        const options = ['<option value="">Not reviewed</option>',
          ...tags.map((g) => `<option ${g === t.review ? 'selected' : ''}>${esc(g)}</option>`)].join('');
        return [
          istDay(t.exit_time_ist),
          `<b>${t.symbol}</b> <span class="muted">#${t.id}</span>`,
          pill(t.side, t.side === 'BUY' ? 'green' : 'red'),
          t.qty,
          `${money(t.fill_price)} / ${money(t.exit_price)}`,
          pill(r[0], r[1]),
          signed(t.pnl),
          `<select class="mini" aria-label="Review for trade ${t.id}" onchange="setReview(${t.id}, this.value)">${options}</select>`,
        ];
      }),
    );
  }

  function notesHtml() {
    if (!notes.length) return '<div class="sub">No notes yet.</div>';
    const byId = Object.fromEntries(trades.map((t) => [t.id, t]));
    return notes.map((n) => {
      const t = byId[n.order_id];
      const link = n.order_id ? ` · ${t ? esc(tradeLabel(t)) : `trade #${n.order_id}`}` : '';
      return `<div class="callout">
        <div class="row sub"><span>${placedDateTime(n.created_at)}${link}</span>
          <button class="link" onclick="deleteNote(${n.id})" aria-label="Delete note">Delete</button></div>
        <div style="white-space:pre-wrap;margin-top:4px">${esc(n.text)}</div></div>`;
    }).join('');
  }

  function mistakesHtml() {
    const entries = summary ? Object.entries(summary.mistakes).filter(([, n]) => n > 0) : [];
    if (!entries.length) {
      return '<div class="sub">No mistakes tagged. Use the Review column in Trade history to tag each trade.</div>';
    }
    const max = Math.max(...entries.map(([, n]) => n));
    return entries.map(([label, n]) => bar(label, Math.round((n / max) * 100), String(n))).join('');
  }

  function refreshView() {
    if (!document.getElementById('journal') || !loaded) return;

    // Period switch in the header
    const actions = document.querySelector('#journal .head .actions');
    if (actions && !document.getElementById('jperiod')) {
      actions.insertAdjacentHTML('afterbegin', `<div class="tabs" id="jperiod" role="group" aria-label="Period">
        <button type="button" data-period="month" onclick="setJournalPeriod('month')">This month</button>
        <button type="button" data-period="all" onclick="setJournalPeriod('all')">All time</button></div>`);
    }
    document.querySelectorAll('#jperiod button').forEach((b) => {
      b.classList.toggle('on', b.dataset.period === period);
      b.setAttribute('aria-pressed', b.dataset.period === period);
    });

    if (summary) {
      const s = summary;
      const label = period === 'month' ? 'This month' : 'All time';
      setMetric(0, String(s.trades), `${label} · paper trades`, '', 'Closed trades');
      setMetric(1, s.win_rate_pct == null ? '—' : s.win_rate_pct + '%', `${s.wins} winner${s.wins === 1 ? '' : 's'}`);
      setMetric(2, (s.net_pnl > 0 ? '+' : s.net_pnl < 0 ? '−' : '') + money(Math.abs(s.net_pnl)),
        'After assumed costs', s.net_pnl > 0 ? 'up' : s.net_pnl < 0 ? 'down' : '');
      setMetric(3, s.adherence_pct == null ? '—' : s.adherence_pct + '%',
        s.reviewed ? `${s.followed_plan} of ${s.reviewed} reviewed trades followed plan` : 'Review trades to measure');
    }

    const history = cardByTitle('journal', 'Trade history');
    if (history) {
      history.querySelector('.cardhead p').textContent = 'Closed paper trades · tag each one in the Review column';
      replaceBody(history, 'jtrades').innerHTML = tradesHtml();
    }

    const notesCard = cardByTitle('journal', 'Review notes');
    if (notesCard) {
      notesCard.querySelector('.cardhead p').textContent = 'Saved on the server';
      const save = notesCard.querySelector('button[onclick="addNote()"]');
      if (save && !document.getElementById('notetrade')) {
        save.insertAdjacentHTML('beforebegin', '<label class="field">Link to trade (optional)<select id="notetrade"></select></label>');
      }
      const sel = document.getElementById('notetrade');
      if (sel) {
        const keep = sel.value;
        sel.innerHTML = '<option value="">No trade</option>' +
          trades.map((t) => `<option value="${t.id}">${esc(tradeLabel(t))}</option>`).join('');
        sel.value = trades.some((t) => String(t.id) === keep) ? keep : '';
      }
      const list = document.getElementById('notes');
      if (list) list.innerHTML = notesHtml();
    }

    const mistakes = cardByTitle('journal', 'Mistake breakdown');
    if (mistakes) {
      mistakes.querySelector('.cardhead p').textContent = 'From your trade reviews';
      mistakes.querySelector('.risklist').innerHTML = mistakesHtml();
    }
  }

  async function reload() {
    try {
      [summary, trades, notes] = await Promise.all([
        api(`/api/journal/summary?period=${period}`),
        api(`/api/journal/trades?period=${period}`),
        api('/api/journal/notes'),
      ]);
      loaded = true;
      refreshView();
    } catch (e) {
      toast('Could not load the journal: ' + e.message);
    }
  }

  window.setJournalPeriod = (p) => { period = p; reload(); };

  window.setReview = async function (id, review) {
    try {
      await api(`/api/journal/trades/${id}/review`, { method: 'PUT', body: JSON.stringify({ review: review || null }) });
      summary = await api(`/api/journal/summary?period=${period}`);
      trades = trades.map((t) => (t.id === id ? { ...t, review: review || null } : t));
      refreshView();
      toast(review ? `Trade #${id} reviewed: ${review}` : `Review cleared for trade #${id}`);
    } catch (e) {
      toast('Could not save review: ' + e.message);
    }
  };

  // Replaces the mockup's in-memory note list.
  window.addNote = async function () {
    const box = document.getElementById('note');
    const text = box.value.trim();
    if (!text) { box.focus(); return; }
    const orderId = document.getElementById('notetrade')?.value;
    try {
      await api('/api/journal/notes', { method: 'POST', body: JSON.stringify({ text, order_id: orderId ? Number(orderId) : null }) });
      box.value = '';
      notes = await api('/api/journal/notes');
      refreshView();
      toast('Journal note saved');
    } catch (e) {
      toast('Could not save note: ' + e.message);
    }
  };

  window.deleteNote = async function (id) {
    if (!confirm('Delete this note? This cannot be undone.')) return;
    try {
      await api(`/api/journal/notes/${id}`, { method: 'DELETE' });
      notes = notes.filter((n) => n.id !== id);
      refreshView();
      toast('Note deleted');
    } catch (e) {
      toast('Could not delete note: ' + e.message);
    }
  };

  // Re-apply after the mockup rebuilds screens, and refresh when the journal is opened
  // (paper trades may have closed since).
  const originalRender = window.render;
  window.render = function (...args) {
    const r = originalRender.apply(this, args);
    refreshView();
    return r;
  };
  const originalGo = window.go;
  window.go = function (id) {
    originalGo(id);
    if (id === 'journal') reload();
  };

  reload();
})();

// ---------- Alerts ----------
// Rules are saved on the server and checked against stored candles (after the nightly sync,
// or with "Check now"). New signals appear under Triggered alerts and, if configured, Telegram.
(() => {
  const { api, esc, cardByTitle, placedDateTime, istDay } = window.tf;
  let rules = [];
  let options = null;
  let events = [];
  let unread = 0;

  const istTime = (iso) => `${istDay(iso)} ${iso.slice(11, 16)}`;

  // Replaces the mockup's in-memory table; render() calls this too.
  window.alertTable = function () {
    if (!rules.length) {
      return '<div class="empty">No alert rules yet. Create one with the form.</div>';
    }
    return table(
      ['Rule', 'Scope', 'Signals', 'Last check', 'Status', ''],
      rules.map((a) => [
        `<b>${esc(a.strategy_name)}</b>`,
        `${esc(a.symbol)} · ${esc(a.timeframe)}`,
        a.events,
        a.last_checked_at
          ? `${esc(a.last_note || '')}<br><span class="muted">${placedDateTime(a.last_checked_at)}</span>`
          : '<span class="muted">Not checked yet</span>',
        pill(a.enabled ? 'Enabled' : 'Disabled', a.enabled ? 'green' : ''),
        `<button class="link" onclick="toggleAlert(${a.id})">${a.enabled ? 'Disable' : 'Enable'}</button>
         &nbsp;·&nbsp; <button class="link" onclick="deleteAlert(${a.id})" aria-label="Delete alert ${a.id}">Delete</button>`,
      ]),
    );
  };

  function eventsHtml() {
    if (!events.length) {
      return `<div class="empty">No signals yet. Enabled rules are checked after the nightly candle sync,
        or press Check now. Only candles after a rule was created count.</div>`;
    }
    return table(
      ['Signal candle', 'Rule', 'Scope', 'Side', 'Price', 'Stop', 'Telegram'],
      events.map((e) => [
        `${istTime(e.signal_time_ist)} ${e.read ? '' : pill('NEW', 'gold')}`,
        `<b>${esc(e.strategy_name)}</b>`,
        `${esc(e.symbol)} · ${esc(e.timeframe)}`,
        pill(e.side, e.side === 'LONG' ? 'green' : 'red'),
        money(e.price),
        money(e.stop),
        e.notified ? pill('Sent', 'green') : '<span class="muted">—</span>',
      ]),
    );
  }

  function fillSelect(id, items, valueOf, labelOf) {
    const sel = document.getElementById(id);
    if (!sel || sel.dataset.fromApi) return;
    sel.innerHTML = items.map((x) => `<option value="${esc(valueOf(x))}">${esc(labelOf(x))}</option>`).join('');
    sel.dataset.fromApi = '1';
  }

  function updateNavBadge() {
    const nav = document.querySelector('.nav[data-page="alerts"]');
    if (!nav) return;
    let badge = nav.querySelector('.nav-badge');
    if (!badge) {
      nav.insertAdjacentHTML('beforeend', '<span class="pill gold nav-badge" style="margin-left:auto;padding:1px 7px"></span>');
      badge = nav.querySelector('.nav-badge');
    }
    badge.textContent = unread;
    badge.style.display = unread ? '' : 'none';
    badge.setAttribute('aria-label', `${unread} new alert${unread === 1 ? '' : 's'}`);
  }

  function refreshView() {
    updateNavBadge();
    const t = document.getElementById('alerttable');
    if (t) t.innerHTML = alertTable();

    const rulesCard = cardByTitle('alerts', 'Alert rules');
    if (rulesCard) {
      const active = rules.filter((r) => r.enabled).length;
      rulesCard.querySelector('.cardhead p').textContent =
        `${active} of ${rules.length} enabled · checked after the nightly sync`;
      const head = rulesCard.querySelector('.cardhead');
      if (!head.querySelector('[data-check-alerts]')) {
        head.insertAdjacentHTML('beforeend', '<button class="mini" data-check-alerts onclick="checkAlerts()">Check now</button>');
      }
    }

    // Triggered alerts card, placed between the rules grid and Workspace settings.
    const grid = document.querySelector('#alerts .grid.two');
    if (grid && !document.getElementById('alertevents')) {
      grid.insertAdjacentHTML('afterend', card('Triggered alerts', '',
        '<div id="alertevents"></div>',
        '<button class="mini" data-mark-read onclick="markAlertsRead()">Mark all read</button>'));
      document.getElementById('alertevents').closest('section').style.marginBottom = '15px';
    }
    const ev = document.getElementById('alertevents');
    if (ev) {
      ev.innerHTML = eventsHtml();
      const sec = ev.closest('section');
      const head = sec.querySelector('.cardhead > div');
      let sub = head.querySelector('p');
      if (!sub) { head.insertAdjacentHTML('beforeend', '<p></p>'); sub = head.querySelector('p'); }
      sub.textContent = unread ? `${unread} new · from stored candles, not live quotes` : 'From stored candles, not live quotes';
      sec.querySelector('[data-mark-read]').style.display = unread ? '' : 'none';
    }

    const form = cardByTitle('alerts', 'Create alert');
    if (form && options) {
      form.querySelector('.cardhead p').textContent = 'Strategies with a working signal rule';
      fillSelect('astrategy', options.strategies, (s) => s.key, (s) => s.name);
      window.tf.symbolPicker('asymbol', options.symbols[0] || '');
      fillSelect('atime', options.timeframes, (s) => s, (s) => s);
      const save = form.querySelector('button.primary');
      if (save) save.textContent = 'Save alert';
    }

    // Telegram status in Workspace settings
    const settings = cardByTitle('alerts', 'Workspace settings');
    if (settings && options && !settings.querySelector('[data-telegram-row]')) {
      const on = options.telegram_configured;
      settings.querySelector('.pad').insertAdjacentHTML('beforeend', `<div class="row" data-telegram-row>
        <div><b>Alert notifications</b><p>${on ? 'New signals are sent to your Telegram chat.'
          : 'Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID to get signals on Telegram.'}</p></div>
        ${pill(on ? 'TELEGRAM ON' : 'NOT CONFIGURED', on ? 'green' : 'gold')}</div>`);
    }

    // Header button: jump to the form rather than creating with whatever is selected.
    const headerBtn = document.querySelector('#alerts .head .actions button.primary');
    if (headerBtn && !headerBtn.dataset.wired) {
      headerBtn.dataset.wired = '1';
      headerBtn.textContent = 'New alert';
      headerBtn.setAttribute('onclick', 'focusAlertForm()');
    }
  }

  async function loadEvents() {
    ({ events, unread } = await api('/api/alerts/events?limit=50'));
  }

  async function reload() {
    try {
      [rules, options] = await Promise.all([
        api('/api/alerts'),
        options ? Promise.resolve(options) : api('/api/alerts/options'),
        loadEvents(),
      ]);
      refreshView();
    } catch (e) {
      toast('Could not load alerts: ' + e.message);
    }
  }

  window.checkAlerts = async function () {
    const btn = document.querySelector('[data-check-alerts]');
    if (btn) { btn.disabled = true; btn.textContent = 'Checking…'; }
    try {
      const r = await api('/api/alerts/check', { method: 'POST' });
      await reload();
      let msg = r.rules_checked
        ? `Checked ${r.rules_checked} rule${r.rules_checked === 1 ? '' : 's'}: ${r.new_events} new signal${r.new_events === 1 ? '' : 's'}`
        : 'No enabled rules to check';
      if (r.notified) msg += ` · ${r.notified} sent to Telegram`;
      if (r.notify_error) msg += ` · ${r.notify_error}`;
      toast(msg);
    } catch (e) {
      toast('Alert check failed: ' + e.message);
    } finally {
      const b = document.querySelector('[data-check-alerts]');
      if (b) { b.disabled = false; b.textContent = 'Check now'; }
    }
  };

  window.markAlertsRead = async function () {
    try {
      await api('/api/alerts/events/read', { method: 'POST' });
      await loadEvents();
      refreshView();
    } catch (e) {
      toast('Could not mark alerts read: ' + e.message);
    }
  };

  window.focusAlertForm = function () {
    const sel = document.getElementById('astrategy');
    sel?.scrollIntoView({ behavior: 'smooth', block: 'center' });
    sel?.focus();
  };

  window.createAlert = async function () {
    const body = {
      strategy: document.getElementById('astrategy').value,
      symbol: document.getElementById('asymbol').value.trim().toUpperCase(),
      timeframe: document.getElementById('atime').value,
    };
    try {
      const rule = await api('/api/alerts', { method: 'POST', body: JSON.stringify(body) });
      rules.push({ ...rule, events: 0 });
      refreshView();
      toast(`Alert saved: ${rule.strategy_name} · ${rule.symbol} · ${rule.timeframe}. It watches candles from now on.`);
    } catch (e) {
      toast(e.message);
    }
  };

  window.toggleAlert = async function (id) {
    try {
      const rule = await api(`/api/alerts/${id}/toggle`, { method: 'POST' });
      rules = rules.map((r) => (r.id === id ? { ...r, ...rule } : r));
      refreshView();
      toast(`Alert ${rule.enabled ? 'enabled' : 'disabled'}`);
    } catch (e) {
      toast('Could not update alert: ' + e.message);
    }
  };

  window.deleteAlert = async function (id) {
    const r = rules.find((x) => x.id === id);
    const what = r ? `${r.strategy_name} · ${r.symbol} · ${r.timeframe} alert` : 'alert';
    const extra = r && r.events ? ` and its ${r.events} triggered signal${r.events === 1 ? '' : 's'}` : '';
    if (!confirm(`Delete the ${what}${extra}? This cannot be undone.`)) return;
    try {
      await api(`/api/alerts/${id}`, { method: 'DELETE' });
      await reload();
      toast('Alert deleted');
    } catch (e) {
      toast('Could not delete alert: ' + e.message);
    }
  };

  // render() rebuilds the screen (e.g. after "Inspect"); re-apply server data afterwards.
  const originalRender = window.render;
  window.render = function (...args) {
    const r = originalRender.apply(this, args);
    refreshView();
    return r;
  };
  // Refresh when the screen is opened (the nightly check may have found new signals).
  const originalGo = window.go;
  window.go = function (id) {
    originalGo(id);
    if (id === 'alerts') reload();
  };

  reload();
})();

// ---------- Backtesting ----------
(() => {
  const KEYS = {
    'Opening Range Breakout': 'orb',
    'EMA Crossover': 'ema_crossover',
    'VWAP Pullback': 'vwap_pullback',
  };
  const fmtPct = (v) => (v > 0 ? '+' : '') + v.toFixed(2) + '%';
  const UNIVERSES = [['', 'My watchlist'], [50, '50 most traded'], [100, '100 most traded'],
    [250, '250 most traded'], [500, '500 most traded']];

  // The mockup's sample figures must never be mistaken for a real result.
  function clearResults(note) {
    document.querySelectorAll('#backtest .grid.four .value').forEach((v) => { v.textContent = '—'; v.className = 'value'; });
    document.querySelectorAll('#backtest .grid.four .sub').forEach((x) => { x.textContent = note; });
  }

  function setupForm() {
    const sel = [...document.querySelectorAll('#backtest select')].find((x) => x.id !== 'btstrategy');
    if (sel && !sel.dataset.real) {
      sel.dataset.real = '1';
      sel.id = 'btuniverse';
      sel.innerHTML = UNIVERSES.map(([v, t]) => `<option value="${v}">${t}</option>`).join('');
    }
    const sub = document.querySelector('#backtest .cardhead p');
    if (sub) sub.textContent = 'Runs on stored 5-minute candles, with at most 3 positions open at once.';
    const run = [...document.querySelectorAll('#backtest button')].find((b) => b.textContent.includes('Run demo'));
    if (run) run.textContent = 'Run backtest';
    clearResults('Run a backtest to see results');
  }
  const originalRender = window.render;
  window.render = function (...args) {
    const r = originalRender.apply(this, args);
    setupForm();
    return r;
  };
  setupForm();

  window.runBacktest = async function () {
    const info = document.querySelector('#btinfo');
    const name = document.querySelector('#btstrategy').value;
    const strategy = KEYS[name];
    if (!strategy) {
      info.textContent = `${name} isn't implemented yet. Available: ${Object.keys(KEYS).join(', ')}.`;
      return;
    }
    const inputs = document.querySelectorAll('#backtest input');
    const [from, to, capital, cost] = [...inputs].map((i) => i.value);
    info.textContent = `Running ${name}…`;
    clearResults('Running…');
    try {
      const res = await fetch('/api/backtests', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          strategy,
          top: +document.querySelector('#btuniverse').value || null,
          params: { from_date: from, to_date: to, capital: +capital, cost_per_trade: +cost },
        }),
      });
      const started = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(typeof started.detail === 'string' ? started.detail : `Request failed (${res.status})`);
      const { id } = started;
      let job;
      do {
        await new Promise((r) => setTimeout(r, 1500)); // polling also keeps the Eco dyno awake
        job = await (await fetch(`/api/backtests/${id}`)).json();
        info.textContent = job.status === 'queued' ? 'Waiting for another backtest to finish…'
          : `Running ${name}: ${job.progress.done} of ${job.progress.total} stocks…`;
      } while (job.status === 'queued' || job.status === 'running');
      if (job.status !== 'done') throw new Error(job.error || 'Backtest failed');

      const m = job.metrics;
      const values = document.querySelectorAll('#backtest .grid.four .value');
      const subs = document.querySelectorAll('#backtest .grid.four .sub');
      values[0].textContent = fmtPct(m.net_return_pct);
      values[0].className = 'value ' + (m.net_return_pct >= 0 ? 'up' : 'down');
      values[1].textContent = m.win_rate_pct.toFixed(1) + '%';
      subs[0].textContent = 'After assumed costs';
      subs[1].textContent = `${m.trades} trades`;
      subs[2].textContent = 'Gross wins / losses';
      subs[3].textContent = 'Largest peak-to-trough fall';
      values[3].className = 'value down';
      values[2].textContent = m.profit_factor ?? '—';
      values[3].textContent = fmtPct(m.max_drawdown_pct);
      info.textContent = `Backtest #${id} · ${name} · ${m.stocks_tested} stocks · ${m.trades} trades · net ₹${m.net_pnl.toLocaleString('en-IN')}`
        + (m.skipped_signals ? ` · ${m.skipped_signals.toLocaleString('en-IN')} signals skipped because 3 positions were already open` : '');
      toast('Backtest complete');
    } catch (e) {
      info.textContent = 'Backtest error: ' + e.message;
      clearResults('No result');
    }
  };
})();

// ---------- Live prices ----------
// Replaces the mockup's hard-coded LTP / change / RVOL in `stocks` and the index ticker with
// Dhan quotes (GET /api/market/quotes). Falls back to the last stored 5-minute close.
(() => {
  const { api } = window.tf;
  const POLL_OPEN_MS = 15000;      // during market hours
  const POLL_CLOSED_MS = 300000;   // outside market hours
  let timer = null;
  let lastData = null;

  const num = (v, d = 2) => Number(v).toLocaleString('en-IN', { minimumFractionDigits: d, maximumFractionDigits: d });
  const pct = (v) => (v == null ? '—' : `${v > 0 ? '+' : v < 0 ? '−' : ''}${Math.abs(v).toFixed(2)}%`);
  const hhmm = (iso) => (iso ? iso.slice(11, 16) : '');

  function applyStocks(prices) {
    for (const s of stocks) {
      const q = prices[s[0]];
      if (!q || q.ltp == null) continue;
      s[2] = q.ltp;
      if (q.change_pct != null) s[3] = q.change_pct;
      if (q.rvol != null) s[4] = q.rvol;
    }
  }

  function setStatus(text, color) {
    const pillEl = [...document.querySelectorAll('header .right .pill')]
      .find((el) => /SESSION|LIVE|CLOSED|STORED|QUOTES/.test(el.textContent));
    if (pillEl) {
      pillEl.className = `pill ${color}`;
      pillEl.innerHTML = `<span class="dot"></span> ${text}`;
    }
  }

  function applyTicker(data) {
    const ticker = document.querySelector('.ticker');
    if (!ticker) return;
    for (const div of ticker.querySelectorAll(':scope > div')) {
      const name = div.querySelector('span')?.textContent;
      const q = (data.indices || []).find((i) => i.name === name);
      const [price, change] = div.querySelectorAll('b');
      if (!q || q.ltp == null || !price) continue;
      price.textContent = num(q.ltp);
      if (change) {
        change.textContent = pct(q.change_pct);
        change.className = q.change_pct > 0 ? 'up' : q.change_pct < 0 ? 'down' : '';
      }
    }
    const note = ticker.querySelector(':scope > span');
    if (note) note.textContent = data.label;
  }

  function relabel(data) {
    document.querySelectorAll('.cardhead p').forEach((p) => {
      if (p.textContent === 'Sample NSE stocks' || p.dataset.live) {
        p.dataset.live = '1';
        p.textContent = data.label;
      }
    });
  }

  // Re-render only screens that show prices, and never while the user is typing.
  function rerenderIfSafe() {
    const typing = document.activeElement && /INPUT|SELECT|TEXTAREA/.test(document.activeElement.tagName);
    if (!typing && ['overview', 'signals'].includes(current)) {
      const y = window.scrollY; // the mockup's render() jumps to the top
      render();
      window.scrollTo(0, y);
    } else relabel(lastData);
  }

  async function fromStoredCandles() {
    const prices = {};
    let lastTs = null;
    await Promise.all(stocks.map(async (s) => {
      try {
        const c = await api(`/api/market/candles?symbol=${encodeURIComponent(s[0])}&interval=5&limit=150`);
        if (!c.length) return;
        const last = c[c.length - 1];
        const prevDay = c.filter((x) => x.ts.slice(0, 10) < last.ts.slice(0, 10)).pop();
        prices[s[0]] = {
          ltp: last.close,
          change_pct: prevDay ? +(((last.close - prevDay.close) / prevDay.close) * 100).toFixed(2) : null,
        };
        if (!lastTs || last.ts > lastTs) lastTs = last.ts;
      } catch { /* symbol without stored candles keeps its sample row */ }
    }));
    return { prices, lastTs };
  }

  async function refresh() {
    clearTimeout(timer);
    let delay = POLL_CLOSED_MS;
    try {
      const data = await api('/api/market/quotes');
      applyStocks(data.stocks);
      data.label = data.market_open
        ? `Live · Dhan · ${hhmm(data.as_of)} IST`
        : `Market closed · last trade ${window.tf.istDay(data.last_trade)} ${hhmm(data.last_trade)} IST`;
      setStatus(data.market_open ? 'LIVE QUOTES' : 'MARKET CLOSED', data.market_open ? 'green' : 'gold');
      applyTicker(data);
      lastData = data;
      if (data.market_open) delay = POLL_OPEN_MS;
    } catch (e) {
      const { prices, lastTs } = await fromStoredCandles();
      applyStocks(prices);
      lastData = { label: lastTs ? `Stored close · ${window.tf.istDay(lastTs)} ${hhmm(lastTs)} IST (live quotes unavailable)` : 'Live quotes unavailable' };
      setStatus('STORED PRICES', 'gold');
      const note = document.querySelector('.ticker > span');
      if (note) note.textContent = 'Index prices are samples (live quotes unavailable)';
      console.warn('Live quotes unavailable:', e.message);
    }
    rerenderIfSafe();
    if (document.visibilityState === 'visible') timer = setTimeout(refresh, delay);
  }

  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') refresh();
    else clearTimeout(timer);
  });

  const originalRender = window.render;
  window.render = function (...args) {
    const out = originalRender.apply(this, args);
    if (lastData) relabel(lastData);
    return out;
  };

  refresh();
})();

// ---------- Market scanner ----------
// Every NSE and BSE share with live prices (GET /api/market/stocks). Companies listed on both
// exchanges appear once, as their NSE listing.
(() => {
  const { api, esc, istDay } = window.tf;
  const PAGE = 50;
  const q = { search: '', exchange: '', show: '', min_turnover: 0, min_rvol: 0, sort: 'turnover_cr', desc: true, page: 1 };
  let data = null;
  let error = null;
  let timer = null;
  let latest = 0;

  const n = (v, d = 0) => (v == null ? '—' : v.toLocaleString('en-IN', { minimumFractionDigits: d, maximumFractionDigits: d }));
  const COLS = [['symbol', 'Stock'], ['ltp', 'LTP'], ['change_pct', 'Change'], ['rvol', 'RVOL'],
    ['volume', 'Volume'], ['turnover_cr', 'Traded (₹ cr)'], [null, '5-min candles'], [null, '']];
  const opts = (list, value) => list.map(([v, t]) => `<option value="${v}" ${String(v) === String(value) ? 'selected' : ''}>${t}</option>`).join('');

  function shell() {
    const root = document.getElementById('scanner');
    if (!root) return;
    root.innerHTML = header('02', 'Market scanner', 'Every NSE and BSE share, with live prices from Dhan.',
      '<button class="primary" data-scan-refresh>Refresh</button>')
      + '<div class="grid four" id="scanstats"></div>'
      + card('All stocks', '<span id="scansub">Loading prices…</span>', `<div class="filters">
          <input id="scansearch" aria-label="Search stocks" placeholder="Search symbol or company" value="${esc(q.search)}" style="flex:1;min-width:180px">
          <select data-q="exchange" aria-label="Exchange">${opts([['', 'NSE + BSE'], ['NSE', 'NSE'], ['BSE', 'BSE only']], q.exchange)}</select>
          <select data-q="show" aria-label="Show">${opts([['', 'All stocks'], ['intraday', 'Intraday allowed'], ['candles', 'With 5-min candles']], q.show)}</select>
          <select data-q="min_turnover" aria-label="Minimum traded value">${opts([[0, 'Any traded value'], [1, '₹1 cr+'], [10, '₹10 cr+'], [100, '₹100 cr+']], q.min_turnover)}</select>
          <select data-q="min_rvol" aria-label="Minimum relative volume">${opts([[0, 'Any RVOL'], [1.5, 'RVOL 1.5×+'], [3, 'RVOL 3×+']], q.min_rvol)}</select>
        </div><div id="scanrows"></div><div class="filters" id="scanpages" style="border:0;align-items:center"></div>`);
    draw();
  }

  function draw() {
    const rows = document.getElementById('scanrows');
    if (!rows) return;
    if (error) {
      rows.innerHTML = `<div class="empty" role="alert">${esc(error)}</div>`;
      document.getElementById('scansub').textContent = 'Prices unavailable';
      return;
    }
    if (!data) {
      rows.innerHTML = '<div class="empty">Loading every NSE and BSE stock. The first load takes about 10 seconds.</div>';
      return;
    }
    const m = data.summary;
    document.getElementById('scanstats').innerHTML = metric('Stocks', n(m.stocks), `${n(m.nse)} NSE · ${n(m.bse_only)} BSE only`)
      + metric('Rising', n(m.up || m.down ? m.up : null), 'vs previous close', 'up')
      + metric('Falling', n(m.up || m.down ? m.down : null), 'vs previous close', 'down')
      + metric('With 5-min candles', n(m.with_candles), 'For backtests and alerts');
    document.getElementById('scansub').textContent = data.market_open
      ? `Live · updated ${data.as_of.slice(11, 16)} IST`
      : `Market closed · last trade ${istDay(data.last_trade)} ${data.last_trade.slice(11, 16)} IST`;

    const heads = COLS.map(([key, label]) => (key
      ? `<button class="link" data-sort="${key}" style="font:inherit;color:inherit;text-transform:inherit;letter-spacing:inherit">${label}${q.sort === key ? (q.desc ? ' ↓' : ' ↑') : ''}</button>`
      : label));
    const today = data.last_trade.slice(0, 10);
    rows.innerHTML = data.rows.length ? table(heads, data.rows.map((r) => {
      const old = r.last_trade.slice(0, 10) < today ? `<br><span class="muted">${istDay(r.last_trade)}</span>` : '';
      const c = r.change_pct;
      const pin = r.pinned ? `<button class="link" data-pin="${esc(r.symbol)}" data-on="1">Remove</button>`
        : r.candles ? '<span class="muted">Yes</span>'
          : `<button class="link" data-pin="${esc(r.symbol)}">Add</button>`;
      return [
        `<b>${esc(r.symbol)}</b><br><span class="muted" style="display:inline-block;max-width:230px;overflow:hidden;text-overflow:ellipsis">${esc(r.name)}</span>`,
        `₹${n(r.ltp, 2)}${old}`,
        c == null ? '—' : `<span class="${c > 0 ? 'up' : c < 0 ? 'down' : ''}">${c > 0 ? '+' : c < 0 ? '−' : ''}${Math.abs(c).toFixed(2)}%</span>`,
        r.rvol == null ? '—' : `${n(r.rvol, 1)}×`,
        n(r.volume),
        n(r.turnover_cr, 2),
        pin,
        r.intraday ? `<button class="link" data-order="${esc(r.symbol)}">Paper order →</button>`
          : `<span class="muted" title="Series ${esc(r.series)} can't be bought and sold the same day">Delivery only</span>`,
      ];
    })) : '<div class="empty">No stocks match these filters.</div>';

    const pages = Math.max(1, Math.ceil(data.total / PAGE));
    document.getElementById('scanpages').innerHTML = `<span class="muted">${n(data.total)} stocks · page ${n(q.page)} of ${n(pages)}</span>
      <button class="mini" data-page-step="-1" style="margin-left:auto" ${q.page <= 1 ? 'disabled' : ''}>Previous</button>
      <button class="mini" data-page-step="1" ${q.page >= pages ? 'disabled' : ''}>Next</button>`;
  }

  async function load() {
    clearTimeout(timer);
    const mine = ++latest;
    const p = new URLSearchParams({ search: q.search, exchange: q.exchange, min_turnover: q.min_turnover,
      min_rvol: q.min_rvol, sort: q.sort, desc: q.desc, page: q.page, size: PAGE });
    if (q.show) p.set(q.show, 'true');
    try {
      const fresh = await api(`/api/market/stocks?${p}`);
      if (mine !== latest) return; // a newer search is on its way
      [data, error] = [fresh, null];
    } catch (e) {
      if (mine !== latest) return;
      if (!data) error = e.message; // keep showing the last prices if we have them
    }
    draw();
    if (current === 'scanner' && document.visibilityState === 'visible') {
      timer = setTimeout(load, data?.market_open ? 30000 : 300000);
    }
  }
  const change = () => { q.page = 1; load(); };

  let typing = null;
  document.addEventListener('input', (e) => {
    if (e.target.id !== 'scansearch') return;
    q.search = e.target.value;
    clearTimeout(typing);
    typing = setTimeout(change, 250);
  });
  document.addEventListener('change', (e) => {
    if (!e.target.dataset?.q) return;
    q[e.target.dataset.q] = e.target.value;
    change();
  });
  document.addEventListener('click', async (e) => {
    const b = e.target.closest?.('#scanner button');
    if (!b) return;
    const d = b.dataset;
    if ('scanRefresh' in d) load();
    if (d.sort) {
      q.desc = q.sort === d.sort ? !q.desc : d.sort !== 'symbol';
      q.sort = d.sort;
      change();
    }
    if (d.pageStep) { q.page += +d.pageStep; load(); }
    if (d.order) window.tf.orderFor(data.rows.find((r) => r.symbol === d.order));
    if (d.pin) {
      b.disabled = true;
      try {
        await api(`/api/market/stocks/${encodeURIComponent(d.pin)}/pin`, { method: d.on ? 'DELETE' : 'PUT' });
        toast(d.on ? `${d.pin} removed from the nightly candle download`
          : `${d.pin} added. Its candles arrive with the next nightly sync.`);
        load();
      } catch (err) {
        b.disabled = false;
        toast(err.message);
      }
    }
  });
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible' && current === 'scanner') load();
  });

  const originalRender = window.render;
  window.render = function (...args) {
    const r = originalRender.apply(this, args);
    shell();
    return r;
  };
  const originalGo = window.go;
  window.go = function (id) {
    originalGo(id);
    if (id === 'scanner') load(); else clearTimeout(timer);
  };
  shell();
})();
