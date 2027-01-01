import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createCrm, personsHtml, contactsHtml, timelineHtml, debtsHtml } from '../js/views/crm.js';
import { setDemoMode } from '../js/demo.js';

test('persons: person_id deduplicates pages; cursor is opaque and retryable', async () => {
  const paths = [];
  const ctl = createCrm({ get: async path => {
    paths.push(path);
    return paths.length === 1 ? { items: [{ person_id: '1' }], has_more: true, next_cursor: 'a+/=' }
      : { items: [{ person_id: '1' }, { person_id: '2' }], has_more: false };
  } });
  await ctl.list(); await ctl.list(true);
  assert.equal(ctl.state.items.length, 2);
  assert.match(paths[1], /cursor=a%2B%2F%3D/);
  assert.equal(ctl.state.more, false);
});
test('debts: preserve multiple debts per person and unknown kinds; cursor paging', async () => {
  const paths = [];
  const ctl = createCrm({ get: async path => {
    paths.push(path);
    return { items: [{ person_id: '1', kind: paths.length === 1 ? 'reply' : 'future_kind' }],
      has_more: paths.length === 1, next_cursor: 'opaque' };
  } });
  await ctl.switchMode('debts'); await ctl.list(true);
  assert.equal(ctl.state.items.length, 2);
  assert.match(paths[1], /\/debts\?limit=50&cursor=opaque/);
  assert.match(debtsHtml(ctl.state.items), /future_kind/);
});
test('contacts: explicit primary and other contacts, no inferred primary, escaped', () => {
  const html = contactsHtml({ telegram: [{ tg_id: 1, username: '<evil>', primary: true },
    { tg_id: 2, username: 'previous', primary: false }], emails: [{ value: 'masked@example.com' }] });
  assert.match(html, /Основной/); assert.match(html, /Другие.*прежние/);
  assert.match(html, /previous/); assert.match(html, /&lt;evil&gt;/);
  assert.match(html, /masked@example.com/); assert.ok(!html.includes('<evil>'));
});
test('timeline: notes, statuses, touches and payments show actor; no DM text or mutation controls', () => {
  const html = timelineHtml([
    { kind: 'note_added', actor: 'sales-bot', body: '<note>' },
    { kind: 'status_changed', actor: 'founder', payload: { from: 'open', to: 'postponed' } },
    { kind: 'contact_sent', actor: 'agent', channel: 'email' },
    { kind: 'payment', actor: 'system', amount_minor: 1000, currency: 'RUB' },
    { kind: 'dm', author: 'person', text: 'PRIVATE MESSAGE' },
  ]);
  for (const value of ['sales-bot', 'Владелец', 'Агент', 'Система', '&lt;note&gt;', 'Отложен', 'email']) assert.ok(html.includes(value));
  assert.ok(!/PRIVATE MESSAGE|<button|<textarea/.test(html));
});
test('demo: no person, contact, actor or note data in rendered HTML', () => {
  setDemoMode(true);
  try {
    const html = personsHtml([{ person_id: 'private-id', display_name: 'Secret Name', username: 'secretuser' }])
      + contactsHtml({ emails: [{ value: 'secret@example.com' }] })
      + timelineHtml([{ kind: 'note_added', actor: 'secretactor', body: 'secretnote' }]);
    assert.ok(!/private-id|Secret Name|secretuser|secret@example.com|secretactor|secretnote/.test(html));
  } finally { setDemoMode(false); }
});
test('selection races: older card cannot overwrite a newer person', async () => {
  let release;
  const ctl = createCrm({ get: path => path === '/api/v1/crm/persons/1'
    ? new Promise(resolve => { release = resolve; })
    : Promise.resolve(path.endsWith('/2') ? { person_id: '2' } : { items: [] }) });
  const first = ctl.select('1'); await ctl.select('2'); release({ person_id: '1' }); await first;
  assert.equal(ctl.state.card.person_id, '2');
});
test('unavailable proxy falls back; auth is propagated, paging failure retains cursor', async () => {
  const { AuthError } = await import('../js/api.js');
  const unavailable = createCrm({ get: async () => { throw new Error('disabled'); } });
  assert.equal(await unavailable.start(), false);
  const denied = createCrm({ get: async () => { throw new AuthError(); } });
  await assert.rejects(denied.start(), AuthError);
  let calls = 0;
  const ctl = createCrm({ get: async () => {
    if (++calls > 1) throw new Error('offline');
    return { items: [{ person_id: '1' }], next_cursor: 'retry', has_more: true };
  } });
  await ctl.list(); await ctl.list(true);
  assert.equal(ctl.state.cursor, 'retry'); assert.equal(ctl.state.items.length, 1);
  assert.ok(ctl.state.error);
});
test('payment currency is preserved; absent currency has no placeholder or sign', () => {
  assert.match(timelineHtml([{ kind: 'payment', amount_minor: 1000, currency: 'USD' }]), /USD/);
  const html = timelineHtml([{ kind: 'payment', amount_minor: 1000 }]);
  assert.match(html, /<span class="money">10<\/span>/); assert.doesNotMatch(html, /undefined|null|₽|\$|€|USD|RUB/);
});
test('disposed list and changed mode ignore late replies', async () => {
  let release;
  const ctl = createCrm({ get: path => path.includes('/persons?')
    ? new Promise(resolve => { release = resolve; })
    : Promise.resolve({ items: [{ person_id: '2', kind: 'reply' }] }) });
  const old = ctl.list(); await ctl.switchMode('debts');
  release({ items: [{ person_id: '1' }] }); await old;
  assert.equal(ctl.state.items[0].person_id, '2');
  const second = ctl.switchMode('persons'); ctl.dispose(); release({ items: [{ person_id: '3' }] }); await second;
  assert.deepEqual(ctl.state.items, []);
});
test('render: disabled CRM reports it to the page and never caches reads', async () => {
  const { renderCrm, leaveCrm } = await import('../js/views/crm.js');
  const oldFetch = globalThis.fetch;
  const calls = [];
  globalThis.fetch = async (path, options) => {
    calls.push([path, options]); return { status: 502, ok: false };
  };
  try {
    assert.equal(await renderCrm({ innerHTML: '' }), false);
    assert.match(calls[0][0], /^\/api\/v1\/crm\/persons\?/);
    assert.equal(calls[0][1].credentials, 'same-origin');
  } finally { leaveCrm(); globalThis.fetch = oldFetch; }
});
test('render: expired session during debt navigation invokes login callback', async () => {
  const { renderCrm, leaveCrm } = await import('../js/views/crm.js');
  const oldFetch = globalThis.fetch;
  let calls = 0, auth = 0;
  const root = { innerHTML: '', contains: () => true };
  globalThis.fetch = async () => ++calls === 1
    ? { status: 200, ok: true, json: async () => ({ data: { items: [] } }) }
    : { status: 401, ok: false };
  try {
    assert.equal(await renderCrm(root, { onAuthError: () => { auth++; } }), true);
    const el = { dataset: { crmMode: 'debts' }, hasAttribute: name => name === 'data-crm-mode' };
    root.onclick({ target: { closest: selector => selector === '.crm-chip-more' ? null : el } });
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(auth, 1);
  } finally { leaveCrm(); globalThis.fetch = oldFetch; }
});
test('render: controls survive completed render signal and use view lifetime', async () => {
  const { renderCrm, leaveCrm } = await import('../js/views/crm.js');
  const oldFetch = globalThis.fetch;
  const render = new AbortController(), view = new AbortController();
  const calls = [];
  const root = { innerHTML: '', contains: () => true };
  globalThis.fetch = async (path, options) => {
    if (!path.includes("/agents")) calls.push([path, options.signal]);
    return { status: 200, ok: true, json: async () => ({ data: { items: [] } }) };
  };
  try {
    await renderCrm(root, { signal: render.signal, viewSignal: view.signal });
    render.abort(); // main.js cancels the render lane in finally after mounting the view.
    const el = { dataset: { crmMode: 'debts' }, hasAttribute: name => name === 'data-crm-mode' };
    root.onclick({ target: { closest: selector => selector === '.crm-chip-more' ? null : el } });
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(calls.length, 2);
    // The request signal is the view's signal joined with the request deadline: it ends with the view.
    assert.equal(calls[1][1].aborted, false);
    view.abort(); assert.equal(calls[1][1].aborted, true); root.onclick({ target: { closest: selector => selector === '.crm-chip-more' ? null : el } });
    assert.equal(calls.length, 2);
  } finally { leaveCrm(); globalThis.fetch = oldFetch; }
});

test('timeline: valid kinds and opaque before paging with retry', async () => {
  const paths = []; let fail = true;
  const ctl = createCrm({ get: async path => {
    paths.push(path);
    if (!path.includes('/timeline?')) return { person_id: '1' };
    if (path.includes('before=')) {
      if (fail) { fail = false; throw new Error('offline'); }
      return { items: [{ kind: 'order' }], has_more: false, next_cursor: null };
    }
    return { items: [{ kind: 'note' }], has_more: true, next_cursor: 'a+/=' };
  } });
  await ctl.select('1');
  // The event feed loads on card selection; correspondence remains lazy.
  const params = paths.filter(p => p.includes('/timeline?')).map(p => new URL(p, 'https://example.invalid').searchParams)
    .find(q => q.get('kinds') !== 'dm');
  assert.equal(params.get('kinds'), 'note,status,touch,payment,order,promise,next_action,tag');
  assert.equal(params.get('limit'), '50');
  await ctl.loadTimeline(true);
  assert.equal(ctl.state.timeline.length, 1);
  assert.equal(ctl.state.timelineCursor, 'a+/=');
  assert.ok(ctl.state.cardError);
  await ctl.loadTimeline(true);
  assert.match(paths.at(-1), /before=a%2B%2F%3D/);
  assert.deepEqual(ctl.state.timeline.map(e => e.kind), ['note', 'order']);
  assert.equal(ctl.state.timelineMore, false);
  const count = paths.length; await ctl.loadTimeline(true); assert.equal(paths.length, count);
});

test('timeline: touch types have Russian labels and unknown kinds are escaped', () => {
  const html = timelineHtml(['contact_reserved', 'contact_sent', 'contact_failed', 'contact_confirmed']
    .map(type => ({ kind: 'touch', type })).concat({ kind: '<future>', body: 'HIDDEN' }));
  for (const label of ['Касание зарезервировано', 'Касание отправлено', 'Касание не удалось', 'Касание подтверждено']) assert.ok(html.includes(label), label);
  assert.match(html, /&lt;future&gt;/); assert.ok(!html.includes('HIDDEN'));
});

test('timeline: closing a card discards pending continuation', async () => {
  let release;
  const ctl = createCrm({ get: async path => {
    if (!path.includes('/timeline?')) return { person_id: '1' };
    if (path.includes('before=')) return new Promise(resolve => { release = resolve; });
    return { items: [{ kind: 'note' }], next_cursor: 'next', has_more: true };
  } });
  await ctl.select('1');
  const pending = ctl.loadTimeline(true); ctl.close();
  release({ items: [{ kind: 'order' }], has_more: true, next_cursor: 'late' }); await pending;
  assert.deepEqual(ctl.state.timeline, []); assert.equal(ctl.state.timelineMore, false);
  assert.equal(ctl.state.timelineCursor, null);
});

test('render: timeline more button appends and disappears at the end', async () => {
  const { renderCrm, leaveCrm } = await import('../js/views/crm.js');
  const oldFetch = globalThis.fetch;
  const root = { innerHTML: '', contains: () => true, querySelector: () => null };
  const click = async (attribute, dataset = {}) => {
    const el = { dataset, hasAttribute: name => name === attribute };
    root.onclick({ target: { closest: selector => selector === '.crm-chip-more' ? null : el } });
    await new Promise(resolve => setImmediate(resolve));
  };
  globalThis.fetch = async path => ({ status: 200, ok: true, json: async () => ({ data:
    path.includes('/timeline?') ? (path.includes('before=')
      ? { items: [{ kind: 'note', body: 'second-page' }], has_more: false }
      : { items: [{ kind: 'note', body: 'first-page' }], has_more: true, next_cursor: 'next' })
      : path.endsWith('/1') ? { person_id: '1' } : { items: [] }
  }) });
  try {
    await renderCrm(root);
    await click('data-crm-person', { crmPerson: '1' });
    assert.match(root.innerHTML, /Показать ещё/);
    assert.doesNotMatch(root.innerHTML, /последние 200/);
    await click('data-crm-timeline-more');
    assert.match(root.innerHTML, /first-page/); assert.match(root.innerHTML, /second-page/);
    assert.doesNotMatch(root.innerHTML, /data-crm-timeline-more/);
  } finally { leaveCrm(); globalThis.fetch = oldFetch; }
});

for (const handler of ['list', 'select', 'loadTimeline']) {
  test(`auth: stale ${handler} propagates AuthError`, async () => {
    const { AuthError } = await import('../js/api.js');
    let reject;
    const ctl = createCrm({ get: () => new Promise((_, fail) => { reject = fail; }) });
    if (handler === 'loadTimeline') ctl.state.selected = '1';
    const pending = handler === 'select' ? ctl.select('1') : ctl[handler]();
    ctl.dispose();
    reject(new AuthError());
    await assert.rejects(pending, AuthError);
  });
}

const tick = () => new Promise(resolve => setImmediate(resolve));
const response = data => ({ status: 200, ok: true, json: async () => ({ data }) });
const crmRoot = () => ({ innerHTML: '', contains: () => true, querySelector: () => null });
function crmClick(root, attribute, dataset = {}) {
  const el = { dataset, hasAttribute: name => name === attribute };
  root.onclick({ target: { closest: selector => selector === '.crm-chip-more' ? null : el } });
}

test('render: stale person 401 clears personal HTML and invokes login once', async () => {
  const { renderCrm, leaveCrm } = await import('../js/views/crm.js');
  const oldFetch = globalThis.fetch;
  let release, auth = 0;
  const root = crmRoot();
  globalThis.fetch = async path => path.endsWith('/1')
    ? new Promise(resolve => { release = resolve; })
    : response(path.endsWith('/2') ? { person_id: '2', display_name: 'Personal Name' } : { items: [] });
  try {
    await renderCrm(root, { onAuthError: () => { auth++; } });
    crmClick(root, 'data-crm-person', { crmPerson: '1' });
    crmClick(root, 'data-crm-person', { crmPerson: '2' });
    await tick();
    assert.match(root.innerHTML, /Personal Name/);
    release({ status: 401, ok: false }); await tick();
    assert.equal(auth, 1);
    assert.equal(root.innerHTML, '');
    assert.equal(root.onclick, null);
  } finally { leaveCrm(); globalThis.fetch = oldFetch; }
});

for (const interaction of ['selection', 'mode', 'close']) {
  test(`render: ${interaction} invalidates pending debts selection restoration`, async () => {
    const { renderCrm, leaveCrm } = await import('../js/views/crm.js');
    const oldFetch = globalThis.fetch;
    const root = crmRoot();
    let defer = false, release;
    const paths = [];
    globalThis.fetch = async path => {
      paths.push(path);
      if (defer && path.includes('/debts?')) return new Promise(resolve => { release = resolve; });
      return response(/\/persons\/[12]$/.test(path)
        ? { person_id: path.slice(-1), display_name: `Person ${path.slice(-1)}` } : { items: [] });
    };
    try {
      await renderCrm(root);
      crmClick(root, 'data-crm-mode', { crmMode: 'debts' }); await tick();
      crmClick(root, 'data-crm-person', { crmPerson: '1' }); await tick();
      defer = true;
      const pending = renderCrm(root); await tick();
      assert.equal(typeof release, 'function');
      if (interaction === 'selection') crmClick(root, 'data-crm-person', { crmPerson: '2' });
      if (interaction === 'mode') crmClick(root, 'data-crm-mode', { crmMode: 'persons' });
      if (interaction === 'close') crmClick(root, 'data-crm-close');
      await tick();
      const count = paths.filter(path => path.endsWith('/1')).length;
      release(response({ items: [] })); await pending;
      assert.equal(paths.filter(path => path.endsWith('/1')).length, count);
      if (interaction === 'selection') assert.match(root.innerHTML, /Person 2/);
      assert.doesNotMatch(root.innerHTML, /Person 1/);
    } finally { leaveCrm(); globalThis.fetch = oldFetch; }
  });
}

test('formatters: shared Moscow dates and invalid values', async () => {
  const { formatCrmDate } = await import('../js/views/crm.js');
  const now = new Date(2026, 10, 8);
  assert.equal(formatCrmDate('2026-11-03T10:20:00Z', now), '03.11, 13:20');
  assert.equal(formatCrmDate('2025-11-03T10:20:00Z', now), '03.11, 13:20');
  for (const value of [null, undefined, '', 'invalid']) assert.equal(formatCrmDate(value, now), '—');
  const iso = '2026-11-03T10:20:00+03:00';
  assert.doesNotMatch(timelineHtml([{ kind: 'order', at: iso }]), /2026-11-03T/);
  assert.doesNotMatch(debtsHtml([{ person_id: '1', kind: 'followup_due', since: iso, due_date: iso, next_allowed_at: iso }]), /2026-11-03T/);
});

test('formatters: known Russian labels and safe unknown codes', async () => {
  const { crmLabel } = await import('../js/views/crm.js');
  for (const [code, expected] of Object.entries({ lead: 'Лид', trial: 'Пробный', customer: 'Клиент', cancel: 'Отказ', open: 'Открыт', paid: 'Оплачен', postponed: 'Отложен', declined: 'Отказался', no_response: 'Нет ответа', founder: 'Владелец', system: 'Система', agent: 'Агент' })) assert.equal(crmLabel(code), expected);
  assert.equal(crmLabel('future'), 'Другое');
  assert.match(personsHtml([{ person_id: '1', stage: 'form', status: { value: 'open' } }]), /Анкета<.*Открыт/);
  assert.match(personsHtml([{ person_id: '1', stage: '<future>' }]), /Другое/);
  const html = timelineHtml(['order', 'promise', 'next_action', 'tag'].map(kind => ({ kind })));
  for (const label of ['Заказ', 'Обещание', 'Следующий шаг', 'Тег']) assert.ok(html.includes(label));
});

test('formatters: debt age uses whole minutes hours and days', async () => {
  const { formatDebtAge } = await import('../js/views/crm.js');
  for (const [value, expected] of [[0, '0 мин'], [40, '40 мин'], [59, '59 мин'], [60, '1 ч'], [300, '5 ч'], [1439, '23 ч'], [1440, '1 дн'], [36043, '25 дн'], [null, '—'], [-1, '—'], [Infinity, '—']]) assert.equal(formatDebtAge(value), expected);
  assert.match(debtsHtml([{ person_id: '1', age_minutes: 36043 }]), /25 дн/);
});

test('render: selection highlights row, survives restore and close restores mobile scroll', async () => {
  const { renderCrm, leaveCrm } = await import('../js/views/crm.js');
  const oldFetch = globalThis.fetch, oldWindow = globalThis.window;
  const scrolls = [];
  globalThis.window = { scrollY: 420, matchMedia: () => ({ matches: true }), scrollTo: options => scrolls.push(options.top) };
  globalThis.fetch = async path => response(path.includes('/timeline?') ? { items: [] } : path.endsWith('/1') ? { person_id: '1' } : { items: [{ person_id: '1' }, { person_id: '2' }] });
  const root = crmRoot();
  try {
    await renderCrm(root);
    crmClick(root, 'data-crm-person', { crmPerson: '1' }); await tick();
    assert.match(root.innerHTML, /class="ld-row sel" aria-current="true" data-crm-person="1"/);
    assert.match(root.innerHTML, /crm-screen crm-card-open/);
    assert.equal((root.innerHTML.match(/aria-current="true"/g) || []).length, 1);
    await renderCrm(root);
    assert.match(root.innerHTML, /class="ld-row sel" aria-current="true" data-crm-person="1"/);
    crmClick(root, 'data-crm-close');
    assert.doesNotMatch(root.innerHTML, /aria-current="true"|crm-card-open/);
    assert.equal(scrolls.at(-1), 420);
  } finally { leaveCrm(); globalThis.fetch = oldFetch; globalThis.window = oldWindow; }
});

for (const mode of ['persons', 'debts']) {
  test(`render: refresh preserves page-two selection and scroll in ${mode}`, async () => {
    const { renderCrm, leaveCrm } = await import('../js/views/crm.js');
    const oldFetch = globalThis.fetch, oldWindow = globalThis.window;
    const paths = [], scrolls = [];
    let refreshed = false, removed = false;
    globalThis.window = { scrollY: 900, matchMedia: () => ({ matches: true }), scrollTo: options => scrolls.push(options.top) };
    globalThis.fetch = async path => {
      paths.push(path);
      if (path.includes('/timeline?')) return response({ items: [] });
      if (path.endsWith('/2')) return response({ person_id: '2', display_name: 'Selected card' });
      const cursor = new URL(path, 'https://example.invalid').searchParams.get('cursor');
      if (cursor) {
        assert.equal(cursor, refreshed ? 'fresh' : 'original');
        return response({ items: removed ? [] : [{ person_id: '2' }], has_more: false });
      }
      return response({ items: [{ person_id: '1' }], has_more: true, next_cursor: refreshed ? 'fresh' : 'original' });
    };
    const root = crmRoot();
    try {
      await renderCrm(root);
      if (mode === 'debts') { crmClick(root, 'data-crm-mode', { crmMode: mode }); await tick(); }
      crmClick(root, 'data-crm-more'); await tick();
      crmClick(root, 'data-crm-person', { crmPerson: '2' }); await tick();
      refreshed = true;
      await renderCrm(root);
      assert.match(root.innerHTML, /class="ld-row sel" aria-current="true" data-crm-person="2"/);
      assert.ok(paths.some(path => path.includes(`/${mode}?limit=50&cursor=fresh`)));
      crmClick(root, 'data-crm-close');
      assert.equal(scrolls.at(-1), 900);
      crmClick(root, 'data-crm-person', { crmPerson: '2' }); await tick();
      removed = true;
      await renderCrm(root);
      assert.match(root.innerHTML, /Selected card/);
      assert.doesNotMatch(root.innerHTML, /aria-current="true"/);
    } finally { leaveCrm(); globalThis.fetch = oldFetch; globalThis.window = oldWindow; }
  });
}

for (const value of ['2026-02-29', '2026-04-31', '2026-02-29T12:00:00', '2026-04-31T12:00:00+03:00']) {
  test(`formatters: rejects impossible calendar date ${value}`, async () => {
    const { formatCrmDate } = await import('../js/views/crm.js');
    assert.equal(formatCrmDate(value, new Date(2026, 0, 1)), '—');
  });
}
test('formatters: accepts leap day 2028 in dates and timestamps', async () => {
  const { formatCrmDate } = await import('../js/views/crm.js');
  for (const value of ['2028-02-29', '2028-02-29T12:00:00']) {
    assert.match(formatCrmDate(value, new Date(2028, 0, 1)), /^29\.02/);
  }
  assert.notEqual(formatCrmDate('2028-02-29T23:30:00-12:00'), '—');
});

for (const stage of ['startup', 'restored mode', 'restored page', 'restored person', 'restored timeline']) {
  test(`auth: ${stage} consumes auth without an error screen or upward notification`, async () => {
    const { renderCrm, leaveCrm } = await import('../js/views/crm.js');
    const oldFetch = globalThis.fetch, root = crmRoot();
    let armed = false, logins = 0, fallbacks = 0;
    const matches = path => stage === 'startup' ? path.includes('/persons?')
      : stage === 'restored mode' ? path.includes('/debts?')
      : stage === 'restored page' ? path.includes('cursor=next')
      : stage === 'restored person' ? path.endsWith('/1') : path.includes('/timeline?');
    globalThis.fetch = async path => {
      if (armed && matches(path)) return { ok: false, status: 401 };
      if (path.includes('/agents')) return response({ agents: [], rows: [] });
      if (path.endsWith('/1')) return response({ person_id: '1', display_name: 'PERSONAL_CARD' });
      return response({ items: [{ person_id: '1', display_name: 'PERSONAL_MARKER' }], has_more: true, next_cursor: 'next' });
    };
    const mount = () => renderCrm(root, { onAuthError: () => {
      assert.equal(root.innerHTML, ''); assert.equal(root.onclick, null); logins++;
    }, onUnavailable: () => fallbacks++ });
    try {
      if (stage !== 'startup') {
        await mount(); await tick();
        if (stage === 'restored mode') crmClick(root, 'data-crm-mode', { crmMode: 'debts' });
        if (stage === 'restored page') crmClick(root, 'data-crm-more');
        if (stage.includes('person') || stage.includes('timeline')) crmClick(root, 'data-crm-person', { crmPerson: '1' });
        await tick();
      }
      armed = true;
      assert.equal(await mount(), true); await tick();
      assert.equal(root.innerHTML, ''); assert.equal(root.onclick, null);
      assert.equal(logins, 1); assert.equal(fallbacks, 0);
    } finally { leaveCrm(); globalThis.fetch = oldFetch; }
  });
}


test('timeline: tag and optional structured deadlines/order facts are escaped', () => {
  const html = timelineHtml([
    { kind: 'tag', payload: { tag: '<tag>' } },
    { kind: 'promise', payload: { due_date: '2026-11-20' } },
    { kind: 'next_action', payload: { due_at: '2026-11-20T09:00:00Z' } },
    { kind: 'order', payload: { order_id: '<order>', amount_minor: 1000, currency: 'RUB' } },
  ]);
  assert.match(html, /&lt;tag&gt;/);
  assert.match(html, /20\.11/);
  assert.match(html, /&lt;order&gt;/);
  assert.doesNotMatch(html, /<tag>|<order>|undefined|\[object Object\]/);
});

for (const width of [768, 899, 900]) test(`CRM Back restores list below split boundary: ${width}px`, async () => {
  const { renderCrm, leaveCrm } = await import('../js/views/crm.js');
  const original = { fetch: globalThis.fetch, window: globalThis.window };
  const restored = [], scrolled = [];
  const root = crmRoot();
  root.querySelector = () => ({ focus() {}, scrollIntoView: options => scrolled.push(options) });
  globalThis.window = { scrollY: 900, matchMedia: query => ({ matches: query.includes('899px') && width < 900 }), scrollTo: options => restored.push(options.top) };
  globalThis.fetch = async path => response(path.endsWith('/1') ? { person_id: '1' } : { items: [] });
  try {
    await renderCrm(root);
    scrolled.length = 0;
    crmClick(root, 'data-crm-person', { crmPerson: '1' });
    await tick();
    assert.equal(scrolled.length, width < 900 ? 1 : 0);
    crmClick(root, 'data-crm-close');
    assert.doesNotMatch(root.innerHTML, /crm-card-open/);
    assert.deepEqual(restored, width < 900 ? [900] : []);
  } finally {
    leaveCrm();
    Object.assign(globalThis, original);
  }
});

// The CRM sends tags as objects {kind, tag, origin}; a plain string is still accepted.
test('person tags: objects {kind, tag, origin} and strings render escaped; junk and demo mode render nothing', () => {
  const person = { person_id: '1', tags: [{ kind: 'pain', tag: '<tag>', origin: 'ai' }, '<plain>', { unknown: 'private' }, { kind: 'x', tag: 5 }] };
  const html = personsHtml([person]);
  assert.match(html, /&lt;tag&gt;/); assert.match(html, /&lt;plain&gt;/);
  assert.doesNotMatch(html, /<tag>|<plain>|object Object|private/);
  setDemoMode(true);
  try { assert.doesNotMatch(personsHtml([person]), /&lt;tag&gt;|&lt;plain&gt;|private/); }
  finally { setDemoMode(false); }
});

for (const width of [360, 390, 768, 1366, 1920]) test(`agent person chip reveals card at ${width}px`, async () => {
  const { renderCrm, leaveCrm } = await import('../js/views/crm.js');
  const original = { fetch: globalThis.fetch, window: globalThis.window };
  const scrolled = [], root = crmRoot();
  root.querySelector = selector => ({ focus() {}, scrollIntoView: options => scrolled.push({ selector, ...options }) });
  globalThis.window = { matchMedia: () => ({ matches: width < 900 }) };
  globalThis.fetch = async path => response(path.endsWith('/1') ? { person_id: '1' } : { items: [] });
  try {
    await renderCrm(root);
    scrolled.length = 0;
    const chip = { dataset: { crmPerson: '1' }, hasAttribute: name => name === 'data-crm-person',
      closest: selector => selector === '.crm-agents' ? {} : null };
    root.onclick({ target: { closest: selector => selector === '.crm-chip-more' ? null : chip } });
    await tick();
    assert.deepEqual(scrolled, [{ selector: width < 900 ? '.crm-card' : '.crm-columns', block: 'start' }]);
  } finally { leaveCrm(); Object.assign(globalThis, original); }
});

test('contacts: full escaped value can be revealed and selected without a network action', () => {
  const html = contactsHtml({ emails: [{ value: 'long-address@example.com"<test>', primary: true }] });
  assert.match(html, /<dl class="ld-kv crm-contacts">/);
  assert.match(html, /<details class="crm-contact">/);
  assert.match(html, /<summary[^>]*>/);
  assert.match(html, /readonly value="long-address@example.com&quot;&lt;test&gt;"/);
  assert.doesNotMatch(html, /href=|onclick=|<test>/);
});

// Fake root that models desktop inner scroll panes: every innerHTML swap recreates them at scrollTop 0.
function paneRoot() {
  const fresh = () => ({ '.crm-card': { scrollTop: 0, focus() {} }, '.ld-list': { scrollTop: 0 } });
  let html = '', panes = fresh();
  const root = { contains: () => true, querySelector: selector => panes[selector] ?? null };
  Object.defineProperty(root, 'innerHTML', {
    get: () => html,
    set: value => { html = value; panes = fresh(); },
  });
  root.pane = selector => panes[selector];
  return root;
}
function paneFetch({ listMore = false } = {}) {
  return async path => {
    if (path.includes('/timeline?')) {
      return response(path.includes('before=') ? { items: [{ kind: 'note', body: 'second-page' }], has_more: false }
        : { items: [{ kind: 'note', body: 'first-page' }], has_more: true, next_cursor: 'next' });
    }
    if (/\/persons\/\d+$/.test(path)) return response({ person_id: path.split('/').at(-1) });
    return path.includes('cursor=') ? response({ items: [{ person_id: '3' }], has_more: false })
      : response({ items: [{ person_id: '1' }, { person_id: '2' }], has_more: listMore, next_cursor: listMore ? 'c1' : undefined });
  };
}
async function withPanes(options, body) {
  const { renderCrm, leaveCrm } = await import('../js/views/crm.js');
  const oldFetch = globalThis.fetch;
  globalThis.fetch = paneFetch(options);
  const root = paneRoot();
  try { await renderCrm(root); await body(root); } finally { leaveCrm(); globalThis.fetch = oldFetch; }
}

test('pane scroll: timeline pagination keeps the person card scrollTop', () => withPanes({}, async root => {
  crmClick(root, 'data-crm-person', { crmPerson: '1' }); await tick();
  root.pane('.crm-card').scrollTop = 300;
  crmClick(root, 'data-crm-timeline-more'); await tick();
  assert.match(root.innerHTML, /second-page/);
  assert.equal(root.pane('.crm-card').scrollTop, 300);
}));
test('pane scroll: list "Ещё" keeps the list scrollTop', () => withPanes({ listMore: true }, async root => {
  root.pane('.ld-list').scrollTop = 500;
  crmClick(root, 'data-crm-more'); await tick();
  assert.match(root.innerHTML, /data-crm-person="3"/);
  assert.equal(root.pane('.ld-list').scrollTop, 500);
}));
test('pane scroll: selecting another person starts the card at the top', () => withPanes({}, async root => {
  crmClick(root, 'data-crm-person', { crmPerson: '1' }); await tick();
  root.pane('.crm-card').scrollTop = 300;
  crmClick(root, 'data-crm-person', { crmPerson: '2' }); await tick();
  assert.match(root.innerHTML, /sel" aria-current="true" data-crm-person="2"/);
  assert.equal(root.pane('.crm-card').scrollTop, 0);
}));
test('pane scroll: reopening a person and switching mode start at the top', () => withPanes({}, async root => {
  crmClick(root, 'data-crm-person', { crmPerson: '1' }); await tick();
  root.pane('.crm-card').scrollTop = 300;
  crmClick(root, 'data-crm-close');
  crmClick(root, 'data-crm-person', { crmPerson: '1' }); await tick();
  assert.equal(root.pane('.crm-card').scrollTop, 0);
  root.pane('.ld-list').scrollTop = 500;
  crmClick(root, 'data-crm-mode', { crmMode: 'debts' }); await tick();
  assert.equal(root.pane('.ld-list').scrollTop, 0);
}));

test('funnel: facets partition total, unknown and unsplit cancel go to other', async () => {
  const { funnelCounts, funnelHtml } = await import('../js/views/crm.js');
  const facets = { stage: { form: 4, talk: 2, cancel: 4, none: 3, future: 2 }, status: { declined: 2, postponed: 1 } };
  const counts = funnelCounts(facets, 15);
  assert.equal(Object.values(counts).reduce((a, b) => a + b, 0), 15);
  assert.equal(counts.other, 3);
  const html = funnelHtml(facets, 15);
  assert.match(html, /Анкета/); assert.match(html, />4</);
  assert.doesNotMatch(html, /data-crm-stage="none"/);
  const { FUNNEL_STAGES } = await import('../js/funnel-stages.mjs');
  const call = { key: 'call_set', label: 'Созвон назначен', match: {}, recorded: false, group: 'line' };
  const own = funnelHtml(facets, 15, 'all', [call, ...FUNNEL_STAGES]);
  assert.match(own, /Созвон назначен[\s\S]*?нет данных/); assert.match(own, /не записывается в CRM/);
  assert.doesNotMatch(own, /data-crm-stage="call_set"/);
});
test('funnel: overlapping stage and status populations never give a wrong «Другое» count', async () => {
  const { funnelCounts, funnelHtml } = await import('../js/views/crm.js');
  // A: stage partial + status declined, B: stage future + status open. B belongs to «Другое», A to two tiles.
  const facets = { stage: { partial: 1, future: 1 }, status: { declined: 1, open: 1 } };
  assert.equal(funnelCounts(facets, 2).other, null);
  const html = funnelHtml(facets, 2);
  assert.doesNotMatch(html, /data-crm-stage="other"/);
  const other = html.match(/<button[^>]*>(?:(?!<\/button>)[\s\S])*?<span class="ld-kpi-l">Другое<\/span>[\s\S]*?<\/button>/)[0];
  assert.match(other, /disabled/); assert.match(other, /нет данных/); assert.doesNotMatch(other, /<b[^>]*>0</);
  // the contract holds (outcomes sit inside cancel): the residual is still counted
  const ok = { stage: { form: 4, cancel: 4, none: 3, future: 2 }, status: { declined: 2, postponed: 1 } };
  assert.equal(funnelCounts(ok, 13).other, 3);
  // more outcome people than stage totals allow: unavailable, the other tiles keep their own numbers
  const over = funnelCounts({ stage: { form: 1 }, status: { declined: 5 } }, 1);
  assert.equal(over.other, null); assert.equal(over.form, 1); assert.equal(over.declined, 5);
});
test('funnel css: the stage tiles are ONE horizontally scrolling strip at every width', async () => {
  const { readFileSync } = await import('node:fs');
  const css = readFileSync(new URL('../css/app.css', import.meta.url), 'utf8');
  const strip = css.match(/\.crm-screen \.crm-funnel \.crm-stage-strip \{[^}]*\}/g) || [];
  assert.equal(strip.length, 1, 'one strip rule, no wide-screen override');
  assert.match(strip[0], /display:\s*flex/); assert.match(strip[0], /overflow-x:\s*auto/);
  assert.doesNotMatch(css, /\.crm-stage-strip[^{}]*\{[^}]*(?:display:\s*grid|grid-template-columns|overflow:\s*visible)/);
  assert.doesNotMatch(css, /@media \(min-width: 1200px\)\s*\{\s*\.crm-funnel/, 'the scroll fade stays on wide screens too');
});
test('funnel css: a tile snapped or scrolled to the start stays clear of the 24px left edge fade', async () => {
  const { readFileSync } = await import('node:fs');
  const css = readFileSync(new URL('../css/app.css', import.meta.url), 'utf8');
  const strip = css.match(/\.crm-screen \.crm-funnel \.crm-stage-strip \{[^}]*\}/)[0];
  const fade = Number(css.match(/\.crm-funnel::before, \.crm-funnel::after \{[^}]*width:\s*(\d+)px/)[1]);
  // scroll-padding is what scroll-snap and scrollIntoView({inline:'start'}) align to: it must start after the fade, or the selected tile is washed out
  const pad = strip.match(/scroll-padding-inline:\s*(\d+)px(?:\s+(\d+)px)?/);
  assert.ok(pad, 'the strip declares scroll-padding-inline');
  assert.ok(Number(pad[1]) >= fade, `scroll-padding-inline-start ${pad[1]}px is inside the ${fade}px fade`);
});
test('row css: the name button keeps no 40px floor of its own (no blank band above the chips); a finger still hits 40px through an invisible ::after', async () => {
  const { readFileSync } = await import('node:fs');
  const css = readFileSync(new URL('../css/app.css', import.meta.url), 'utf8');
  const open = css.match(/html \.crm-screen \.ld-list \.ld-row > \.crm-row-open \{[^}]*\}/);
  assert.ok(open, 'a rule that out-ranks the phone tap floor (:is(.ld, .crm-screen) :is(button, ...) { min-height: 40px })');
  assert.match(open[0], /min-height:\s*0/); assert.match(open[0], /position:\s*relative/);
  const hit = css.match(/\.crm-row-open::after \{[^}]*\}/);
  assert.ok(hit, 'the hit area is stretched by a pseudo-element');
  assert.match(hit[0], /inset:\s*-11px 0/); assert.match(hit[0], /content:\s*""/);
});
test('funnel: filter, active tile, more and all share one query contract', async () => {
  const { funnelHtml } = await import('../js/views/crm.js');
  const paths = [];
  const ctl = createCrm({ get: async path => {
    paths.push(path);
    return { items: [], facets: { stage: { talk: 8 }, status: {} }, total: 8, has_more: true, next_cursor: 'next' };
  } });
  await ctl.list(); await ctl.setStage('talk'); await ctl.list(true);
  assert.equal(new URL(paths[1], 'https://local').searchParams.get('stage'), 'talk');
  assert.equal(new URL(paths[2], 'https://local').searchParams.get('stage'), 'talk');
  assert.match(paths[2], /cursor=next/);
  assert.match(funnelHtml(ctl.state.facets, ctl.state.total, ctl.state.stage), /data-crm-stage="talk" aria-pressed="true"/);
  await ctl.setStage('declined');
  assert.equal(new URL(paths.at(-1), 'https://local').searchParams.get('status'), 'declined');
  await ctl.setStage('all');
  assert.equal(new URL(paths.at(-1), 'https://local').searchParams.has('stage'), false);
  assert.equal(new URL(paths.at(-1), 'https://local').searchParams.has('status'), false);
  assert.equal(new URL(paths.at(-1), 'https://local').searchParams.has('cursor'), false);
  assert.equal(paths.length, 5);
});
test('funnel: injectable config renames, reorders, adds and escapes stages', async () => {
  const { FUNNEL_STAGES } = await import('../js/funnel-stages.mjs');
  const { funnelHtml } = await import('../js/views/crm.js');
  const config = [{ key: 'extra', label: '<Added>', match: { stage: ['extra'] }, recorded: true, group: 'line' },
    ...FUNNEL_STAGES.map(s => s.key === 'form' ? { ...s, label: '<Form>' } : s)];
  const html = funnelHtml({ stage: { extra: 2, form: 1 } }, 3, 'all', config);
  assert.ok(html.indexOf('&lt;Added&gt;') < html.indexOf('&lt;Form&gt;'));
  assert.doesNotMatch(html, /<Added>|<Form>/);
  assert.match(personsHtml([{ person_id: '1', display_name: '<Name>', stage: 'extra' }], null, config), /&lt;Added&gt;/);
  assert.match(personsHtml([{ person_id: '1', display_name: '<Name>' }]), /&lt;Name&gt;/);
});
test('badges: stage and status collapse only when the stage is the outcome of that very status, never on equal labels', async () => {
  const { FUNNEL_STAGES } = await import('../js/funnel-stages.mjs');
  const { personCardHtml } = await import('../js/views/crm.js');
  const titles = html => [...html.matchAll(/<span class="ld-badge crm-tone-[a-z]+" title="([^"]*)"/g)].map(m => m[1]);
  const rowBadges = p => titles(personsHtml([p]));
  const cardBadges = p => titles(personCardHtml(p, []).match(/<div class="crm-person-status">([\s\S]*?)<\/div>/)[1]);
  // Intended case: the outcome tile «Отказ» and the status declined are one outcome, shown once.
  const declined = { person_id: '1', stage: 'cancel', status: 'declined' };
  assert.deepEqual(rowBadges(declined), ['Отказ']);
  assert.deepEqual(cardBadges(declined), ['Отказ']);
  // Collision 1: unknown stage + unknown status are two fields that both read «Другое».
  const unknown = { person_id: '1', stage: 'future_stage', status: 'future_status' };
  assert.deepEqual(rowBadges(unknown), ['Другое', 'Другое']);
  assert.deepEqual(cardBadges(unknown), ['Другое', 'Другое']);
  // Collision 2: an accepted custom stage label «Купил» does not hide the status bought.
  const stages = FUNNEL_STAGES.map(s => s.key === 'form' ? { ...s, label: 'Купил' } : s);
  const bought = { person_id: '1', stage: 'form', status: 'bought' };
  assert.deepEqual(titles(personsHtml([bought], null, stages)), ['Купил', 'Купил']);
  assert.deepEqual(titles(personCardHtml(bought, [], stages).match(/<div class="crm-person-status">([\s\S]*?)<\/div>/)[1]), ['Купил', 'Купил']);
});
test('funnel: config guard validates unique keys, parameters and default order', async () => {
  const { FUNNEL_STAGES, validateStages } = await import('../js/funnel-stages.mjs');
  assert.deepEqual(FUNNEL_STAGES.map(s => s.key), ['registered', 'form', 'new', 'talk', 'terms', 'awaiting', 'partial', 'paid', 'postponed', 'declined', 'no_response', 'refund', 'none', 'other']);
  assert.doesNotThrow(() => validateStages(FUNNEL_STAGES));
  assert.throws(() => validateStages([...FUNNEL_STAGES, FUNNEL_STAGES[0]]));
  assert.throws(() => validateStages(FUNNEL_STAGES.map(s => s.key === 'form' ? { ...s, match: { tag: ['x'] } } : s)));
});
test('person: bot tenure and last message; card badges, tenure, tags, history order', async () => {
  const { personCardHtml } = await import('../js/views/crm.js');
  // The card has no created_at: the bot date is bot.started_at. The list's created_at is the first form / order, not the bot.
  const p = { person_id: '1', display_name: '<Name>', stage: 'talk', status: 'open',
    bot: { started_at: new Date(Date.now() - 3 * 86400000).toISOString() }, last_inbound_at: '2026-11-01T12:00:00Z', tags: [{ kind: 'pain', tag: '<Tag>', origin: 'ai' }] };
  assert.match(personsHtml([{ ...p, created_at: p.bot.started_at }]), /лид 3 дн\./);
  assert.doesNotMatch(personsHtml([{ ...p, created_at: p.bot.started_at }]), /в боте/);
  assert.match(personsHtml([p]), /Последнее сообщение/);
  const html = personCardHtml(p, [{ kind: 'note', body: '<History>' }]);
  const markers = ['В работе', 'В боте с', '&lt;Tag&gt;', 'Переписка', '&lt;History&gt;'];
  markers.forEach((m, i) => { assert.ok(html.includes(m)); if (i) assert.ok(html.indexOf(markers[i - 1]) < html.indexOf(m)); });
});

test('funnel DOM: clicks filter, reset list scroll, preserve paging scroll and restore filter', async () => {
  const { renderCrm, leaveCrm } = await import('../js/views/crm.js');
  const oldFetch = globalThis.fetch;
  const paths = [], root = paneRoot();
  globalThis.fetch = async path => {
    paths.push(path);
    if (!path.includes('/persons?')) return response({ items: [] });
    return response({ items: [{ person_id: path.includes('cursor=') ? '2' : '1', stage: 'talk' }],
      total: path.includes('stage=') ? 2 : 9, facets: { stage: { talk: 2, form: path.includes('stage=') ? 0 : 7 } },
      has_more: !path.includes('cursor='), next_cursor: 'next' });
  };
  try {
    await renderCrm(root);
    root.pane('.ld-list').scrollTop = 400;
    crmClick(root, 'data-crm-stage', { crmStage: 'talk' }); await tick();
    assert.equal(root.pane('.ld-list').scrollTop, 0);
    assert.match(root.innerHTML, /data-crm-stage="talk" aria-pressed="true"/);
    assert.match(root.innerHTML, />7</); // Unfiltered facets survive a filtered response.
    root.pane('.ld-list').scrollTop = 200;
    crmClick(root, 'data-crm-more'); await tick();
    assert.match(paths.at(-1), /stage=talk&cursor=next/);
    assert.equal(root.pane('.ld-list').scrollTop, 200);
    await renderCrm(root);
    assert.match(root.innerHTML, /data-crm-stage="talk" aria-pressed="true"/);
    assert.match(root.innerHTML, /data-crm-person="2"/);
    crmClick(root, 'data-crm-stage', { crmStage: 'all' }); await tick();
    assert.match(root.innerHTML, /data-crm-stage="all" aria-pressed="true"/);
    assert.doesNotMatch(paths.at(-1), /stage=|status=|cursor=/);
  } finally { leaveCrm(); globalThis.fetch = oldFetch; }
});
test('funnel: stale pages cannot replace a new filter and count-only stages never request', async () => {
  let release;
  const paths = [];
  const ctl = createCrm({ get: path => {
    paths.push(path);
    return path.includes('stage=talk') ? new Promise(resolve => { release = resolve; })
      : Promise.resolve({ items: [{ person_id: '2' }], total: 1, facets: { stage: { form: 1 } } });
  } });
  const old = ctl.setStage('talk');
  await ctl.setStage('form');
  release({ items: [{ person_id: '1' }] }); await old;
  assert.equal(ctl.state.items[0].person_id, '2');
  for (const key of ['diag_set', 'diag_done', 'none', 'other', '<invalid>']) await ctl.setStage(key);
  assert.equal(paths.length, 2);
});
test('funnel: custom config drives controller OR queries and rejects overlapping counts', async () => {
  const { FUNNEL_STAGES, validateStages } = await import('../js/funnel-stages.mjs');
  const stages = FUNNEL_STAGES.map(s => s.key === 'form' ? { ...s, match: { stage: ['form', 'extra'] } } : s);
  let path;
  const ctl = createCrm({ stages, get: async value => { path = value; return { items: [] }; } });
  await ctl.setStage('form');
  assert.equal(new URL(path, 'https://local').searchParams.get('stage'), 'form,extra');
  assert.throws(() => validateStages([...stages, { key: 'duplicate', label: 'Duplicate', match: { stage: ['extra'] }, recorded: true, group: 'line' }]));
});
test('person: missing or invalid tenure is not invented and latest message wins', async () => {
  const { elapsedDays } = await import('../js/format.js');
  for (const value of [null, '', 'bad', '2026-02-30']) assert.equal(elapsedDays(value), null);
  assert.equal(elapsedDays('2026-11-01T12:00:00Z', Date.parse('2026-11-04T11:59:59Z')), 2);
  assert.doesNotMatch(personsHtml([{ person_id: '1' }]), /лид 0|в боте/);
  assert.match(personsHtml([{ person_id: '1', last_inbound_at: '2026-11-01T12:00:00Z', last_outbound_at: '2026-11-02T12:00:00Z' }]), /Последнее сообщение 02.11/);
});
test('funnel: other filters unknown stages when the residual is representable', async () => {
  const { funnelHtml } = await import('../js/views/crm.js');
  const paths = [];
  const facets = { stage: { form: 1, future: 2, another: 3 }, status: {} };
  const ctl = createCrm({ get: async path => { paths.push(path); return { items: [], facets, total: 6 }; } });
  await ctl.list();
  assert.match(funnelHtml(facets, 6), /data-crm-stage="other"/);
  await ctl.setStage('other');
  assert.equal(new URL(paths.at(-1), 'https://local').searchParams.get('stage'), 'future,another');
  assert.doesNotMatch(funnelHtml({ stage: { future: 2, cancel: 1 } }, 3), /data-crm-stage="other"/);
});

// DM history in the person card (kind=dm of the CRM timeline) and the verified outcome-tile query.
const dmItem = (n, author = 'person', extra = {}) => ({ kind: 'dm', type: 'message', at: `2026-11-0${n}T09:${10 + n}:00Z`, text: `msg-${n}`,
  text_truncated: false, untrusted_text: true, author, media: null, chat_tg_id: 7, msg_id: n, data: {}, ...extra });
const dmApi = (pages) => {
  const paths = [];
  const get = async path => {
    paths.push(path);
    if (path.includes('/persons?')) return { items: [{ person_id: '1' }], total: 1, facets: { stage: { talk: 1 }, status: {} } };
    if (!path.includes('/timeline?')) return { person_id: '1', display_name: 'Анна', stage: 'talk' };
    const q = new URL(path, 'https://local').searchParams;
    if (q.get('kinds') !== 'dm') return { items: [{ kind: 'note', body: 'event-note' }], has_more: false };
    return pages[q.get('before') ?? 'first'] ?? { items: [], has_more: false };
  };
  return { paths, get };
};
test('dm history: opening correspondence asks kinds=dm separately and keeps the event feed request as is', async () => {
  const api = dmApi({ first: { items: [dmItem(2, 'founder'), dmItem(1)], has_more: false } });
  const ctl = createCrm({ get: api.get });
  await ctl.select('1');
  await ctl.openDm();
  const queries = api.paths.filter(p => p.includes('/timeline?')).map(p => new URL(p, 'https://local').searchParams);
  assert.equal(queries.length, 2);
  assert.equal(queries.filter(q => q.get('kinds') === 'dm').length, 1);
  assert.equal(queries.find(q => q.get('kinds') !== 'dm').get('kinds'), 'note,status,touch,payment,order,promise,next_action,tag');
  assert.equal(ctl.state.dm.items.length, 2);
  assert.equal(ctl.state.timeline.length, 1);
});
test('dm history: bubbles sit left for the lead and right for us, with time, media and truncation marks', async () => {
  const { personCardHtml } = await import('../js/views/crm.js');
  const dm = { open: true, loaded: true, items: [dmItem(1, 'person'), dmItem(2, 'founder', { media: { kind: 'photo' }, text: '' }),
    dmItem(3, 'person', { text: 'long long', text_truncated: true })] };
  const html = personCardHtml({ person_id: '1', display_name: 'Анна' }, [{ kind: 'note', body: 'event-note' }], undefined, dm);
  assert.match(html, /dm-row dm-lead[\s\S]*msg-1/);
  assert.match(html, /dm-row dm-founder[\s\S]*dm-att[\s\S]*Вложение/);
  assert.match(html, /dm-time[^>]*>\d\d:\d\d</);
  assert.match(html, /long long[\s\S]*Текст обрезан/);
  assert.doesNotMatch(html, /Архив сообщений недоступен/);
  assert.ok(html.indexOf('Переписка') < html.indexOf('event-note') && html.indexOf('event-note') < html.indexOf('Основной контакт'));
  assert.ok(html.indexOf('msg-1') < html.indexOf('long long'));
});
test('dm history: message text is escaped, never HTML, and links are not activated', async () => {
  const { personCardHtml } = await import('../js/views/crm.js');
  const dm = { open: true, loaded: true, items: [dmItem(1, 'person', { text: '<script>alert(1)</script> https://evil.example/<img src=x onerror=1>' })] };
  const html = personCardHtml({ person_id: '1' }, [], undefined, dm);
  assert.ok(!html.includes('<script>')); assert.ok(!html.includes('<img'));
  assert.match(html, /&lt;script&gt;alert\(1\)&lt;\/script&gt;/);
  assert.doesNotMatch(html, /<a /);
});
test('dm history: older messages come through the cursor and are prepended once', async () => {
  const api = dmApi({ first: { items: [dmItem(4, 'founder'), dmItem(3)], has_more: true, next_cursor: 'c+/=' },
    'c+/=': { items: [dmItem(3), dmItem(2), dmItem(1)], has_more: false } });
  const ctl = createCrm({ get: api.get });
  await ctl.select('1');
  await ctl.openDm();
  const { personCardHtml } = await import('../js/views/crm.js');
  assert.match(personCardHtml({ person_id: '1' }, [], undefined, ctl.state.dm), /data-crm-dm-more[^>]*>Показать ещё/);
  await ctl.loadDm(true);
  assert.match(api.paths.at(-1), /kinds=dm/); assert.match(api.paths.at(-1), /before=c%2B%2F%3D/);
  assert.deepEqual(ctl.state.dm.items.map(m => m.msg_id).sort(), [1, 2, 3, 4]);
  const html = personCardHtml({ person_id: '1' }, [], undefined, ctl.state.dm);
  assert.doesNotMatch(html, /data-crm-dm-more/);
  assert.ok(html.indexOf('msg-1') < html.indexOf('msg-2') && html.indexOf('msg-3') < html.indexOf('msg-4'));
  assert.equal(html.split('msg-3').length, 2);
});
test('dm history: no messages shows an honest empty state; a failed request keeps the events and offers a retry', async () => {
  const { personCardHtml } = await import('../js/views/crm.js');
  assert.match(personCardHtml({ person_id: '1' }, [], undefined, { open: true, loaded: true, items: [] }), /Переписки в архиве нет/);
  assert.doesNotMatch(personCardHtml({ person_id: '1' }, [], undefined, { open: true, loaded: false, items: [], busy: true }), /Переписки в архиве нет/);
  const ctl = createCrm({ get: async path => {
    if (!path.includes('/timeline?')) return { person_id: '1' };
    if (path.includes('kinds=dm')) throw new Error('boom');
    return { items: [{ kind: 'note', body: 'event-note' }] };
  } });
  await ctl.select('1');
  await ctl.openDm();
  assert.equal(ctl.state.timeline.length, 1);
  const html = personCardHtml({ person_id: '1' }, ctl.state.timeline, undefined, ctl.state.dm);
  assert.match(html, /Не удалось загрузить переписку/); assert.match(html, /data-crm-dm-retry/);
  assert.doesNotMatch(html, /Переписки в архиве нет/);
});
test('dm history DOM: older-messages button and retry go through the click handler', async () => {
  const { renderCrm, leaveCrm } = await import('../js/views/crm.js');
  const oldFetch = globalThis.fetch, root = crmRoot();
  const api = dmApi({ first: { items: [dmItem(2)], has_more: true, next_cursor: 'older' }, older: { items: [dmItem(1, 'founder')], has_more: false } });
  globalThis.fetch = async path => response(await api.get(path));
  try {
    await renderCrm(root);
    crmClick(root, 'data-crm-person', { crmPerson: '1' }); await tick(); await tick();
    crmClick(root, 'data-crm-dm-open'); await tick();
    assert.match(root.innerHTML, /msg-2/); assert.doesNotMatch(root.innerHTML, /msg-1/);
    crmClick(root, 'data-crm-dm-more'); await tick();
    assert.match(root.innerHTML, /msg-1/); assert.doesNotMatch(root.innerHTML, /data-crm-dm-more/);
  } finally { leaveCrm(); globalThis.fetch = oldFetch; }
});
test('dm history: demo mode hides and never requests the correspondence', async () => {
  const { personCardHtml } = await import('../js/views/crm.js');
  const api = dmApi({ first: { items: [dmItem(1)] } });
  setDemoMode(true);
  try {
    const ctl = createCrm({ get: api.get });
    await ctl.select('1');
    await ctl.openDm();
    assert.ok(!api.paths.some(p => p.includes('kinds=dm')));
    assert.doesNotMatch(personCardHtml({ person_id: '1' }, [], undefined, { open: true, loaded: true, items: [dmItem(1)] }), /msg-1/);
  } finally { setDemoMode(false); }
});
test('funnel: outcome tiles query the counted status population (status alone); «Без этапа» is a count-only tile that says why', async () => {
  const { funnelHtml } = await import('../js/views/crm.js');
  const paths = [];
  const facets = { stage: { cancel: 6, none: 2 }, status: { declined: 3, postponed: 2, no_response: 1 } };
  const ctl = createCrm({ get: async path => { paths.push(path); return { items: [], facets, total: 8 }; } });
  await ctl.list();
  for (const status of ['declined', 'postponed', 'no_response']) {
    await ctl.setStage(status);
    const q = new URL(paths.at(-1), 'https://local').searchParams;
    assert.equal(q.has('stage'), false); assert.equal(q.get('status'), status);
    assert.equal(ctl.state.total, 8); assert.deepEqual(ctl.state.facets, facets);
  }
  assert.match(funnelHtml(facets, 8), /data-crm-stage="declined"/);
  assert.match(funnelHtml(facets, 8), /disabled[^>]*title="Людей без этапа нельзя отфильтровать: только счётчик"/);
});
test('dm history: a voice message keeps its marker and shows the escaped transcript', async () => {
  const { personCardHtml } = await import('../js/views/crm.js');
  const dm = { open: true, loaded: true, items: [dmItem(1, 'person', { media: { kind: 'voice' }, text: '[голосовое 0:11] Расшифровка: <b>позвоните</b> завтра' })] };
  const html = personCardHtml({ person_id: '1' }, [], undefined, dm);
  assert.match(html, /Голосовое 0:11/);
  assert.match(html, /dm-transcript[^>]*>&lt;b&gt;позвоните&lt;\/b&gt; завтра/);
  assert.ok(!html.includes('<b>позвоните'));
});

// The screen must read the shapes the CRM service really sends.
test('tag objects keep their kind as a quiet marker, group by kind, and an unavailable tag service prints nothing', async () => {
  const { personCardHtml } = await import('../js/views/crm.js');
  const tags = [{ kind: 'custom', tag: 'свой', origin: 'founder' }, { kind: 'temp', tag: 'горячий', origin: 'ai' },
    { kind: 'source', tag: 'вебинар', origin: 'system' }, { kind: 'pain', tag: 'Нет времени', origin: 'ai' }];
  const html = personCardHtml({ person_id: '1', tags }, []);
  for (const t of ['свой', 'горячий', 'вебинар', 'Нет времени']) assert.ok(html.includes(t));
  assert.match(html, /title="[^"]*источник[^"]*"/); assert.match(html, /crm-tag-temp/);
  assert.ok(html.indexOf('горячий') < html.indexOf('вебинар') && html.indexOf('вебинар') < html.indexOf('Нет времени') && html.indexOf('Нет времени') < html.indexOf('свой'));
  const none = personsHtml([{ person_id: '1', tags: [] }]) + personCardHtml({ person_id: '1', tags: [] }, []);
  assert.doesNotMatch(none, /нет тегов|Тегов нет|crm-tag/);
  const ctl = createCrm({ get: async () => ({ items: [{ person_id: '1' }], tags_unavailable: true, total: 1, facets: {} }) });
  await ctl.list();
  assert.doesNotMatch(personsHtml(ctl.state.items), /нет тегов|Тегов нет/);
});
test('the card prints the bot date from bot.started_at, else «Лид с» from the earliest card date, never an empty dash', async () => {
  const { personCardHtml } = await import('../js/views/crm.js');
  const days = n => new Date(Date.now() - n * 86400000).toISOString();
  const bot = personCardHtml({ person_id: '1', bot: { started_at: days(8) }, applications: [{ created_at: days(30) }] }, []);
  assert.match(bot, /В боте с \d\d\.\d\d[^<]* · 8 дн\./); assert.doesNotMatch(bot, /Лид с/);
  const lead = personCardHtml({ person_id: '1', applications: [{ created_at: days(12) }, { created_at: days(40) }, { created_at: 'junk' }],
    orders: [{ created_at: days(20) }], webinar: [{ created_at: days(25) }] }, []);
  assert.match(lead, /Лид с \d\d\.\d\d[^<]* · 40 дн\./); assert.doesNotMatch(lead, /В боте/);
  const empty = personCardHtml({ person_id: '1' }, []);
  assert.doesNotMatch(empty, /В боте|Лид с|ld-when/); assert.doesNotMatch(empty, /с —/);
});
test('timeline items read text, author, label and amounts from the real item shape', () => {
  const item = (kind, extra = {}) => ({ kind, type: kind, at: '2026-11-03T10:20:00Z', text: null, text_truncated: false, untrusted_text: false,
    author: null, media: null, chat_tg_id: null, msg_id: null, data: {}, label: null, ...extra });
  const html = timelineHtml([
    item('note', { type: 'manual', text: '<b>Созвон</b> в пятницу', untrusted_text: true, author: 'founder' }),
    item('note', { type: 'ai', text: 'Длинная заметка', text_truncated: true, author: 'agent' }),
    item('payment', { author: 'system', data: { amount_minor: 1234500, currency: 'RUB' } }),
    item('promise', { data: { due_date: '2026-11-20', amount_minor: 500000, currency: 'RUB' } }),
    item('tag', { data: { tag: '<tag>', actor: 'sales-bot' } }),
    item('future_kind', { label: 'Новая метка' }),
  ]);
  assert.match(html, /&lt;b&gt;Созвон&lt;\/b&gt; в пятницу/); assert.ok(!html.includes('<b>Созвон'));
  assert.match(html, /Длинная заметка[\s\S]*Текст обрезан/);
  for (const v of ['Владелец', 'Агент', 'Система', '20.11', '&lt;tag&gt;', 'sales-bot', 'Новая метка']) assert.ok(html.includes(v), v);
  assert.match(html, /12\s?345/); assert.match(html, /5\s?000/); // the number grouping may use a no-break space
  assert.doesNotMatch(html, /Автор: —|undefined|\[object Object\]/);
});
test('debts rows take the stage label from the funnel config, not «Другое»', () => {
  const html = debtsHtml(['form', 'new', 'talk', 'terms', 'awaiting', 'partial', 'refund'].map((stage, i) => ({ person_id: String(i + 1), stage, kind: 'reply' })));
  for (const label of ['Анкета', 'Новый', 'В работе', 'Условия', 'Ждём оплату', 'Предоплата', 'Возврат']) assert.ok(html.includes(label), label);
  assert.doesNotMatch(html, /Другое/);
});
test('row: reply debt and status reason / date from the list item', () => {
  const html = personsHtml([
    { person_id: '1', stage: 'talk', owes_reply: true, reply_age_minutes: 300 },
    { person_id: '2', stage: 'cancel', status: 'declined', status_reason: 'price' },
    { person_id: '3', stage: 'cancel', status: 'postponed', status_reason: 'not_now', status_until: '2026-12-20' },
    { person_id: '4', stage: 'talk', owes_reply: false, reply_age_minutes: 300 },
  ]);
  assert.match(html, /ждёт ответа 5 ч/); assert.match(html, /цена/); assert.match(html, /до 20\.12/);
  assert.equal(html.split('ждёт ответа').length, 2);
  assert.doesNotMatch(html, /undefined|null/);
});

test('compact funnel: one keyboard scroll strip preserves config order and mutes zero counts', async () => {
  const { funnelHtml } = await import('../js/views/crm.js');
  const { FUNNEL_STAGES } = await import('../js/funnel-stages.mjs');
  const html = funnelHtml({ stage: {}, status: {} }, 0);
  assert.equal((html.match(/class="ld-kpis crm-stage-strip"/g) || []).length, 1);
  assert.match(html, /tabindex="0" aria-label="Этапы"/);
  assert.doesNotMatch(html, /crm-outcomes/);
  assert.match(html, /crm-stage-zero/);
  let previous = -1;
  for (const stage of FUNNEL_STAGES) {
    const position = html.indexOf('>' + stage.label + '</span>');
    assert.ok(position > previous);
    previous = position;
  }
});
test('dm lazy: closed history is absent, first open fetches once and reopening uses cache', async () => {
  const { personCardHtml } = await import('../js/views/crm.js');
  const api = dmApi({ first: { items: [dmItem(1)], has_more: false } });
  const ctl = createCrm({ get: api.get });
  await ctl.select('1');
  assert.equal(api.paths.filter(p => p.includes('kinds=dm')).length, 0);
  let html = personCardHtml(ctl.state.card, ctl.state.timeline, undefined, ctl.state.dm);
  assert.match(html, /data-crm-dm-open aria-expanded="false"/);
  assert.doesNotMatch(html, /crm-dm-thread|<dialog/);
  await ctl.openDm();
  html = personCardHtml(ctl.state.card, [], undefined, ctl.state.dm);
  assert.match(html, /<dialog[^>]*aria-modal="true"/);
  assert.match(html, /data-crm-dm-close/);
  assert.match(html, /msg-1/);
  ctl.closeDm();
  html = personCardHtml(ctl.state.card, [], undefined, ctl.state.dm);
  assert.match(html, /Переписка<\/span><small class="crm-dm-date">1<\/small>/);
  assert.doesNotMatch(html, /msg-1|<dialog/);
  await ctl.openDm();
  assert.equal(api.paths.filter(p => p.includes('kinds=dm')).length, 1);
});

test('dm dialog DOM: bottom on open, prepend keeps position, Escape restores trigger focus', async () => {
  const { renderCrm, leaveCrm } = await import('../js/views/crm.js');
  const oldFetch = globalThis.fetch;
  const api = dmApi({ first: { items: [dmItem(3), dmItem(2)], has_more: true, next_cursor: 'older' },
    older: { items: [dmItem(1)], has_more: false } });
  globalThis.fetch = async path => response(await api.get(path));
  let html = '', nodes = {}, opened = 0, returned = 0;
  const root = { contains: () => true, querySelector: selector => nodes[selector] || null };
  Object.defineProperty(root, 'innerHTML', {
    get: () => html,
    set: value => {
      html = value;
      nodes = { '[data-crm-dm-open]': { focus() { returned++; } } };
      if (html.includes('<dialog')) {
        const height = (html.match(/class="dm-row/g) || []).length * 100 + (html.includes('data-crm-dm-more') ? 40 : 0);
        nodes['.crm-dm-scroll'] = { scrollTop: 0, scrollHeight: height };
        nodes['.crm-dm-panel'] = { showModal() { opened++; }, querySelector: () => ({ focus() {} }) };
      }
    },
  });
  try {
    await renderCrm(root);
    crmClick(root, 'data-crm-person', { crmPerson: '1' }); await tick();
    assert.equal(nodes['.crm-dm-panel'], undefined);
    crmClick(root, 'data-crm-dm-open'); await tick();
    assert.ok(opened > 0);
    assert.equal(nodes['.crm-dm-scroll'].scrollTop, 240);
    nodes['.crm-dm-scroll'].scrollTop = 30;
    crmClick(root, 'data-crm-dm-more'); await tick();
    assert.equal(nodes['.crm-dm-scroll'].scrollTop, 90); // +100 message, -40 older button.
    let cancelled = false;
    nodes['.crm-dm-panel'].oncancel({ preventDefault() { cancelled = true; } });
    assert.equal(cancelled, true);
    assert.equal(returned, 1);
    assert.doesNotMatch(html, /<dialog|msg-1/);
    crmClick(root, 'data-crm-dm-open'); await tick();
    assert.equal(nodes['.crm-dm-scroll'].scrollTop, 300);
    assert.equal(api.paths.filter(p => p.includes('kinds=dm')).length, 2);
    crmClick(root, 'data-crm-dm-close');
    assert.equal(returned, 2);
  } finally { leaveCrm(); globalThis.fetch = oldFetch; }
});
test('dm dialog DOM: prepend keeps the first visible message where it was even when its own height changes', async () => {
  // Regression: the oldest message lost its «who» label (18 px) once an older message of the same author sat above it,
  // so anchoring on the scroller's bottom moved it. The anchor is the message row itself, found by data-dm-key.
  const { renderCrm, leaveCrm } = await import('../js/views/crm.js');
  const oldFetch = globalThis.fetch;
  const api = dmApi({ first: { items: [dmItem(3), dmItem(2)], has_more: true, next_cursor: 'older' }, older: { items: [dmItem(1)], has_more: false } });
  globalThis.fetch = async path => response(await api.get(path));
  let html = '', nodes = {};
  const layout = () => { // 100 px per row, the oldest row of the first page is 18 px taller (it carries the «who» label); the older button is 40 px
    const keys = [...html.matchAll(/data-dm-key="([^"]+)"/g)].map(m => m[1]);
    let y = html.includes('data-crm-dm-more') ? 40 : 0;
    const rows = keys.map(key => { const h = key === '7:2' && keys.length === 2 ? 118 : 100; const row = { key, top: y, h }; y += h; return row; });
    return { rows, total: y };
  };
  const root = { contains: () => true, querySelector: selector => nodes[selector] || null };
  Object.defineProperty(root, 'innerHTML', {
    get: () => html,
    set: value => {
      html = value; nodes = { '[data-crm-dm-open]': { focus() {} } };
      if (!html.includes('<dialog')) return;
      const scroll = { scrollTop: 0, getBoundingClientRect: () => ({ top: 0 }),
        get scrollHeight() { return layout().total; },
        querySelectorAll: () => layout().rows.map(r => ({ getAttribute: () => r.key, getBoundingClientRect: () => ({ top: r.top - scroll.scrollTop }) })) };
      nodes['.crm-dm-scroll'] = scroll;
      nodes['.crm-dm-panel'] = { showModal() {}, querySelector: () => ({ focus() {} }) };
    },
  });
  try {
    await renderCrm(root);
    crmClick(root, 'data-crm-person', { crmPerson: '1' }); await tick();
    crmClick(root, 'data-crm-dm-open'); await tick();
    const scroll = () => nodes['.crm-dm-scroll'];
    scroll().scrollTop = 40; // the oldest loaded message sits exactly at the top edge, below the «older» button
    const offsetOf = key => layout().rows.find(r => r.key === key).top - scroll().scrollTop;
    assert.equal(offsetOf('7:2'), 0);
    crmClick(root, 'data-crm-dm-more'); await tick();
    assert.equal(offsetOf('7:2'), 0);
  } finally { leaveCrm(); globalThis.fetch = oldFetch; }
});
test('card open on a wide screen: a card that starts in the lower half of the viewport is brought to the top, one already in view is not', async () => {
  // Regression: the first row opened with the page unscrolled puts the card at y=493, its «Переписка» button at the fold.
  const { renderCrm, leaveCrm } = await import('../js/views/crm.js');
  const oldFetch = globalThis.fetch, oldWindow = globalThis.window, oldInner = globalThis.innerHeight;
  globalThis.innerHeight = 768;
  globalThis.window = { scrollY: 0, matchMedia: () => ({ matches: false }), scrollTo() {} };
  globalThis.fetch = async path => response(path.includes('/persons?') ? { items: [{ person_id: '1' }], total: 1, facets: { stage: {}, status: {} } }
    : path.includes('/timeline?') ? { items: [], has_more: false } : path.includes('/agents') ? { items: [] } : { person_id: '1', display_name: 'Анна' });
  try {
    for (const [top, expected] of [[493, 1], [90, 0]]) {
      const scrolls = [];
      const root = { ...crmRoot(), querySelector: sel => sel === '.crm-card' ? { focus() {}, getBoundingClientRect: () => ({ top }), scrollIntoView: o => scrolls.push(o) } : null };
      await renderCrm(root);
      crmClick(root, 'data-crm-person', { crmPerson: '1' }); await tick();
      assert.equal(scrolls.length, expected, `card top ${top}`);
      if (expected) assert.deepEqual(scrolls[0], { block: 'start' });
      leaveCrm();
    }
  } finally { leaveCrm(); globalThis.fetch = oldFetch; globalThis.window = oldWindow; globalThis.innerHeight = oldInner; }
});
test('compact funnel DOM: selected chip is aligned to its start on mount and tap without heading scroll', async () => {
  const { renderCrm, leaveCrm } = await import('../js/views/crm.js');
  const oldFetch = globalThis.fetch;
  const scrolls = [], root = crmRoot();
  root.querySelector = selector => selector.includes('aria-pressed') || selector === '[data-crm-list-head]'
    ? { scrollIntoView: options => scrolls.push({ selector, ...options }) } : null;
  globalThis.fetch = async path => response(path.includes('/persons?')
    ? { items: [], total: 2, facets: { stage: { talk: 2 }, status: {} } } : { items: [] });
  try {
    await renderCrm(root);
    assert.ok(scrolls.length);
    crmClick(root, 'data-crm-stage', { crmStage: 'talk' }); await tick();
    assert.equal(scrolls.length, 2);
    for (const scroll of scrolls) {
      assert.equal(scroll.selector, '.crm-stage-strip [aria-pressed="true"]');
      assert.equal(scroll.inline, 'start');
      assert.equal(scroll.block, 'nearest');
      assert.equal(scroll.behavior, 'instant');
    }
  } finally { leaveCrm(); globalThis.fetch = oldFetch; }
});
test('dm toggle: existing last-message date appears without rendering history', async () => {
  const { personCardHtml, formatCrmDate } = await import('../js/views/crm.js');
  const date = '2026-11-03T09:10:00Z';
  const html = personCardHtml({ person_id: '1', last_inbound_at: date }, []);
  assert.ok(html.includes('<small class="crm-dm-date">' + formatCrmDate(date) + '</small>'));
  assert.doesNotMatch(html, /<dialog|crm-dm-thread/);
});
test('timeline: sent terms and a tag of a known kind are shown in Russian, not by their code', () => {
  const at = '2026-11-03T10:20:00Z';
  const html = timelineHtml([
    { kind: 'touch', type: 'terms_sent', at, data: { direction: 'outbound' }, label: null },
    { kind: 'tag', type: 'tag_added', at, data: { kind: 'stage', tag: 'paid', actor_kind: 'agent' }, label: null },
    { kind: 'tag', type: 'tag_added', at, data: { kind: 'custom', tag: 'paid' }, label: null },
  ]);
  assert.match(html, /<b>Условия отправлены<\/b>/); assert.doesNotMatch(html, /terms_sent/);
  assert.match(html, /title="этап: Оплачено">Оплачено</);
  assert.equal(html.split('>paid<').length, 2); // a tag somebody wrote by hand stays as written
});
test('dm history: our side is «Мы»: the archive cannot tell the owner from an agent', async () => {
  const { personCardHtml } = await import('../js/views/crm.js');
  const html = personCardHtml({ person_id: '1' }, [], undefined, { open: true, loaded: true, items: [dmItem(1), dmItem(2, 'founder')] });
  assert.match(html, /dm-founder"[^>]*><div class="dm-bubble"><div class="dm-who">Мы</);
  assert.match(html, /<div class="dm-who">Лид</); assert.doesNotMatch(html, /Владелец/);
});
