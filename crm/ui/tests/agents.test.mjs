import { test } from 'node:test';
import assert from 'node:assert/strict';
import * as backend from './fixtures/crmagents.mjs';
import { shareText, agentCardHtml, agentsHtml, createAgents } from '../js/views/crmagents.js';

test('agent-only key scopes replace misleading CRM flags', () => {
  const key = { ...backend.agent.keys[0], scopes: ['crm-csv:r', 'dm-archive:w'],
    flags: { read: false, write: false, contact: false, founder: false } };
  const html = agentCardHtml({ agent: { ...backend.agent, keys: [key] } });
  assert.match(html, /crm-csv:r/);
  assert.match(html, /dm-archive:w/);
  assert.doesNotMatch(html, /(?:read|write|contact|founder): нет/);
});

test('CRM key retains flags and renders escaped scope chips', () => {
  const key = { ...backend.agent.keys[0], scopes: ['crm:read', 'agent:application:read', '<scope>&"'] };
  const html = agentCardHtml({ agent: { ...backend.agent, keys: [key] } });
  assert.match(html, /read: да/);
  assert.match(html, /write: нет/);
  assert.match(html, /<code class="crm-agent-scope">crm:read<\/code>/);
  assert.match(html, /agent:application:read/);
  assert.match(html, /&lt;scope&gt;&amp;&quot;/);
  assert.doesNotMatch(html, /<scope>/);
});

test('shares: denominator 9 is low data; 10 shows percent; null stays unknown', () => {
  assert.equal(shareText({ n: 3, of: 9, share: 1/3 }), '3 из 9 · мало данных');
  assert.equal(shareText({ n: 3, of: 10, share: .3 }), '3 из 10 · 30%');
  assert.equal(shareText({ n: 0, of: 0 }), '0 из 0 · мало данных');
  assert.equal(shareText(null), 'Нет данных');
});
test('404: quiet feature-off state; other failures are retryable errors', async () => {
  for (const status of [404, 502]) {
    const ctl = createAgents({ get: async () => { throw { status }; } });
    await ctl.load();
    assert.equal(ctl.state.phase, status === 404 ? 'off' : 'error');
    assert.match(agentsHtml(ctl.state), status === 404 ? /реестр агентов выключен/ : /Повторить/);
    if (status === 404) assert.doesNotMatch(agentsHtml(ctl.state), /role="alert"/);
  }
});
test('card: only eight hex prefix; no full digest or key rendered in any field', () => {
  const digest = 'a'.repeat(64), secret = 'crmkey_' + 'z'.repeat(48);
  const html = agentCardHtml({ ...backend.card, agent: { ...backend.agent, purpose: digest, host: secret,
    keys: [{ name: 'reader', sha256_prefix: digest, key: secret, sha256: digest,
      scopes: ['crm:read'], flags: { read: true }, state: 'active' }] },
    log: [{ kind: secret, actor: digest }] });
  assert.ok(!html.includes(digest)); assert.ok(!html.includes(secret));
  assert.match(html, /aaaaaaaa/); assert.match(html, /read/);
});
test('list: zero-activity agents retained; baseline, unknown skill and excluded visible', async () => {
  const paths = [];
  const ctl = createAgents({ get: async path => {
    paths.push(path);
    return path.includes('agents:metrics') ? { ...backend.metrics, rows: [backend.founder], excluded: { backfilled: 1, system: 2, ai: 1 } }
      : { ...backend.registry, agents: [{ ...backend.agent, name: 'idle', assignment: null }] };
  } });
  await ctl.load(90, true);
  const html = agentsHtml(ctl.state);
  assert.match(html, /idle/); assert.match(html, /владелец/); assert.match(html, /unknown/);
  assert.match(html, /Исключено системных строк: 4/);
  const q = new URL(paths[1], 'https://local.invalid').searchParams;
  assert.equal(q.get('group_by'), 'skill_version');
  assert.equal(Date.parse(q.get('to')) - Date.parse(q.get('from')), 90 * 86400000);
});
test('stale responses cannot overwrite a later period or disposed card', async () => {
  let release;
  const ctl = createAgents({ get: path => path.includes('agents:metrics')
    ? Promise.resolve({ ...backend.metrics, rows: [] })
    : new Promise(resolve => { release = resolve; }) });
  const pending = ctl.load(); ctl.dispose(); release({ ...backend.registry, agents: [{ ...backend.agent, name: 'old' }] }); await pending;
  assert.equal(ctl.state.agents.length, 0);
});

test('states: loading, empty, malformed response, card error/off and close', async () => {
  const ctl = createAgents({ get: async path => path.includes('agents:metrics') ? { ...backend.metrics, rows: [] }
    : path.endsWith('/agents') ? { ...backend.registry, agents: [] } : Promise.reject({ status: 404 }) });
  assert.match(agentsHtml(ctl.state), /Загрузка агентов/);
  await ctl.load(); assert.match(agentsHtml(ctl.state), /агентов нет/);
  await ctl.select('test'); assert.match(agentsHtml(ctl.state), /реестр агентов выключен/);
  ctl.close(); assert.equal(ctl.state.selected, null);
  const bad = createAgents({ get: async () => ({ unexpected: [] }) });
  await bad.load(); assert.equal(bad.state.phase, 'error');
  await bad.select('test');
  const failedCard = createAgents({ get: async () => { throw { status: 502 }; } });
  await failedCard.select('test'); assert.equal(failedCard.state.cardPhase, 'error');
});
test('card: closed selection ignores delayed response; auth still propagates', async () => {
  const { AuthError } = await import('../js/api.js');
  let resolve, reject;
  const ctl = createAgents({ get: () => new Promise((res, rej) => { resolve = res; reject = rej; }) });
  let pending = ctl.select('test'); ctl.close(); resolve(backend.card); await pending;
  assert.equal(ctl.state.card, null);
  pending = ctl.select('test'); ctl.close(); reject(new AuthError());
  await assert.rejects(pending, AuthError);
});
test('card: caps registry log at 20 and renders actual assignment location', () => {
  const html = agentCardHtml(backend.card);
  assert.match(html, /operator-19/);
  assert.doesNotMatch(html, /operator-20|data-crm-person/);
  assert.match(html, /sales/); assert.match(html, /rules\/sales.md/);
});
test('mapping: all documented metrics, null payments, no false zero or percent', () => {
  const ctl = createAgents();
  Object.assign(ctl.state, { phase: 'ready', agents: backend.registry.agents, rows: backend.metrics.rows });
  const html = agentsHtml(ctl.state);
  for (const text of ['61 с / 601 с', '1 из 2 · мало данных', '11 / 12 / 13', '14 / 15', '2 из 14 · 14%', 'Окно: 16']) assert.ok(html.includes(text));
  assert.match(html, /До оплаты<\/dt><dd>Нет данных/);
});
test('whole CRM prefix 404 reports feature-off to the page', async () => {
  const { renderCrm, leaveCrm } = await import('../js/views/crm.js');
  const oldFetch = globalThis.fetch; let unavailable;
  globalThis.fetch = async () => ({ ok: false, status: 404 });
  try {
    assert.equal(await renderCrm({ innerHTML: '' }, { onUnavailable: status => { unavailable = status; } }), false);
    assert.equal(unavailable, 404);
  } finally { leaveCrm(); globalThis.fetch = oldFetch; }
});

// End-to-end controller/render assertions against the actual backend envelopes.
test('backend card envelope renders nested assignment and registry log without invented people', async () => {
  const card = structuredClone(backend.card);
  card.log[0].payload.note = 'PRIVATE_BODY'; // only allowlisted log fields may reach the markup
  const ctl = createAgents({ get: async path => path.includes('/actions?') ? backend.actionsAnswer() : card });
  await ctl.select('test');
  assert.equal(ctl.state.cardPhase, 'ready');
  const html = agentsHtml(ctl.state);
  for (const text of ['sales', 'abc1234', 'rules/sales.md', 'operator-19']) assert.ok(html.includes(text), text);
  assert.doesNotMatch(html, /operator-20|data-crm-person|PRIVATE_BODY/);
});
test('backend metrics joins agent identity and renders debts, founder and excluded total', async () => {
  const ctl = createAgents({ get: async path => structuredClone(path.includes('agents:metrics') ? backend.metrics : backend.registry) });
  await ctl.load();
  const html = agentsHtml(ctl.state);
  assert.equal((html.match(/data-agent-name="test"/g) || []).length, 1);
  assert.match(html, /Открытые обещания \/ входящие без ответа >10 мин<\/dt><dd>19 \/ 23/);
  assert.match(html, /Просроченные обещания<\/dt><dd>9/);
  assert.match(html, /Исключено системных строк: 12/);
  assert.equal((html.match(/<h3>владелец<\/h3>/g) || []).length, 1);
  assert.doesNotMatch(html, /data-agent-name="founder"|undefined|NaN/); // the owner is a baseline, not an agent
});
test('backend skill grouping preserves two versions and one founder without synthetic duplicate', async () => {
  const ctl = createAgents({ get: async path => structuredClone(path.includes('agents:metrics') ? backend.groupedMetrics : backend.registry) });
  await ctl.load(30, true);
  const html = agentsHtml(ctl.state);
  assert.equal((html.match(/data-agent-name="test"/g) || []).length, 2);
  assert.match(html, /sales@abc1234/);
  assert.match(html, /unknown/);
  assert.equal((html.match(/<h3>владелец<\/h3>/g) || []).length, 1);
});

const loadRegistry = async (registry = backend.registry, metrics = backend.metrics) => {
  const ctl = createAgents({ get: async path => structuredClone(path.includes('agents:metrics') ? metrics : registry) });
  await ctl.load();
  return ctl;
};
test('unregistered keys: env name and hash prefix appear in warning', async () => {
  const ctl = await loadRegistry();
  const html = agentsHtml(ctl.state);
  for (const text of ['Ключи без агента', 'unowned-env-reader', '1234abcd']) assert.ok(html.includes(text), text);
});
test('unassigned debts: backend counts appear', async () => {
  const ctl = await loadRegistry();
  assert.ok(agentsHtml(ctl.state).includes('Без ответа, ничьи: 2 · дольше 10 минут: 1'));
});
test('unregistered keys: missing, non-array and empty collections remain ready without warning', async () => {
  for (const value of [undefined, null, {}, 'invalid', []]) {
    const registry = { ...backend.registry, unregistered_keys: value };
    if (value === undefined) delete registry.unregistered_keys;
    const ctl = await loadRegistry(registry);
    assert.equal(ctl.state.phase, 'ready');
    assert.doesNotMatch(agentsHtml(ctl.state), /Ключи без агента/);
  }
});
test('unregistered keys: redact token patterns and escape fields; ignore extra fields', async () => {
  const token = 'crmkey_' + 'synthetic_test_value';
  const ctl = await loadRegistry({ ...backend.registry, unregistered_keys: [{
    ...backend.registry.unregistered_keys[0], name: `<b>${token}</b>`, state: token,
    extra: 'UNALLOWLISTED_MARKER',
  }] });
  const html = agentsHtml(ctl.state);
  assert.ok(html.includes('&lt;b&gt;[скрыто]&lt;/b&gt;'));
  assert.ok(!html.includes(token));
  assert.doesNotMatch(html, /UNALLOWLISTED_MARKER|<b>crmkey_/);
});
test('unassigned debts: missing and invalid counts are unknown; zero stays zero', async () => {
  for (const unassigned of [undefined, null, { unanswered: -1, unanswered_over_10m: '2' },
    { unanswered: Infinity, unanswered_over_10m: NaN }]) {
    const ctl = await loadRegistry(backend.registry, { ...backend.metrics, unassigned });
    assert.ok(agentsHtml(ctl.state).includes('Без ответа, ничьи: Нет данных · дольше 10 минут: Нет данных'));
  }
  const ctl = await loadRegistry(backend.registry, { ...backend.metrics, unassigned: { unanswered: 0, unanswered_over_10m: 0 } });
  assert.ok(agentsHtml(ctl.state).includes('Без ответа, ничьи: 0 · дольше 10 минут: 0'));
});
test('unowned data: reset at reload and dispose; ignore delayed response', async () => {
  const ctl = await loadRegistry();
  const pending = ctl.load(30);
  assert.deepEqual(ctl.state.unregisteredKeys, []);
  assert.equal(ctl.state.unassigned, null);
  await pending;
  assert.equal(ctl.state.unregisteredKeys.length, 1);
  ctl.dispose();
  assert.deepEqual(ctl.state.unregisteredKeys, []);
  assert.equal(ctl.state.unassigned, null);
  const stale = ctl.load();
  ctl.dispose();
  await stale;
  assert.deepEqual(ctl.state.unregisteredKeys, []);
  assert.equal(ctl.state.unassigned, null);
});

const deferred = () => { let resolve; const promise = new Promise(r => { resolve = r; }); return { promise, resolve }; };
const tick = () => new Promise(resolve => setImmediate(resolve));
const response = data => ({ ok: true, status: 200, json: async () => ({ data }) });
// Like the DOM: «+N» disclosure ancestry is not part of an agent/stage button.
const click = (root, attr, dataset = {}) => root.onclick({ target: { closest: sel => sel === '.crm-chip-more' ? null : ({ dataset, hasAttribute: name => name === attr }) } });
for (const first of ['registry', 'metrics']) for (const status of [404, 502]) {
  test(`${first} ${status} before peer 401 clears HTML and handler, login once`, async () => {
    const { renderCrm, leaveCrm } = await import('../js/views/crm.js');
    const oldFetch = globalThis.fetch, registry = deferred(), metrics = deferred();
    const root = { innerHTML: '', contains: () => true, querySelector: () => null };
    let logins = 0;
    globalThis.fetch = async path => path.includes('agents:metrics') ? metrics.promise
      : path.endsWith('/agents') ? registry.promise : response({ items: [] });
    try {
      await renderCrm(root, { onAuthError: () => logins++ });
      assert.ok(root.innerHTML); assert.equal(typeof root.onclick, 'function');
      (first === 'registry' ? registry : metrics).resolve({ ok: false, status });
      await tick();
      (first === 'registry' ? metrics : registry).resolve({ ok: false, status: 401 });
      await tick();
      assert.equal(logins, 1);
      assert.equal(root.innerHTML, ''); assert.equal(root.onclick, null);
    } finally { leaveCrm(); globalThis.fetch = oldFetch; }
  });
}
for (const reduced of [false, true]) test(`V1: current card scrolls once after render, reduced motion ${reduced}`, async () => {
  const { renderCrm, leaveCrm } = await import('../js/views/crm.js');
  const oldFetch = globalThis.fetch, oldWindow = globalThis.window;
  const older = deferred(), newer = deferred(), calls = [];
  const root = { innerHTML: '', contains: () => true, querySelector: sel => sel === '.crm-agent-layer' ? { scrollIntoView: options => {
    assert.match(root.innerHTML, /crm-agent-card/); calls.push(options);
  } } : null };
  globalThis.window = { matchMedia: () => ({ matches: reduced }) };
  globalThis.fetch = async path => path.includes('/actions?') ? response(backend.actionsAnswer()) : path.endsWith('/old') ? older.promise : path.endsWith('/test') ? newer.promise
    : response(path.includes('agents:metrics') ? backend.metrics : path.endsWith('/agents') ? backend.registry : { items: [] });
  try {
    await renderCrm(root); await tick(); assert.equal(calls.length, 0);
    click(root, 'data-agent-name', { agentName: 'old' });
    click(root, 'data-agent-name', { agentName: 'test' });
    assert.equal(calls.length, 0);
    newer.resolve(response(backend.card)); await tick();
    assert.deepEqual(calls, [{ block: 'start', behavior: reduced ? 'instant' : 'smooth' }]);
    older.resolve(response({ ...backend.card, agent: { ...backend.agent, name: 'old' } })); await tick();
    click(root, 'data-agents-days', { agentsDays: '30' }); await tick();
    assert.equal(calls.length, 1);
    root.querySelector = sel => sel === '.crm-agent-layer' ? {} : null;
    click(root, 'data-agent-name', { agentName: 'test' }); await tick();
    assert.equal(calls.length, 1);
  } finally { leaveCrm(); globalThis.fetch = oldFetch; globalThis.window = oldWindow; }
});
test('period race: independently deferred newer period wins reverse completion', async () => {
  const requests = [];
  const ctl = createAgents({ get: () => { const d = deferred(); requests.push(d); return d.promise; } });
  const old = ctl.load(7), current = ctl.load(30);
  requests[3].resolve({ ...backend.metrics, rows: [backend.founder] });
  requests[2].resolve({ ...backend.registry, agents: [{ ...backend.agent, name: 'new' }] }); await current;
  requests[1].resolve({ ...backend.metrics, rows: [] }); requests[0].resolve(backend.registry); await old;
  assert.equal(ctl.state.days, 30); assert.equal(ctl.state.agents[0].name, 'new');
  assert.deepEqual(ctl.state.rows, [backend.founder]);
});
test('selection race: independently deferred newer agent wins reverse completion', async () => {
  const requests = [];
  const ctl = createAgents({ get: path => { if (path.includes('/actions?')) return Promise.resolve(backend.actionsAnswer()); const d = deferred(); requests.push(d); return d.promise; } });
  const old = ctl.select('old'), current = ctl.select('test');
  requests[1].resolve(backend.card); await current;
  requests[0].resolve({ ...backend.card, agent: { ...backend.agent, name: 'old' } }); await old;
  assert.equal(ctl.state.selected, 'test'); assert.equal(ctl.state.card.agent.name, 'test');
});

// Each request is independently held; CLEAN is checked before releasing its peer.
async function authHarness(run) {
  const { renderCrm, leaveCrm } = await import('../js/views/crm.js');
  const oldFetch = globalThis.fetch;
  const requests = [], scrolls = [];
  let hold = true, logins = 0, unavailable = 0;
  const root = { innerHTML: '', contains: () => true,
    querySelector: sel => ['.crm-agent-layer', '.crm-card'].includes(sel) ? { focus() {}, scrollIntoView: () => scrolls.push(true) } : null };
  const data = path => path.includes('/actions?') ? backend.actionsAnswer() : path.includes('agents:metrics') ? backend.metrics : path.endsWith('/agents') ? backend.registry
    : path.includes('/agents/') ? backend.card : path.endsWith('/1') ? { person_id: '1', display_name: 'PERSONAL_CARD' }
    : { items: [{ person_id: '1', display_name: 'PERSONAL_MARKER' }] };
  globalThis.fetch = path => {
    if (hold && path.includes('/agents')) {
      const d = deferred(); requests.push({ ...d, path }); return d.promise;
    }
    return Promise.resolve(response(data(path)));
  };
  const mount = () => renderCrm(root, { onAuthError: () => {
    assert.equal(root.innerHTML, ''); assert.equal(root.onclick, null); logins++;
  }, onUnavailable: () => unavailable++ });
  const clean = () => { assert.equal(root.innerHTML, '', 'CLEAN HTML before peer release'); assert.equal(root.onclick, null); assert.equal(logins, 1); assert.equal(unavailable, 0); };
  const settle = (r, status = 200) => r.resolve(status === 200 ? response(data(r.path)) : { ok: false, status });
  try { await mount(); await tick(); await run({ root, requests, clean, settle, mount, leaveCrm,
    hold: value => { hold = value; }, logins: () => logins, scrolls }); }
  finally { for (const r of requests) settle(r); await tick(); leaveCrm(); globalThis.fetch = oldFetch; }
}
const reload = (root, trigger) => {
  if (trigger === 'period') click(root, 'data-agents-days', { agentsDays: '30' });
  if (trigger === 'grouping') click(root, 'data-agents-group');
  if (trigger === 'agents retry') click(root, 'data-agents-retry');
};
for (const endpoint of ['registry', 'metrics']) {
  const index = endpoint === 'registry' ? 0 : 1;
  for (const trigger of ['initial agents load', 'period', 'grouping', 'agents retry']) {
    test(`auth: ${trigger} ${endpoint} 401 does not wait for peer`, () => authHarness(async h => {
      if (trigger !== 'initial agents load') { h.requests.forEach(r => h.settle(r)); await tick(); reload(h.root, trigger); }
      assert.match(h.root.innerHTML, /PERSONAL_MARKER/);
      const pair = h.requests.slice(-2), before = h.scrolls.length;
      h.settle(pair[index], 401); await tick(); h.clean();
      h.settle(pair[1 - index]); await tick(); h.clean(); assert.equal(h.scrolls.length, before);
    }));
  }
  test(`auth: superseded ${endpoint} 401 terminates the active CRM`, () => authHarness(async h => {
    reload(h.root, 'period'); h.requests.slice(2).forEach(r => h.settle(r)); await tick();
    assert.match(h.root.innerHTML, /PERSONAL_MARKER/);
    h.settle(h.requests[index], 401); await tick(); h.clean();
    h.settle(h.requests[1 - index]); await tick(); h.clean();
  }));
  test(`auth: ${endpoint} first, second 401 invokes login only once`, () => authHarness(async h => {
    h.settle(h.requests[index], 401); await tick(); h.clean();
    h.settle(h.requests[1 - index], 401); await tick(); h.clean();
  }));
  test(`auth: pending ${endpoint} peer cannot retain selected personal cards`, () => authHarness(async h => {
    h.requests.forEach(r => h.settle(r)); h.hold(false); await tick();
    click(h.root, 'data-crm-person', { crmPerson: '1' }); await tick();
    click(h.root, 'data-agent-name', { agentName: 'test' }); await tick();
    assert.match(h.root.innerHTML, /PERSONAL_CARD/); assert.match(h.root.innerHTML, /crm-agent-card/);
    h.hold(true); reload(h.root, 'period'); const pair = h.requests.slice(-2), before = h.scrolls.length;
    h.settle(pair[index], 401); await tick(); h.clean();
    h.settle(pair[1 - index]); await tick(); h.clean(); assert.equal(h.scrolls.length, before);
  }));
}
test('auth: cleanup survives renderer replacement and late old 401', () => authHarness(async h => {
  reload(h.root, 'period'); h.settle(h.requests[0], 401); await tick(); h.clean();
  h.hold(false); await h.mount(); await tick();
  const html = h.root.innerHTML, handler = h.root.onclick;
  h.settle(h.requests[2], 401); h.settle(h.requests[1]); h.settle(h.requests[3]); await tick();
  assert.equal(h.root.innerHTML, html); assert.equal(h.root.onclick, handler); assert.equal(h.logins(), 1);
}));
test('auth: departed-view-only auth cannot clear successor', () => authHarness(async h => {
  h.leaveCrm(); h.hold(false); await h.mount(); await tick();
  const html = h.root.innerHTML, handler = h.root.onclick;
  h.settle(h.requests[0], 401); h.settle(h.requests[1]); await tick();
  assert.equal(h.root.innerHTML, html); assert.equal(h.root.onclick, handler); assert.equal(h.logins(), 0);
}));
for (const concurrent of [false, true]) test(`auth: agent-card auth concurrent list ${concurrent}`, () => authHarness(async h => {
  h.requests.forEach(r => h.settle(r)); await tick();
  click(h.root, 'data-agent-name', { agentName: 'test' }); const card = h.requests.at(-1);
  if (concurrent) reload(h.root, 'period');
  h.settle(card, 401); await tick(); h.clean();
  if (concurrent) { h.requests.slice(-2).forEach(r => h.settle(r, 401)); await tick(); h.clean(); }
}));

test('actions feed: fixture, null name, empty, 404 and 503 through API and CRM renderer', async () => {
  const { renderCrm, leaveCrm } = await import('../js/views/crm.js');
  const original = globalThis.fetch;
  for (const scenario of ['fixture', 'empty', 404, 503]) {
    const paths = [];
    const root = { innerHTML: '', contains: () => true, querySelector: () => null };
    globalThis.fetch = async path => {
      paths.push(path);
      if (path.includes('/actions?')) return typeof scenario === 'number'
        ? { ok: false, status: scenario, json: async () => ({ error: { code: 'CRM_UNAVAILABLE' } }) }
        : response(backend.actionsAnswer(scenario === 'empty' ? [] : backend.actions));
      return response(path.includes('agents:metrics') ? backend.metrics : path.endsWith('/agents')
        ? backend.registry : path.endsWith('/test') ? backend.card : { items: [] });
    };
    try {
      await renderCrm(root); await tick();
      click(root, 'data-agent-name', { agentName: 'test' }); await tick();
      assert.ok(paths.includes('/api/v1/crm/agents/test/actions?limit=20'));
      if (scenario === 503) assert.match(root.innerHTML, /Не удалось загрузить карточку агента/);
      else {
        assert.match(root.innerHTML, /Последние действия/);
        if (scenario === 'fixture') {
          assert.match(root.innerHTML, /Тестовый человек/);
          assert.match(root.innerHTML, /data-crm-person="42"[^>]*>42</);
          assert.match(root.innerHTML, /Касание зарезервировано/);
          assert.match(root.innerHTML, /Касание отправлено/);
          assert.match(root.innerHTML, /future_kind/);
          assert.doesNotMatch(root.innerHTML, /PRIVATE_BODY/);
          assert.equal((root.innerHTML.match(/class="crm-agent-action"/g) || []).length, 20);
          assert.ok(root.innerHTML.indexOf('Касание отправлено') < root.innerHTML.indexOf('Касание зарезервировано'));
          click(root, 'data-crm-person', { crmPerson: '42' }); await tick();
          assert.ok(paths.includes('/api/v1/crm/persons/42'));
        } else assert.match(root.innerHTML, /Действий пока нет/);
      }
    } finally { leaveCrm(); globalThis.fetch = original; }
  }
});

test('actions feed: a bare list is not the server answer, the card says it failed', async () => {
  const ctl = createAgents({ get: async path => path.includes('/actions?') ? [] : backend.card });
  await ctl.select('test');
  assert.equal(ctl.state.cardPhase, 'error');
});

test('actions: close ignores late data and action auth failure clears the CRM', async () => {
  const waiting = deferred();
  const ctl = createAgents({ get: async path => path.includes('/actions?') ? waiting.promise : backend.card });
  const pending = ctl.select('test'); await tick(); ctl.close();
  waiting.resolve(backend.actionsAnswer(backend.actions)); await pending;
  assert.equal(ctl.state.card, null);
  await authHarness(async h => {
    h.requests.forEach(r => h.settle(r)); h.hold(false); await tick();
    click(h.root, 'data-agent-name', { agentName: 'test' });
    h.hold(true); await tick();
    const actions = h.requests.find(r => r.path.includes('/actions?'));
    assert.ok(actions);
    h.settle(actions, 401); await tick(); h.clean();
  });
});

test('actions: escape unknown kinds and names; demo mode hides person identifiers', async () => {
  const { setDemoMode } = await import('../js/demo.js');
  const card = { ...backend.card, actions: [{ kind: '<unknown>', at: 'bad-date',
    person_id: '123456', display_name: '<private-name>', body: 'PRIVATE_BODY' }] };
  const html = agentCardHtml(card);
  assert.match(html, /&lt;unknown&gt;/);
  assert.match(html, /&lt;private-name&gt;/);
  assert.doesNotMatch(html, /PRIVATE_BODY|<private-name>|Invalid Date/);
  try {
    setDemoMode(true);
    const masked = agentCardHtml(card);
    assert.doesNotMatch(masked, /123456|private-name/);
    assert.match(masked, /data-crm-person="d\d+"/);
  } finally { setDemoMode(false); }
});

test('agent prose wraps opaque host/purpose tokens without splitting Russian words', () => {
  const ctl = createAgents();
  Object.assign(ctl.state, { phase: 'ready', agents: [{ name: 'test-agent',
    host: 'very-long-host.example.com', purpose: 'Назначение агента ' + 'unbrokenpurposetoken'.repeat(5) + ' <unsafe>' }], rows: [] });
  const html = agentsHtml(ctl.state);
  assert.match(html, /Назначение агента <span class="crm-agent-token">/);
  assert.match(html, /very-<wbr>long-<wbr>host\.<wbr>example\.<wbr>com/);
  assert.match(html, /&lt;unsafe&gt;/);
  assert.doesNotMatch(html, /<unsafe>|Назна<wbr>/);
});


test('agent rows use flat keys and spaced host metadata', () => {
  const ctl = createAgents();
  const html = agentsHtml({ ...ctl.state, phase: 'ready', agents: [backend.agent] });
  assert.match(html, /class="crm-agent-host"/);
  assert.match(html, /<dl class="crm-agent-key">/);
  assert.doesNotMatch(html, /<dl class="crm-event">/);
});

test('agent action metadata has no orphan separators, including absent person', () => {
  const html = agentCardHtml({ agent: backend.agent, actions: [
    { kind: 'touch', person_id: '1', display_name: 'Person' }, { kind: 'touch' },
  ] });
  const actions = html.match(/<ul class="crm-agent-actions">[\s\S]*?<\/ul>/)[0];
  assert.doesNotMatch(actions, /·/);
  assert.equal((actions.match(/data-crm-person=/g) || []).length, 1);
});

test('agent loading and errors use the shared state classes', () => {
  const ctl = createAgents();
  assert.match(agentsHtml(ctl.state), /ld-skeleton/);
  const html = agentsHtml({ ...ctl.state, phase: 'error', selected: 'test', cardPhase: 'error' });
  assert.equal((html.match(/class="error"/g) || []).length, 2);
  assert.match(html, /class="btn ghost ld-more" data-agents-retry/);
  assert.match(html, /class="btn ghost ld-more" data-agent-retry/);
  assert.match(agentsHtml({ ...ctl.state, selected: 'test', cardPhase: 'loading' }), /loader-compact/);
});
