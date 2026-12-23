// Read-only registry of agents. No response is cached; only allowlisted fields reach markup.
import { apiGet, AuthError, isAbortError } from '../api.js';
import { crmLoadingHtml, crmErrorHtml } from './crm-states.js';
import { actionLabel } from '../crm-labels.js';
import { demoMode, keyAttr, leadLabel } from '../demo.js';
import { escapeHtml, formatLeadDate } from '../format.js';

const clean = value => String(value ?? '—').replace(/crmkey_[A-Za-z0-9_-]+/g, '[скрыто]').replace(/[a-f0-9]{64}/gi, '[скрыто]');
const esc = value => escapeHtml(clean(value));
// Only long ASCII tokens get emergency wrapping; Russian prose keeps whole words.
const technicalText = value => clean(value).split(/([!-~]{20,})/g).map((part, i) =>
  i % 2 ? `<span class="crm-agent-token">${escapeHtml(part).replace(/([./_@-])/g, '$1<wbr>')}</span>` : escapeHtml(part)).join('');
const count = value => Number.isFinite(value) && value >= 0 ? String(value) : 'Нет данных';
const agentName = value => /^[a-z0-9][a-z0-9_.-]{0,39}$/.test(value);
const labels = { active: 'Активен', paused: 'Приостановлен', retired: 'Выведен', revoked: 'Отозван', expired: 'Истёк', overridden: 'Перекрыт',
  agent_created: 'Агент создан', agent_updated: 'Агент обновлён', key_issued: 'Ключ выдан', key_revoked: 'Ключ отозван', assignment_set: 'Назначение изменено',
  window: 'Окно', limit: 'Лимит', dnc: 'Запрет контакта', one_followup: 'Один фоллоуап', state: 'Статус человека', evidence: 'Свидетельство' };
const label = value => esc(labels[value] || value);
const date = value => esc(formatLeadDate(value));

export function shareText(value) {
  if (!value || !Number.isFinite(value.n) || !Number.isFinite(value.of) || value.n < 0 || value.of < value.n) return 'Нет данных';
  return `${value.n} из ${value.of} · ${value.of < 10 ? 'мало данных' : `${Math.round(value.n / value.of * 100)}%`}`;
}
const seconds = value => Number.isFinite(value) && value >= 0 ? `${Math.round(value)} с` : 'Нет данных';
const field = (title, value) => `<div><dt>${title}</dt><dd>${value}</dd></div>`;
function keysHtml(keys = []) {
  return `<div class="crm-agent-keys">${keys.map(k => {
    const scopes = Array.isArray(k.scopes) ? k.scopes.filter(s => typeof s === 'string') : [];
    return `<dl class="crm-agent-key">
    ${field('Ключ', esc(k.name))}${field('Хэш (8 знаков)', esc(/^[a-f0-9]{8}(?:[a-f0-9]{56})?$/i.test(k.sha256_prefix || '') ? k.sha256_prefix.slice(0, 8) : '—'))}
    ${scopes.some(s => s.startsWith('crm:')) ? field('Права', ['read', 'write', 'contact', 'founder'].map(flag => `<span class="ld-badge">${flag}: ${k.flags?.[flag] === true ? 'да' : k.flags?.[flag] === false ? 'нет' : '—'}</span>`).join(' ')) : ''}
    ${field('Скоупы', `<span class="crm-agent-scopes">${scopes.map(s => `<code class="crm-agent-scope">${esc(s)}</code>`).join('') || '—'}</span>`)}
    ${field('Выдан', date(k.issued_at))}${field('Отозван', date(k.revoked_at))}${field('Состояние', label(k.state))}</dl>`;
  }).join('') || '<p>Ключей нет</p>'}</div>`;
}
function actionsHtml(actions = []) {
  const rows = actions.slice(0, 20).filter(e => e && typeof e === 'object');
  return `<section aria-label="Последние действия"><h4>Последние действия</h4>${rows.length
    ? `<ul class="crm-agent-actions">${rows.map(e => {
      const person = demoMode() ? leadLabel(e.person_id) : e.display_name || e.person_id;
      return `<li class="crm-agent-action"><span class="crm-agent-action-meta">${date(e.at || e.created_at || e.sent_at)}</span><span class="crm-agent-action-meta">${esc(actionLabel(e.kind))}</span>
        ${e.person_id != null && e.person_id !== '' ? `<button type="button" class="ld-chip crm-agent-action-person" data-crm-person="${esc(keyAttr(e.person_id))}">${esc(person)}</button>` : ''}</li>`;
    }).join('')}</ul>` : '<p>Действий пока нет</p>'}</section>`;
}
export function agentCardHtml(card) {
  const agent = card?.agent;
  if (!agent) return '';
  // The backend exposes registry changes, not CRM events involving people.
  const log = Array.isArray(card.log) ? card.log.slice(0, 20) : [];
  const skills = agent.assignment?.skills;
  const rules = agent.assignment?.rules;
  return `<article class="crm-agent-card" aria-label="Карточка агента"><h3>${esc(agent.name)}</h3><dl class="crm-agent-facts">
    ${field('Назначение', esc(agent.purpose))}${field('Владелец', esc(agent.owner))}${field('Хост', esc(agent.host))}${field('Статус', label(agent.status))}</dl>
    ${actionsHtml(card.actions)}
    <h4>Ключи</h4>${keysHtml(Array.isArray(agent.keys) ? agent.keys : [])}
    <h4>Скиллы</h4>${Array.isArray(skills) ? skills.map(s => `<p>${esc(s.name)} · ${esc(s.version || 'unknown')}</p>`).join('') || '<p>Скиллов нет</p>' : '<p>Скиллов нет</p>'}
    <h4>Правила</h4>${Array.isArray(rules) ? rules.map(r => `<p>${esc(r.ref)} · ${esc(r.version || 'unknown')}</p>`).join('') || '<p>Правил нет</p>' : '<p>Правил нет</p>'}
    <h4>Последние 20 событий реестра</h4>${log.map(e => `<article class="crm-agent-log"><b>${label(e.kind)}</b><p>${date(e.at)} · ${esc(e.actor)}</p>
      ${e.key_name ? `<p>Ключ: ${esc(e.key_name)}</p>` : ''}</article>`).join('') || '<p>Событий нет</p>'}</article>`;
}
function metricHtml(row = {}) {
  const r = row.response || {}, s = row.statuses || {}, sends = row.sends || {};
  const rules = row.antispam?.by_rule;
  return `<dl class="crm-agent-facts">${field('Ответ: медиана / p90', `${seconds(r.median_s)} / ${seconds(r.p90_s)}`)}
    ${field('Ответ за 10 минут', esc(shareText(r.within_sla)))}
    ${field('Статусы: вперёд / назад / закрытия', `${count(s.forward)} / ${count(s.back)} / ${count(s.close)}`)}
    ${field('Отправки / неудачные', `${count(sends.sent)} / ${count(sends.failed)}`)}
    ${field('Ответы после отправки', esc(shareText(row.replies_after_send)))}
    ${field('До оплаты', esc(shareText(row.funnel?.payment)))}
    ${field('Антиспам по правилу', rules && typeof rules === 'object' ? Object.entries(rules).map(([k,v]) => `${label(k)}: ${count(v)}`).join(' · ') || '0' : 'Нет данных')}
    ${field('Просроченные обещания', count(row.debts?.promises_overdue))}
    ${field('Открытые обещания / входящие без ответа >10 мин', `${count(row.debts?.promises_open)} / ${count(row.debts?.unanswered_over_10m)}`)}</dl>`;
}
export function agentsHtml(s) {
  const controls = `<div class="ld-filters" aria-label="Период агентов">${[7,30,90].map(d => `<button type="button" class="ld-chip ${s.days === d ? 'on' : ''}" data-agents-days="${d}" aria-pressed="${s.days === d}">${d} дней</button>`).join('')}
    <button type="button" class="ld-chip ${s.group ? 'on' : ''}" data-agents-group aria-pressed="${s.group}">по версии скилла</button></div>`;
  let body;
  if (s.phase === 'loading') body = crmLoadingHtml('Загрузка агентов…');
  else if (s.phase === 'off') body = '<p>реестр агентов выключен</p>';
  else if (s.phase === 'error') body = crmErrorHtml('Не удалось загрузить агентов.', 'data-agents-retry');
  else {
    const rows = [...s.rows];
    for (const a of s.agents) if (!rows.some(r => r.agent === a.name && !r.baseline)) rows.push({ agent: a.name });
    body = `${s.agents.length ? '' : '<p>агентов нет</p>'}<p>Исключено системных строк: ${count(s.excluded)} · Авто-возврат (система): ${count(s.autoReopen)}</p>
      <p>Без ответа, ничьи: ${esc(count(s.unassigned?.unanswered))} · дольше 10 минут: ${esc(count(s.unassigned?.unanswered_over_10m))}</p>
      ${s.unregisteredKeys?.length ? `<section class="crm-agent-unregistered ld-warn" aria-label="Ключи без агента"><h3>Ключи без агента</h3>${keysHtml(s.unregisteredKeys)}</section>` : ''}
      <div class="crm-agent-rows">${rows.map(row => {
        const a = s.agents.find(a => a.name === row.agent) || {};
        return `<article class="crm-event"><h3>${!row.baseline && agentName(row.agent) && a.name ? `<button type="button" class="ld-chip" data-agent-name="${esc(row.agent)}">${esc(row.agent)}</button>` : esc(row.baseline ? 'владелец' : row.agent)}</h3>
          ${s.group && !row.baseline ? `<p>Версия скилла: ${esc(row.skill_version || 'unknown')}</p>` : ''}
          ${row.baseline ? '' : `<p class="crm-agent-host">Хост: ${technicalText(a.host)} · Назначение: ${technicalText(a.purpose)} · Статус: ${label(a.status)}</p>${keysHtml(Array.isArray(a.keys) ? a.keys : [])}`}
          ${metricHtml(row)}</article>`;
      }).join('')}</div>`;
  }
  return `<section class="crm-agents" aria-label="Агенты"><h2>Агенты</h2>${controls}${body}
    ${s.selected ? `<section class="crm-agent-layer" aria-label="Карточка агента"><button type="button" class="ld-back crm-back" data-agent-close>Закрыть карточку агента</button>
      ${s.cardPhase === 'loading' ? crmLoadingHtml('Загрузка карточки агента…', true) : s.cardPhase === 'off' ? '<p>реестр агентов выключен</p>' : s.cardPhase === 'error' ? crmErrorHtml('Не удалось загрузить карточку агента.', 'data-agent-retry') : agentCardHtml(s.card)}</section>` : ''}</section>`;
}
// Only the backend's named collection envelopes are accepted.
function collection(data, name) {
  if (Array.isArray(data?.[name])) return data[name];
  throw new Error('Invalid collection envelope');
}
function excludedTotal(excluded) {
  const values = ['backfilled', 'system', 'ai'].map(k => excluded?.[k]);
  return values.every(v => Number.isFinite(v) && v >= 0) ? values.reduce((a, b) => a + b, 0) : null;
}
export function createAgents({ get = path => apiGet(path), onChange = () => {} } = {}) {
  const state = { phase: 'loading', days: 7, group: false, agents: [], rows: [], unregisteredKeys: [], unassigned: null, excluded: null, autoReopen: null,
    selected: null, card: null, cardPhase: 'idle' };
  let generation = 0, selection = 0;
  const handle = (e, card = false) => {
    if (e instanceof AuthError || isAbortError(e)) throw e;
    state[card ? 'cardPhase' : 'phase'] = e.status === 404 ? 'off' : 'error';
  };
  async function load(days = state.days, group = state.group) {
    if (![7,30,90].includes(days)) return;
    const gen = ++generation;
    Object.assign(state, { days, group, phase: 'loading', agents: [], rows: [], unregisteredKeys: [], unassigned: null }); onChange();
    const to = new Date(), from = new Date(to.getTime() - days * 86400000);
    const q = new URLSearchParams({ from: from.toISOString(), to: to.toISOString() });
    if (group) q.set('group_by', 'skill_version');
    try {
      // Request-level auth cleanup belongs to the renderer; this aggregate only settles data/errors.
      let firstError;
      const results = await Promise.allSettled([get('/api/v1/crm/agents'), get(`/api/v1/crm/agents:metrics?${q}`)]
        .map(request => request.catch(error => { firstError ??= error; throw error; })));
      const failures = results.filter(result => result.status === 'rejected');
      if (failures.length) throw failures.find(result => result.reason instanceof AuthError)?.reason ?? firstError;
      const [registry, metrics] = results.map(result => result.value);
      if (gen !== generation) return;
      const agents = collection(registry, 'agents'), rows = collection(metrics, 'rows');
      Object.assign(state, { agents, rows,
        unregisteredKeys: Array.isArray(registry.unregistered_keys) ? registry.unregistered_keys : [],
        unassigned: metrics.unassigned ?? null, excluded: excludedTotal(metrics.excluded), autoReopen: metrics.auto_reopen, phase: 'ready' });
    } catch(e) { if (e instanceof AuthError || gen === generation) handle(e); }
    finally { if (gen === generation) onChange(); }
  }
  async function select(name) {
    if (!agentName(name)) return;
    const seq = ++selection;
    Object.assign(state, { selected: name, card: null, cardPhase: 'loading' }); onChange();
    try {
      const card = await get(`/api/v1/crm/agents/${encodeURIComponent(name)}`);
      if (seq !== selection) return;
      if (!card || typeof card !== 'object' || Array.isArray(card) || card.agent?.name !== name) throw new Error('Invalid agent');
      let actions;
      try { actions = await get(`/api/v1/crm/agents/${encodeURIComponent(name)}/actions?limit=20`); }
      catch (e) {
        if (e instanceof AuthError || isAbortError(e) || e.status !== 404) throw e;
        actions = [];
      }
      if (seq !== selection) return;
      if (!Array.isArray(actions)) throw new Error('Invalid actions');
      state.card = { ...card, actions }; state.cardPhase = 'ready';
    } catch(e) { if (e instanceof AuthError || seq === selection) handle(e, true); }
    finally { if (seq === selection) onChange(state.cardPhase === 'ready' ? 'card-ready' : undefined); }
  }
  return { state, load, select,
    close() { selection++; state.selected = null; state.card = null; onChange(); },
    dispose() { generation++; selection++; state.agents = []; state.rows = []; state.unregisteredKeys = []; state.unassigned = null; state.card = null; },
  };
}
