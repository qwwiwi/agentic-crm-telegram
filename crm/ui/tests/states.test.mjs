import { test } from 'node:test';
import assert from 'node:assert/strict';
import { crmLoadingHtml, crmErrorHtml } from '../js/views/crm-states.js';

test('CRM loading uses list skeletons or compact card loader', () => {
  const html = crmLoadingHtml('Загрузка CRM…');
  assert.match(html, /class="ld-loading-status" role="status"/);
  assert.equal((html.match(/class="ld-row ld-skeleton"/g) || []).length, 4);
  assert.match(crmLoadingHtml('Загрузка…', true), /class="loader loader-compact"/);
});

test('CRM errors escape text and keep error and retry classes', () => {
  const html = crmErrorHtml('<failure>', 'data-crm-card-retry');
  assert.match(html, /class="error" role="alert">&lt;failure&gt;/);
  assert.match(html, /class="btn ghost ld-more" data-crm-card-retry/);
});
