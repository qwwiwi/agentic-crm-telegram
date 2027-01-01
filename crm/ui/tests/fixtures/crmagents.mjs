// Synthetic values; response shapes of crm/api (app/crm_agents.py). No live credentials.
const at = '2026-11-09T12:00:00Z';
const share = (n, of) => ({ n, of, share: of ? n / of : null, low_data: of < 10 });
export const assignment = {
  skills: [{ name: 'sales', version: 'abc1234' }],
  rules: [{ ref: 'rules/sales.md', version: 'def5678' }], overrides: {},
  skill_version: 'sales@abc1234', set_by: 'operator', set_at: at, superseded_at: null,
};
export const agent = {
  name: 'test', owner: 'operator', host: 'box', purpose: 'Sales', status: 'active',
  created_at: at, updated_at: at, assignment,
  keys: [{ name: 'reader', source: 'table', sha256_prefix: 'abcdef12',
    scopes: ['crm:read'], issued_at: at, expires_at: null, revoked_at: null,
    note: null, state: 'active', flags: { read: true, write: false, contact: false, founder: false } }],
};
export const registry = { agents: [agent], unregistered_keys: [{ ...agent.keys[0], name: 'unowned-env-reader', source: 'env', sha256_prefix: '1234abcd' }], table_keys_active: true };
export const card = {
  agent, assignments: [assignment],
  log: Array.from({ length: 21 }, (_, i) => ({ kind: 'key_issued', actor: `operator-${i}`,
    actor_sha8: 'abcdef12', key_name: 'reader', key_sha8: 'abcdef12',
    payload: { scopes: ['crm:read'], expires_at: null }, at })),
};
export const row = {
  agent: 'test', actor_kind: 'agent', baseline: false, registered: true, writes: 17,
  response: { answered: 2, median_s: 61, p90_s: 601, within_sla: share(1, 2), unanswered: 3 },
  statuses: { total: 36, forward: 11, back: 12, close: 13, auto_reopen: 0 },
  funnel: { touched: 8, form: share(4, 8), dialog: share(2, 8), link: null, payment: null },
  debts: { promises_open: 19, promises_overdue: 9, unanswered_over_10m: 23 },
  sends: { sent: 14, failed: 15 }, replies_after_send: { ...share(2, 14), people: 2 },
  antispam: { total: 16, by_rule: { window: 16 }, by_code: { OUTSIDE_WINDOW: 16 } },
};
export const founder = { ...row, agent: 'founder', actor_kind: 'founder', baseline: true, registered: false };
export const metrics = {
  rows: [row, founder], unassigned: { unanswered: 2, unanswered_over_10m: 1 },
  period: { from: '2026-11-02T12:00:00Z', to: at, days: 7 }, as_of: at,
  agent: null, group_by: null, sla_minutes: 10, reply_window_hours: 48,
  attribution_window_days: 14, debt_lookback_days: 30, payment_data: false, link_data: false,
  auto_reopen: 2, excluded: { backfilled: 3, system: 4, ai: 5 },
};
export const groupedMetrics = { ...metrics, group_by: 'skill_version', rows: [
  { ...row, skill_version: 'sales@abc1234' }, { ...row, skill_version: 'unknown' },
  { ...founder, skill_version: null },
] };

// Synthetic person actions, in the API's newest-first order.
export const actions = Array.from({ length: 21 }, (_, i) => ({
  kind: i === 0 ? 'contact_sent' : i === 1 ? 'contact_reserved' : 'future_kind',
  at: new Date(Date.UTC(2026, 10, 11, 12, 20 - i)).toISOString(),
  person_id: i === 0 ? '41' : '42', display_name: i === 0 ? 'Тестовый человек' : null,
  body: 'PRIVATE_BODY',
}));

// The answer of GET /agents/{name}/actions as the server gives it (crm_agents.py, agent_actions).
export const actionsAnswer = (items = []) => ({ agent: 'test', limit: 20, actions: items });
