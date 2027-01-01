import { test } from 'node:test';
import assert from 'node:assert/strict';
import { crmTag, personTags } from '../js/crm-tags.mjs';
import { personsHtml, personCardHtml, createCrm } from '../js/views/crm.js';

test('CRM tags: vocabulary and unknown fallback', () => {
  for (const [kind, tag, label, tone] of [
    ['source', 'instagram', 'Instagram', 'source'],
    ['source', 'order_only', 'Только заказ', 'source'],
    ['stage', 'paid', 'Оплачено', 'paid'],
    ['status', 'declined', 'Отказ', 'danger'],
    ['temp', 'hot', 'Горячий', 'hot'],
    ['pain', 'продажи', 'Боль: Продажи', 'pain'],
    ['source', '<unknown>', '<unknown>', 'neutral'],
    ['unknown', 'paid', 'paid', 'neutral'],
  ]) assert.deepEqual(crmTag({ kind, tag }), { label, tone });
  assert.deepEqual(crmTag('raw'), { label: 'raw', tone: 'neutral' });
  assert.deepEqual(crmTag(null), { label: '', tone: 'neutral' });
});
test('CRM tags: deduplicate leading badges and temperature, retain ordered unknowns', () => {
  const p = { stage: 'paid', status: { value: 'declined' }, temperature: 'hot', tags: [
    { kind: 'source', tag: 'youtube' }, { kind: 'stage', tag: 'paid' },
    { kind: 'status', tag: 'declined' }, { kind: 'temp', tag: 'hot' }, 'other',
  ] };
  assert.deepEqual(personTags(p).map(t => crmTag(t).label), ['Горячий', 'YouTube', 'other']);
});
test('CRM row: semantic tones, escaping and native overflow disclosure', () => {
  const html = personsHtml([{ person_id: '1', stage: 'paid', status: 'bought', temperature: 'warm',
    tags: ['<img>', 'two', 'three', 'four', 'five'] }]);
  assert.match(html, /crm-tone-paid/);
  assert.match(html, /<div class="crm-chip-extra">[\s\S]*<\/div><details class="crm-chip-more"><summary><span class="crm-chip-count">\+3<\/span><span class="crm-chip-collapse">Свернуть<\/span><\/summary><\/details>/);
  assert.match(html, /&lt;img&gt;/);
  assert.doesNotMatch(html, /<img>/);
});

test('CRM vocabulary: every known source, money, status, temperature and pain is labelled', () => {
  const vocabulary = {
    source: ['instagram', 'reels', 'youtube', 'stories', 'site', 'ads', 'tg_channel', 'webinar', 'referral',
      'order_only', 'bot', 'dm'],
    stage: ['paid', 'waiting_payment', 'wants_installments'], status: ['declined', 'postponed', 'no_response'],
    temp: ['warm', 'cold', 'hot'], pain: ['продажи', 'учёт', 'контент', 'остальное', 'заявки'],
  };
  for (const [kind, values] of Object.entries(vocabulary)) for (const tag of values) {
    const result = crmTag({ kind, tag });
    assert.notEqual(result.label, tag, `${kind}:${tag}`);
    if (tag !== 'no_response') assert.notEqual(result.tone, 'neutral', `${kind}:${tag}`);
  }
});
test('CRM palette: every light and dark chip pair meets WCAG 4.5:1', async () => {
  const { readFile } = await import('node:fs/promises');
  const css = await readFile(new URL('../css/app.css', import.meta.url), 'utf8');
  const lum = hex => {
    const rgb = hex.match(/\w\w/g).map(v => parseInt(v, 16) / 255).map(v => v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4);
    return rgb[0] * 0.2126 + rgb[1] * 0.7152 + rgb[2] * 0.0722;
  };
  const pairs = [...css.matchAll(/--crm-([a-z]+)-bg: (#\w{6}); --crm-\1-ink: (#\w{6});/g)];
  assert.equal(pairs.length, 30, 'ten tones in light, explicit dark and system dark');
  for (const [, tone, bg, ink] of pairs) {
    const a = lum(bg.slice(1)), b = lum(ink.slice(1));
    assert.ok((Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05) >= 4.5, `${tone}: ${bg}/${ink}`);
  }
});


test('CRM row: status note is plain text below the chip row, outside overflow count', () => {
  const html = personsHtml([{ person_id: '1', stage: 'paid', status: 'declined',
    status_reason: 'price', tags: ['one', 'two', 'three', 'four', 'five'] }]);
  assert.match(html, /crm-chip-count">\+2<\/span>/);
  assert.match(html, /<\/details><\/div>\s*<p class="crm-status-note">[^<]+<\/p>/);
  assert.doesNotMatch(html, /class="ld-badge crm-status-note"/);
});


test('CRM badges: identical stage and status labels appear once in row and card', () => {
  for (const status of ['declined', { value: 'declined' }, 'postponed']) {
    const p = { person_id: '1', stage: 'cancel', status };
    const label = status === 'postponed' ? 'Отложил' : 'Отказ';
    for (const html of [personsHtml([p]), personCardHtml(p, [])]) {
      assert.equal(html.split(`>${label}</span>`).length - 1, 1);
    }
  }
  assert.match(personsHtml([{ person_id: '1', stage: 'paid', status: 'bought' }]), /Оплатил[\s\S]*Купил/);
});

test('CRM notes: custom free text is outside chips and does not increase +N', () => {
  const p = { person_id: '1', stage: 'paid', status: 'bought',
    tags: ['one', 'two', 'three', 'four', 'five'] };
  const note = { kind: 'custom', tag: 'Call <tomorrow> "please"' };
  const before = personsHtml([p]);
  const html = personsHtml([{ ...p, tags: [...p.tags, note] }]);
  assert.equal(html.match(/crm-chip-count">(\+\d+)/)[1], before.match(/crm-chip-count">(\+\d+)/)[1]);
  assert.match(html, /<\/details><\/div>\s*<p class="crm-note crm-tag-custom" title="Call &lt;tomorrow&gt; &quot;please&quot;">/);
  assert.doesNotMatch(html, /<span[^>]*>Call/);
  assert.match(personCardHtml({ ...p, tags: [note] }, []), /<p class="crm-note crm-tag-custom"/);
});

test('CRM handle: absent or whitespace-only username creates no handle element', () => {
  for (const username of [undefined, null, '', '   ']) {
    assert.doesNotMatch(personsHtml([{ person_id: '1', username }]), /class="ld-user"/);
  }
});
