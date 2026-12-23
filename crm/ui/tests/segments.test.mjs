import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { CRM_SEGMENTS, validateSegments } from '../js/funnel-stages.mjs';
import { segmentFromHash, hashWithSegment, segmentsHtml, createCrm } from '../js/views/crm.js';

test('segment config rejects duplicate ids and values', () => {
  assert.equal(validateSegments(CRM_SEGMENTS), CRM_SEGMENTS);
  assert.throws(() => validateSegments([...CRM_SEGMENTS, CRM_SEGMENTS[0]]));
  assert.throws(() => validateSegments([CRM_SEGMENTS[0], { ...CRM_SEGMENTS[1], value: CRM_SEGMENTS[0].value }]));
});
test('segment hash round trip preserves other parameters and removes All', () => {
  for (const s of CRM_SEGMENTS) {
    const hash = hashWithSegment('#crm?p=2026-11', s.id);
    assert.equal(segmentFromHash(hash), s.id);
    assert.ok(hash.includes('p=2026-11'));
    assert.ok(!hashWithSegment(hash, 'all').includes('segment='));
  }
  assert.equal(segmentFromHash('#crm?segment=unknown'), 'all');
});
test('segment facets render optional counts including zero', () => {
  const html = segmentsHtml('webinar', { segment: { webinar: 0, main: 12 } });
  assert.match(html, /ld-chip-n">0</);
  assert.match(html, /ld-chip-n">12</);
  assert.match(html, /data-crm-segment="webinar" aria-pressed="true"/);
  assert.ok(!segmentsHtml('all', null).includes('ld-chip-n'));
});
test('segment reaches persons facets, stage, outcome and paging; All resets', async () => {
  const paths = [];
  const ctl = createCrm({ segment: 'webinar', get: async path => {
    paths.push(path);
    return { items: [], facets: { stage: { new: 3 }, status: { postponed: 1 } }, total: 4, has_more: true, next_cursor: 'a+/=' };
  } });
  await ctl.list(); await ctl.setStage('new'); await ctl.list(true);
  await ctl.setStage('postponed');
  assert.ok(paths.every(p => new URL(p, 'https://example.invalid').searchParams.get('segment') === 'webinar'));
  assert.ok(paths.some(p => p.includes('stage=new')));
  assert.ok(paths.some(p => p.includes('status=postponed')));
  assert.ok(paths.some(p => p.includes('cursor=a%2B%2F%3D')));
  await ctl.setSegment('all');
  assert.ok(!paths.at(-1).includes('segment='));
  assert.ok(!paths.at(-1).includes('cursor='));
  assert.equal(ctl.state.stage, 'all');
});
test('segment 400 stays in CRM error with retry and never requests unfiltered data', async () => {
  const paths = [];
  const ctl = createCrm({ segment: 'main', get: async path => {
    paths.push(path); throw Object.assign(new Error('unsupported'), { status: 400 });
  } });
  assert.equal(await ctl.start(), true);
  assert.match(ctl.state.error, /Повторите/);
  assert.deepEqual(ctl.state.items, []);
  await ctl.list();
  assert.equal(paths.length, 2);
  assert.ok(paths.every(p => p.includes('segment=main')));
});

test('hash navigation rerenders the selection; initial 400 renders retry without fallback', async () => {
  const { renderCrm, leaveCrm } = await import('../js/views/crm.js');
  const oldFetch = globalThis.fetch, oldLocation = globalThis.location;
  const root = { innerHTML: '', querySelector: () => null };
  const paths = [];
  globalThis.fetch = async path => {
    if (path.includes('/persons?')) {
      paths.push(path);
      if (path.includes('segment=main')) return { ok: false, status: 400 };
    }
    return { ok: true, json: async () => ({ data: { items: [], facets: {}, total: 0 } }) };
  };
  try {
    for (const id of ['webinar', 'main', 'webinar', 'all']) {
      globalThis.location = { hash: hashWithSegment('#crm', id) };
      assert.equal(await renderCrm(root), true);
      assert.match(root.innerHTML, new RegExp('data-crm-segment="' + id + '" aria-pressed="true"'));
      assert.match(root.innerHTML, /<h1>CRM<\/h1>/);
      if (id === 'main') assert.match(root.innerHTML, /data-crm-retry/);
    }
    assert.equal(paths.length, 4);
    assert.ok(!paths.at(-1).includes('segment='));
  } finally {
    leaveCrm(); globalThis.fetch = oldFetch;
    if (oldLocation === undefined) delete globalThis.location; else globalThis.location = oldLocation;
  }
});

// Mirrors the bridge's (crm/api/app/ui.py) debts query allowlist.
function checkedPage(path) {
  const url = new URL(path, 'https://example.invalid');
  if (url.pathname.endsWith('/debts')) {
    const allowed = new Set(['kinds', 'reply_older_than_min', 'limit', 'cursor']);
    if ([...url.searchParams.keys()].some(key => !allowed.has(key))) {
      throw Object.assign(new Error('Unsupported debts query'), { status: 400 });
    }
  }
  return { items: [], facets: {}, total: 0, has_more: true, next_cursor: 'next' };
}
for (const segment of CRM_SEGMENTS) {
  test(`${segment.id}: debts omit segment and returning to persons restores it`, async () => {
    const paths = [];
    const ctl = createCrm({ segment: segment.id, get: async path => {
      paths.push(path);
      return checkedPage(path);
    } });
    await ctl.list();
    await ctl.switchMode('debts');
    assert.equal(ctl.state.error, '');
    await ctl.list(true);
    assert.ok(paths.filter(p => p.includes('/debts?')).every(p => !p.includes('segment=')));
    assert.equal(ctl.state.segment, segment.id);
    await ctl.switchMode('persons');
    assert.equal(new URL(paths.at(-1), 'https://example.invalid').searchParams.get('segment'), segment.value);
  });
  test(`${segment.id}: debts hide segment controls; persons restore them`, async () => {
    const { renderCrm, leaveCrm } = await import('../js/views/crm.js');
    const oldFetch = globalThis.fetch, oldLocation = globalThis.location;
    const root = { innerHTML: '', querySelector: () => null, contains: () => true };
    const hash = hashWithSegment('#crm', segment.id);
    globalThis.location = { hash };
    globalThis.fetch = async path => ({ ok: true, json: async () => ({ data: checkedPage(path) }) });
    const switchMode = async mode => {
      const el = { dataset: { crmMode: mode }, hasAttribute: name => name === 'data-crm-mode' };
      root.onclick({ target: { closest: selector => selector === '.crm-chip-more' ? null : el } });
      await new Promise(resolve => setImmediate(resolve));
    };
    try {
      await renderCrm(root);
      assert.match(root.innerHTML, /data-crm-segment=/);
      await switchMode('debts');
      assert.doesNotMatch(root.innerHTML, /data-crm-segment=/);
      assert.equal(globalThis.location.hash, hash);
      await switchMode('persons');
      assert.match(root.innerHTML, new RegExp(`data-crm-segment="${segment.id}" aria-pressed="true"`));
    } finally {
      leaveCrm(); globalThis.fetch = oldFetch;
      if (oldLocation === undefined) delete globalThis.location; else globalThis.location = oldLocation;
    }
  });
}

const css = readFileSync(new URL('../css/app.css', import.meta.url), 'utf8').replace(/\/\*[\s\S]*?\*\//g, '');
const cssRules = [...css.matchAll(/([^{}]+)\{([^{}]*)\}/g)];
test('CRM segment CSS reuses natural-width chips without a grid or sizing overrides', () => {
  for (const [, selector, body] of cssRules.filter(r => r[1].includes('.crm-segments'))) {
    assert.doesNotMatch(body, /display:\s*(?:inline-)?grid|grid-template|flex-wrap:\s*wrap|min-height:|padding:|font-size:/, selector);
  }
  assert.match(css, /\.ld-filters\s*\{[^}]*display:\s*flex;[^}]*flex-wrap:\s*wrap/);
  assert.match(css, /\.ld-chip\s*\{[^}]*white-space:\s*nowrap/);
});
