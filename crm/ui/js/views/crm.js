// Founder CRM reads only. Backend configuration is the availability gate; no CRM response is cached.
import { apiGet, AuthError, isAbortError, sessionGuard } from '../api.js';
import { escapeHtml, moneyHtml, formatLeadDate, elapsedDays } from '../format.js';
import { crmTag, personTags, stageTags, statusTags } from '../crm-tags.mjs';
import { FUNNEL_STAGES, validateStages, CRM_SEGMENTS } from '../funnel-stages.mjs';
import { demoMode, keyAttr, keyFromAttr, leadLabel } from '../demo.js';

import { actionLabel as label } from '../crm-labels.js';
import { createAgents, agentsHtml } from './crmagents.js';
import { crmLoadingHtml, crmErrorHtml } from './crm-states.js';
import { dmHtml, dmKey } from './crm-dm.js';

const LEAD_REASON_NAMES = { price: 'цена', not_now: 'не время', wrong_product: 'не тот продукт',
  installments: 'нужна рассрочка', no_business: 'нет бизнеса', other: 'другое' };

const esc = value => escapeHtml(String(value ?? '—'));
export function segmentFromHash(hash = '') {
  const value = new URLSearchParams(hash.split('?')[1] || '').get('segment');
  return CRM_SEGMENTS.find(s => s.value === value)?.id || 'all';
}
export function hashWithSegment(hash, id) {
  const params = new URLSearchParams(hash.split('?')[1] || '');
  const segment = CRM_SEGMENTS.find(s => s.id === id);
  if (segment) params.set('segment', segment.value); else params.delete('segment');
  return '#crm' + (params.size ? '?' + params : '');
}
export function segmentsHtml(selected, facets) {
  const choices = [{ id: 'all', title: 'Все' }, ...CRM_SEGMENTS];
  return '<nav class="ld-filters crm-segments" aria-label="Событие">' + choices.map(s => {
    const count = facets?.segment?.[s.value];
    return `<button type="button" class="ld-chip ${s.id === selected ? 'on' : ''}" data-crm-segment="${s.id}" aria-pressed="${s.id === selected}"><span>${esc(s.title)}</span>${Number.isFinite(count) ? `<span class="ld-chip-n">${esc(count)}</span>` : ''}</button>`;
  }).join('') + '</nav>';
}
const status = value => typeof value === 'object' && value ? value.value : value;
const labels = { lead: 'Лид', trial: 'Пробный', customer: 'Клиент', cancel: 'Отказ',
  bought: 'Купил', open: 'Открыт', paid: 'Оплачен', postponed: 'Отложен', declined: 'Отказался', no_response: 'Нет ответа',
  founder: 'Владелец', system: 'Система', agent: 'Агент', ai: 'ИИ', registered: 'Регистрация' };
export const crmLabel = value => Object.hasOwn(labels, value) ? labels[value] : value ? 'Другое' : '—';
export const formatCrmDate = value => formatLeadDate(value);
export function formatDebtAge(minutes) {
  if (!Number.isFinite(minutes) || minutes < 0) return '—';
  if (minutes >= 1440) return `${Math.floor(minutes / 1440)} дн`;
  if (minutes >= 60) return `${Math.floor(minutes / 60)} ч`;
  return `${Math.floor(minutes)} мин`;
}
const name = p => esc(demoMode() ? leadLabel(p.person_id) : p.display_name || `Человек ${p.person_id}`);
const validId = id => /^(?:[1-9]\d{0,17}|[a-f\d]{8}(?:-[a-f\d]{4}){3}-[a-f\d]{12})$/i.test(String(id));
const personPath = id => {
  if (!validId(id)) throw new Error('Invalid person_id');
  return `/api/v1/crm/persons/${encodeURIComponent(id)}`;
};
// The CRM sends tags as objects {kind, tag, origin}; a plain string is accepted too. The kind is a quiet marker (title + class).
const TAG_KINDS = { source: 'источник', pain: 'боль', temp: 'температура', stage: 'этап', status: 'статус', custom: 'метка' };
const tagHtml = tag => {
  const { label, tone } = crmTag(tag);
  const kind = tag && Object.hasOwn(TAG_KINDS, tag.kind) ? tag.kind : null;
  return label ? `<span class="ld-badge crm-tag${kind ? ` crm-tag-${kind}` : ''} crm-tone-${tone}" title="${esc(kind ? `${TAG_KINDS[kind]}: ${label}` : label)}">${esc(label)}</span>` : '';
};
const tagsHtml = p => !demoMode() ? personTags(p).filter(t => t?.kind !== 'custom').map(tagHtml).join('') : '';
const notesHtml = p => !demoMode() ? personTags(p).filter(t => t?.kind === 'custom')
  .map(t => `<p class="crm-note crm-tag-custom" title="${esc(crmTag(t).label)}">${esc(crmTag(t).label)}</p>`).join('') : '';
const toneBadge = ({ label, tone }) => `<span class="ld-badge crm-tone-${tone}" title="${esc(label)}">${esc(label)}</span>`;
function rowChips(p, stages, details) {
  const chunks = [badges(p, stages), details ? replyBadge(p) : '', tagsHtml(p)];
  const chips = chunks.join('').match(/<span\b[^>]*>[\s\S]*?<\/span>/g) || [];
  if (chips.length <= 6) return chips.join('');
  return `${chips.slice(0, 5).join('')}<div class="crm-chip-extra">${chips.slice(5).join('')}</div><details class="crm-chip-more"><summary><span class="crm-chip-count">+${chips.length - 5}</span><span class="crm-chip-collapse">Свернуть</span></summary></details>`;
}
const emptyHtml = text => `<div class="crm-empty"><p>${text}</p></div>`;
const count = value => Number.isFinite(value) && value >= 0 ? value : 0;
// «Другое» is total minus the tiles. The stage facets partition the people; the status facets count outcome people who
// also sit in some stage (the CRM keeps outcomes inside «cancel»). Marginal facets cannot tell overlap from absence, so the
// residual is derived only when the outcomes fit inside the cancel stage and nothing is counted twice; otherwise it is null
// («unavailable»), never a wrong number.
export function funnelCounts(facets, total, stages = FUNNEL_STAGES) {
  const result = {};
  let byStage = 0, byStatus = 0;
  for (const s of stages.filter(s => !s.remainder)) {
    const [param, values] = Object.entries(s.match)[0] || [];
    const n = s.recorded ? (values || []).reduce((sum, v) => sum + count(facets?.[param]?.[v]), 0) : 0;
    result[s.key] = n;
    if (param === 'status') byStatus += n; else byStage += n;
  }
  const consistent = byStatus <= count(facets?.stage?.cancel) && byStage + count(facets?.stage?.cancel) <= count(total);
  result[stages.find(s => s.remainder).key] = consistent ? count(total) - byStage - byStatus : null;
  return result;
}
function stageQuery(stage, facets, total, stages) {
  if (!stage?.recorded || stage.countOnly) return null;
  if (!stage.remainder) return stage.match;
  // A mixed residual (unknown stages plus unsplit cancel) cannot be expressed as one AND query.
  const assigned = new Set(stages.flatMap(s => s.recorded ? s.match.stage || [] : []));
  const unknown = Object.keys(facets?.stage || {}).filter(key => key !== 'none' && key !== 'cancel' && !assigned.has(key));
  const n = unknown.reduce((sum, key) => sum + count(facets.stage[key]), 0);
  return n > 0 && n === funnelCounts(facets, total, stages)[stage.key] ? { stage: unknown } : null;
}
export function funnelHtml(facets, total, active = 'all', stages = FUNNEL_STAGES) {
  const counts = funnelCounts(facets, total, stages);
  const ready = facets != null && Number.isFinite(total);
  const tile = s => {
    const known = s.recorded && ready && counts[s.key] !== null;
    const enabled = ready && Boolean(stageQuery(s, facets, total, stages));
    const title = !s.recorded ? 'не записывается в CRM' : !known ? 'Число нельзя посчитать по этапам и статусам' : !enabled ? (s.countOnly ? 'Людей без этапа нельзя отфильтровать: только счётчик' : 'Доступен только счётчик') : s.label;
    return `<button type="button" class="ld-kpi${known && counts[s.key] === 0 ? ' crm-stage-zero' : ''}${active === s.key ? ' on' : ''}" ${enabled ? `data-crm-stage="${esc(s.key)}"` : 'disabled'} aria-pressed="${active === s.key}" title="${esc(title)}" aria-label="${esc(s.label + ': ' + (!known ? 'нет данных' : counts[s.key]) + '. ' + title)}"><span class="ld-kpi-l">${esc(s.label)}</span><b class="ld-kpi-v${!known ? ' crm-no-data' : ''}">${!known ? 'нет данных' : esc(counts[s.key])}</b></button>`;
  };
  return `<section class="crm-funnel" aria-label="Этапы"><div class="ld-kpis crm-stage-strip" tabindex="0" aria-label="Этапы" role="group"><button type="button" class="ld-kpi${ready && total === 0 ? ' crm-stage-zero' : ''}${active === 'all' ? ' on' : ''}" data-crm-stage="all" aria-pressed="${active === 'all'}"><span class="ld-kpi-l">Все</span><b class="ld-kpi-v">${ready ? esc(total) : 'нет данных'}</b></button>${stages.map(tile).join('')}</div></section>`;
}
// «В работе · 19», «Все · 116»: which stage the list below shows and how many people it holds (the tile's own number).
export function listHeadingHtml(active, facets, total, stages = FUNNEL_STAGES) {
  const stage = active === 'all' ? null : stages.find(s => s.key === active);
  if (facets == null || !Number.isFinite(total) || (active !== 'all' && !stageQuery(stage, facets, total, stages))) return '';
  const n = active === 'all' ? total : funnelCounts(facets, total, stages)[active];
  return `<h2 class="crm-list-head" data-crm-list-head tabindex="-1">${esc(`${stage ? stage.label : 'Все'} · ${n}`)}</h2>`;
}
function personStage(p, stages) {
  return stages.find(s => s.recorded && !s.remainder && Object.entries(s.match).every(([param, values]) => values.includes(param === 'status' ? status(p.status) : p.stage ?? 'none')))
    || stages.find(s => s.remainder);
}
const badges = (p, stages) => {
  const stage = personStage(p, stages);
  const display = p.stage === 'cancel' && stage.remainder ? stageTags.cancel : { label: stage.badge ?? stage.label, tone: stageTags[stage.key]?.tone || 'neutral' };
  const st = status(p.status);
  const statusDisplay = st ? (Object.hasOwn(statusTags, st) ? statusTags[st] : { label: crmLabel(st), tone: 'neutral' }) : null;
  // One badge only when the shown stage is the outcome tile of this very status (e.g. tile «Отказ» + status declined);
  // equal labels of different fields («Другое» + «Другое», a custom stage «Купил» + status bought) stay two badges.
  const sameOutcome = st !== null && st !== undefined && stage.match.status?.includes(st);
  return toneBadge(display) + (statusDisplay && !sameOutcome ? toneBadge(statusDisplay) : '');
};
// A list item's created_at is the person's first form / order / registration, not the bot start: the row says «лид N дн.».
const tenure = p => elapsedDays(p.created_at);
// The card has no created_at. «В боте с» only from bot.started_at; otherwise «Лид с» from the earliest date the card carries.
function botLineHtml(p) {
  const valid = value => elapsedDays(value) !== null;
  let label = 'В боте с', date = valid(p.bot?.started_at) ? p.bot.started_at : null;
  if (!date) {
    const rows = key => Array.isArray(p[key]) ? p[key].map(row => row?.created_at) : [];
    const dates = [p.created_at, ...rows('applications'), ...rows('orders'), ...rows('webinar')].filter(valid);
    label = 'Лид с';
    date = dates.sort((a, b) => Date.parse(a) - Date.parse(b))[0];
  }
  return date ? `<p class="ld-when">${label} ${esc(formatCrmDate(date))} · ${elapsedDays(date)} дн.</p>` : '';
}
const replyBadge = p => p.owes_reply === true
  ? `<span class="ld-badge crm-owes">ждёт ответа${Number.isFinite(p.reply_age_minutes) && p.reply_age_minutes >= 0 ? ` ${esc(formatDebtAge(p.reply_age_minutes))}` : ''}</span>` : '';
function statusNoteHtml(p) {
  const reason = Object.hasOwn(LEAD_REASON_NAMES, p.status_reason) ? LEAD_REASON_NAMES[p.status_reason] : '';
  const until = status(p.status) === 'postponed' && /^\d{4}-(\d{2})-(\d{2})/.test(p.status_until || '') ? `до ${p.status_until.slice(8, 10)}.${p.status_until.slice(5, 7)}` : '';
  return [reason, until].filter(Boolean).length ? `<p class="crm-status-note">${esc([reason, until].filter(Boolean).join(' · '))}</p>` : '';
}
function lastMessage(p) {
  const timestamps = [p.last_inbound_at, p.last_outbound_at].filter(t => typeof t === 'string' && Number.isFinite(Date.parse(t)));
  return timestamps.sort((a, b) => Date.parse(b) - Date.parse(a))[0];
}
export function personCardHtml(p, timeline, stages = FUNNEL_STAGES, dm = null) {
  return `<h2>${name(p)}</h2><div class="crm-person-status">${badges(p, stages)}</div>
    ${botLineHtml(p)}
    <div class="crm-person-tags">${tagsHtml(p)}</div>${notesHtml(p)}
    ${dmHtml(dm, demoMode(), lastMessage(p) ? formatCrmDate(lastMessage(p)) : '')}
    <section class="ld-sec crm-history"><h3>События</h3>${timelineHtml(timeline)}</section>${contactsHtml(p.identity)}`;
}
const button = (p, selected, stages = FUNNEL_STAGES, details = true) => `<div class="ld-row${p.cold === true ? ' crm-cold' : ''}${selected != null && String(p.person_id) === String(selected) ? ' sel" aria-current="true' : ''}" data-crm-person="${esc(keyAttr(p.person_id))}" tabindex="-1">
  <button type="button" class="crm-row-open" data-crm-person="${esc(keyAttr(p.person_id))}"><span class="ld-r1"><span class="ld-name-wrap"><b class="ld-name">${name(p)}</b>${typeof p.username === 'string' && p.username.trim() ? `<span class="ld-user">${demoMode() ? '@•••' : esc('@' + p.username)}</span>` : ''}</span></span></button>
  <div class="ld-r2 crm-row-chips">${rowChips(p, stages, details)}</div>
  ${notesHtml(p)}${details ? statusNoteHtml(p) : ''}
  ${details && tenure(p) !== null ? `<span class="ld-when">лид ${tenure(p)} дн.</span>` : ''}
  ${details && lastMessage(p) ? `<span class="ld-when">Последнее сообщение ${esc(formatCrmDate(lastMessage(p)))}</span>` : ''}
  ${p.updated_at ? `<span class="ld-when">Обновлено ${esc(formatCrmDate(p.updated_at))}</span>` : ''}</div>`;

export function personsHtml(items, selected = null, stages = FUNNEL_STAGES) {
  return items.map(p => button(p, selected, stages)).join('') || emptyHtml('Людей пока нет');
}
export function debtsHtml(items, selected = null) {
  return items.map(p => `<article class="crm-debt">${button(p, selected, FUNNEL_STAGES, false)}<p class="crm-debt-reason"><span class="ld-badge${['promise_due', 'next_action_due', 'postpone_expired'].includes(p.kind) ? ' crm-overdue' : ''}">${esc(label(p.kind))}</span>
    ${p.age_minutes != null ? ` <span class="ld-when">${esc(formatDebtAge(p.age_minutes))}</span>` : ''}
    ${p.since ? ` · с ${esc(formatCrmDate(p.since))}` : ''}
    ${p.due_date || p.due_at ? ` · срок ${esc(formatCrmDate(p.due_date || p.due_at))}` : ''}
    ${p.kind === 'followup_due' ? ` · ${p.allowed_now === true ? 'Окно открыто' : 'Вне окна'}${p.next_allowed_at ? ` · ${esc(formatCrmDate(p.next_allowed_at))}` : ''}` : ''}
    </p></article>`).join('') || emptyHtml('Долгов нет');
}
export function contactsHtml(identity = {}) {
  if (demoMode()) return '<p>Контакты скрыты</p>';
  const contacts = [ ...(identity.telegram || []).map(c => ({ ...c, label: 'Telegram', value: [c.username ? '@' + c.username : '', c.tg_id].filter(v => v != null && v !== '').join(' · ') })),
    ...(identity.emails || []).map(c => ({ ...c, label: 'E-mail' })),
    ...(identity.phones || []).map(c => ({ ...c, label: 'Телефон' })) ];
  const contact = c => `<dt>${c.label}</dt><dd><details class="crm-contact">
    <summary aria-label="${esc(c.label)}: ${esc(c.value)} — показать полностью"><span>${esc(c.value)}</span></summary>
    <label>Выделить и скопировать<input type="text" readonly value="${esc(c.value)}" aria-label="${esc(c.label)} полностью"></label>
    </details></dd>`;
  const group = (title, items) => `<section class="ld-sec"><h3>${title}</h3><dl class="ld-kv crm-contacts">${items.map(contact).join('') || '<dt>Контакт</dt><dd>Не указан</dd>'}</dl></section>`;
  return group('Основной контакт', contacts.filter(c => c.primary === true))
    + group('Другие и прежние контакты', contacts.filter(c => c.primary !== true));
}
export function timelineHtml(items) {
  if (demoMode()) return '<p>Лента скрыта</p>';
  // Never display message text, transcripts or outbound drafts. Only CRM notes and structured facts.
  return items.filter(e => e.kind !== 'dm').map(e => {
    // The real item is {kind, type, at, text, text_truncated, author, data, label}; payload / body / actor are older guesses kept as fallbacks.
    const p = { ...(typeof e.payload === 'object' && e.payload ? e.payload : {}), ...(typeof e.data === 'object' && e.data ? e.data : {}) };
    const note = typeof e.text === 'string' && e.text.trim() ? e.text : ['note', 'note_added'].includes(e.kind) ? e.body : null;
    const amount = e.amount_minor ?? p.amount_minor;
    const key = e.kind === 'touch' ? (e.type || p.type || e.kind) : e.kind;
    const title = label(key) === key && typeof e.label === 'string' && e.label.trim() ? e.label : label(key);
    const author = e.author ?? p.actor ?? p.actor_kind ?? e.actor ?? e.actor_kind;
    return `<article class="crm-event"><b>${esc(title)}</b>
      <p>${esc(formatCrmDate(e.at || e.created_at || e.sent_at))}${author ? ` · Автор: ${esc(Object.hasOwn(labels, author) ? labels[author] : author)}` : ''}</p>
      ${note ? `<p class="crm-note">${esc(note)}</p>${e.text_truncated === true ? '<p class="muted">Текст обрезан</p>' : ''}` : ''}
      ${p.from || p.to ? `<p>${esc(crmLabel(p.from))} → ${esc(crmLabel(p.to))}</p>` : ''}
      ${e.channel || p.channel ? `<p>Канал: ${esc(e.channel || p.channel)}</p>` : ''}
      ${Number.isFinite(amount) ? `<p>${moneyHtml(amount / 100, { sign: e.currency || p.currency || '' })}</p>` : ''}
      ${e.kind === 'tag' ? tagHtml(typeof p.tag === 'string' ? { kind: p.kind, tag: p.tag } : p.tag) : ''}
      ${['promise', 'next_action'].includes(e.kind) && typeof (p.due_date || p.due_at) === 'string' ? `<p>Срок: ${esc(formatCrmDate(p.due_date || p.due_at))}</p>` : ''}
      ${e.kind === 'order' && ['string', 'number'].includes(typeof p.order_id) ? `<p>Заказ: ${esc(p.order_id)}</p>` : ''}
      </article>`;
  }).join('') || '<p>Событий нет</p>';
}

// A block request is bounded: after this long it fails visibly (error + «Повторить») instead of staying busy forever.
export const REQUEST_TIMEOUT_MS = 15000;
class RequestTimeoutError extends Error { name = 'TimeoutError'; }
const isTimeout = e => e instanceof RequestTimeoutError;
function boundedGet(get, path, ms) {
  const own = new AbortController();
  let timer;
  const timeout = new Promise((_, reject) => { timer = setTimeout(() => { reject(new RequestTimeoutError('request timeout')); own.abort(); }, ms); });
  let call;
  try { call = Promise.resolve(get(path, { signal: own.signal })); } catch (e) { call = Promise.reject(e); }
  call.catch(() => {}); // a late answer or the abort of a timed-out request is not an error of anyone
  return Promise.race([call, timeout]).finally(() => clearTimeout(timer));
}
const freshDm = () => ({ open: false, items: [], cursor: null, more: false, busy: false, loaded: false, error: '' });
export function createCrm({ get: rawGet = (path, { signal } = {}) => apiGet(path, { signal }), onChange = () => {}, stages = FUNNEL_STAGES, segment = 'all', requestTimeoutMs = REQUEST_TIMEOUT_MS } = {}) {
  validateStages(stages);
  const get = path => boundedGet(rawGet, path, requestTimeoutMs);
  const state = { segment: CRM_SEGMENTS.some(s => s.id === segment) ? segment : 'all', mode: 'persons', stage: 'all', facets: null, total: null, items: [], pageDepth: 0, cursor: null, more: false, busy: false, error: '',
    selected: null, listScrollY: 0, card: null, timeline: [], timelineCursor: null, timelineMore: false, timelineBusy: false, cardBusy: false, cardError: '', dm: freshDm() };
  let generation = 0, selection = 0;
  function clearCard() {
    selection++;
    Object.assign(state, { selected: null, card: null, timeline: [], timelineCursor: null, timelineMore: false, timelineBusy: false, cardBusy: false, cardError: '', dm: freshDm() });
  }
  async function list(append = false, propagate = false) {
    if (state.busy || (append && !state.more)) return;
    const gen = generation;
    state.busy = true; state.error = ''; onChange();
    const params = new URLSearchParams({ limit: '50' });
    const segment = CRM_SEGMENTS.find(s => s.id === state.segment);
    if (state.mode === 'persons' && segment) params.set('segment', segment.value);
    if (state.mode === 'persons' && state.stage !== 'all') {
      for (const [param, values] of Object.entries(state.stageMatch)) params.set(param, values.join(','));
    }
    if (append && state.cursor) params.set('cursor', state.cursor);
    try {
      const page = await get(`/api/v1/crm/${state.mode}?${params}`);
      if (gen !== generation) return;
      if (!Array.isArray(page?.items)) throw new Error('Invalid CRM page');
      if (state.mode === 'persons' && state.stage === 'all' && !append) { state.facets = page.facets ?? null; state.total = page.total ?? null; }
      const items = [...(append ? state.items : []), ...page.items];
      state.items = state.mode === 'persons' ? [...new Map(items.map(p => [String(p.person_id), p])).values()] : items;
      state.pageDepth = append ? state.pageDepth + 1 : 1;
      state.cursor = page.next_cursor || null;
      state.more = page.has_more === true && Boolean(state.cursor);
    } catch (e) {
      if (e instanceof AuthError) throw e;
      if (gen !== generation) return;
      if (isAbortError(e) || (propagate && state.segment === 'all' && !isTimeout(e))) throw e;
      state.error = 'Не удалось загрузить CRM. Повторите запрос.';
    } finally { if (gen === generation) { state.busy = false; onChange(); } }
  }
  async function select(id) {
    const path = personPath(id);
    const seq = ++selection;
    Object.assign(state, { selected: id, card: null, timeline: [], timelineCursor: null, timelineMore: false, timelineBusy: false, cardBusy: true, cardError: '', dm: freshDm() }); onChange();
    try {
      const card = await get(path);
      if (seq !== selection) return;
      state.card = card; onChange();
      await loadTimeline();
    } catch (e) {
      if (e instanceof AuthError) throw e;
      if (seq !== selection) return;
      if (isAbortError(e)) throw e;
      state.cardError = 'Не удалось загрузить карточку или ленту. Повторите запрос.';
    } finally { if (seq === selection) { state.cardBusy = false; onChange(); } }
  }
  async function loadTimeline(append = false) {
    if (!state.selected || state.timelineBusy || (append && !state.timelineMore)) return;
    const seq = selection;
    const path = personPath(state.selected);
    state.timelineBusy = true; state.cardError = ''; onChange();
    const params = new URLSearchParams({ kinds: 'note,status,touch,payment,order,promise,next_action,tag', limit: '50' });
    if (append) params.set('before', state.timelineCursor);
    try {
      const page = await get(`${path}/timeline?${params}`);
      if (seq !== selection) return;
      if (!Array.isArray(page?.items)) throw new Error('Invalid timeline');
      state.timeline = [...(append ? state.timeline : []), ...page.items];
      state.timelineCursor = page.next_cursor || null;
      state.timelineMore = page.has_more === true && Boolean(state.timelineCursor);
    } catch (e) {
      if (e instanceof AuthError) throw e;
      if (seq !== selection) return;
      if (isAbortError(e)) throw e;
      state.cardError = 'Не удалось загрузить ленту. Повторите запрос.';
    } finally { if (seq === selection) { state.timelineBusy = false; onChange(); } }
  }
  async function loadDm(append = false) {
    const dm = state.dm;
    if (!state.selected || demoMode() || dm.busy || (append && !dm.more)) return;
    const seq = selection;
    const path = personPath(state.selected);
    dm.busy = true; dm.error = ''; onChange();
    const params = new URLSearchParams({ kinds: 'dm', limit: '50' });
    if (append) params.set('before', dm.cursor);
    try {
      const page = await get(`${path}/timeline?${params}`);
      if (seq !== selection) return;
      if (!Array.isArray(page?.items)) throw new Error('Invalid dm history');
      const known = new Set(append ? dm.items.map(dmKey).filter(key => key !== null) : []);
      const fresh = page.items.filter(m => {
        if (m?.kind !== 'dm') return false;
        const key = dmKey(m);
        if (key === null) return true;
        if (known.has(key)) return false;
        known.add(key);
        return true;
      });
      dm.items = [...(append ? dm.items : []), ...fresh];
      dm.cursor = page.next_cursor || null;
      dm.more = page.has_more === true && Boolean(dm.cursor);
      dm.loaded = true;
    } catch (e) {
      if (e instanceof AuthError) throw e;
      if (seq !== selection) return;
      if (isAbortError(e)) throw e;
      dm.error = 'Не удалось загрузить переписку. Повторите запрос.';
    } finally { if (seq === selection) { dm.busy = false; onChange(); } }
  }
  return { state, list, select, loadTimeline, loadDm,
    async openDm() {
      if (!state.card) return;
      state.dm.open = true; onChange();
      if (!state.dm.loaded && !state.dm.busy) await loadDm();
    },
    closeDm() { state.dm.open = false; onChange(); },
    async setSegment(id) {
      if (id !== 'all' && !CRM_SEGMENTS.some(s => s.id === id)) return;
      generation++; clearCard();
      Object.assign(state, { segment: id, stage: 'all', stageMatch: {}, facets: null, total: null,
        items: [], pageDepth: 0, cursor: null, more: false, busy: false, error: '' });
      await list();
    },
    async setStage(key) {
      const stage = stages.find(s => s.key === key);
      const match = key === 'all' ? {} : stageQuery(stage, state.facets, state.total, stages);
      if (!match) return;
      generation++; clearCard();
      Object.assign(state, { stage: key, stageMatch: match, items: [], pageDepth: 0, cursor: null, more: false, busy: false, error: '' });
      await list();
    },
    close() { clearCard(); onChange(); },
    dispose() { generation++; clearCard(); },
    async start() {
      try { await list(false, true); return true; }
      catch (e) { if (e instanceof AuthError || isAbortError(e)) throw e; state.unavailableStatus = e.status; return false; }
    },
    async switchMode(mode) {
      if (!['persons', 'debts'].includes(mode)) return;
      generation++; clearCard();
      Object.assign(state, { mode, items: [], pageDepth: 0, cursor: null, more: false, busy: false, error: '' });
      await list();
    },
  };
}

let active = null, activeAgents = null, stripObserver = null, renderGeneration = 0;
export function leaveCrm() { stripObserver?.disconnect(); stripObserver = null; renderGeneration++; active?.dispose(); active = null; activeAgents?.dispose(); activeAgents = null; }
export async function renderCrm(root, { isCurrent = () => true, signal, viewSignal, onAuthError = () => {}, onUnavailable = () => {}, requestTimeoutMs } = {}) {
  const segment = segmentFromHash(globalThis.location?.hash || '');
  const previous = active && active.state.segment === segment ? { pageDepth: active.state.pageDepth, mode: active.state.mode, stage: active.state.stage, selected: active.state.selected, listScrollY: active.state.listScrollY } : null;
  leaveCrm();
  const gen = renderGeneration;
  const sessionLive = sessionGuard();
  let mounted = false, restoreSelection = true;
  const requestSignal = () => mounted ? viewSignal : signal;
  const live = () => gen === renderGeneration && sessionLive() && isCurrent() && !requestSignal()?.aborted;
  let authHandled = false;
  const ownsView = () => gen === renderGeneration && isCurrent();
  function expire(error) {
    if (authHandled || !ownsView()) return;
    authHandled = true;
    leaveCrm();
    root.onclick = null;
    root.innerHTML = '';
    onAuthError(error);
  }
  // ``deadline``: the bounded-request signal of createCrm; it ends the fetch together with the view's own signal.
  async function get(path, { signal: deadline } = {}) {
    const base = requestSignal();
    try { return await apiGet(path, { signal: deadline && base ? AbortSignal.any([base, deadline]) : deadline ?? base }); }
    catch (error) {
      if (error instanceof AuthError) expire(error);
      throw error;
    }
  }
  // Background errors have already been handled by the request boundary or controllers.
  const consume = () => {};
  const ctl = createCrm({ get, segment, requestTimeoutMs, onChange: () => { if (mounted && live()) paint(); } });
  const agents = createAgents({ get,
    onChange: reason => {
      if (!mounted || !live()) return;
      paint();
      if (reason === 'card-ready') root.querySelector('.crm-agent-layer')?.scrollIntoView?.({
        block: 'start',
        behavior: globalThis.window?.matchMedia?.('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth',
      });
    } });
  activeAgents = agents;
  active = ctl;
  ctl.state.listScrollY = previous?.listScrollY ?? 0;
  const phone = () => globalThis.window?.matchMedia?.('(max-width: 899px)').matches;
  function closeDm() {
    ctl.closeDm();
    root.querySelector('[data-crm-dm-open]')?.focus?.({ preventScroll: true });
  }
  function closePerson() {
    restoreSelection = false;
    ctl.close();
    if (phone()) globalThis.window?.scrollTo({ top: ctl.state.listScrollY, behavior: 'instant' });
  }
  // The first message row fully in view: its key and its distance from the top of the scroller (null when the DOM has no keyed rows).
  function dmAnchor(scroll) {
    const top = scroll.getBoundingClientRect?.().top;
    if (!Number.isFinite(top)) return null;
    for (const row of scroll.querySelectorAll?.('[data-dm-key]') ?? []) {
      const offset = row.getBoundingClientRect().top - top;
      if (offset >= 0) return { key: row.getAttribute('data-dm-key'), offset };
    }
    return null;
  }
  // Desktop panes scroll internally; the innerHTML swap recreates them at the top.
  // Keep each pane's offset only while the same person card / same list mode stays open.
  let painted = null;
  // Server-rendered roots always have querySelector; the bare roots of unit tests may not.
  const q = selector => root.querySelector?.(selector) ?? null;
  function paint() {
    const s = ctl.state;
    const busy = s.busy || !mounted;
    const oldScroll = q('.crm-dm-scroll');
    const dmPosition = oldScroll ? { top: oldScroll.scrollTop, height: oldScroll.scrollHeight, anchor: dmAnchor(oldScroll) } : null;
    const focused = globalThis.document?.activeElement;
    const dmFocus = focused?.closest?.('.crm-dm-panel') ? focused.getAttribute('data-dm-focus') : null;
    const stageFocus = focused?.getAttribute?.('data-crm-stage');
    const stripLeft = q('.crm-stage-strip')?.scrollLeft ?? 0;
    const stageChanged = !painted || painted.stage !== s.stage || painted.mode !== s.mode;
    const firstMessages = !painted?.dmLoaded;
    const dmChanged = painted?.dmCount !== s.dm.items.length || painted?.dmMore !== s.dm.more;
    const keep = painted && {
      card: s.selected != null && String(painted.selected) === String(s.selected) ? q('.crm-card')?.scrollTop ?? 0 : 0,
      list: painted.mode === s.mode && painted.stage === s.stage ? q('.ld-list')?.scrollTop ?? 0 : 0,
    };
    // A stage change empties the list while it loads: keep the screen as tall as it was, or the browser clamps scrollY of a scrolled page.
    const heldHeight = busy && !s.items.length && painted ? q('.crm-screen')?.getBoundingClientRect?.().height : 0;
    root.innerHTML = `<section data-screen="crm" class="crm-screen${s.selected ? ' crm-card-open' : ''}"><header class="page-head"><div><h1>CRM</h1><p class="muted">Только чтение: данные меняют агенты</p></div></header><nav class="ld-filters" aria-label="CRM">
      <button type="button" class="ld-chip ${s.mode === 'persons' ? 'on' : ''}" data-crm-mode="persons" aria-pressed="${s.mode === 'persons'}">Люди</button>
      <button type="button" class="ld-chip ${s.mode === 'debts' ? 'on' : ''}" data-crm-mode="debts" aria-pressed="${s.mode === 'debts'}">Долги</button></nav>
      ${s.mode === 'persons' ? segmentsHtml(s.segment, s.facets) : ''}
      ${s.mode === 'persons' ? funnelHtml(s.facets, s.total, s.stage) : ''}
      <div class="crm-columns"><div class="ld-list" aria-busy="${busy}">
      ${s.mode === 'persons' ? listHeadingHtml(s.stage, s.facets, s.total) : ''}
      ${!s.items.length && (busy || s.error) ? '' : s.mode === 'persons' ? personsHtml(s.items, s.selected) : debtsHtml(s.items, s.selected)}
      ${busy ? crmLoadingHtml('Загрузка CRM…', Boolean(s.items.length)) : ''}
      ${s.error ? crmErrorHtml(s.error, 'data-crm-retry') : ''}
      ${s.more ? `<button type="button" class="ld-chip" data-crm-more ${s.busy ? 'disabled' : ''}>Ещё</button>` : ''}</div>
      <section class="crm-card" tabindex="-1" aria-label="Карточка человека" aria-busy="${s.cardBusy || s.timelineBusy || s.dm.busy}">
      ${s.selected ? '<button type="button" class="ld-back crm-back" data-crm-close>← Назад к списку</button>' : emptyHtml('Выберите человека в списке, чтобы открыть контакты и ленту')}
      ${s.card ? personCardHtml(s.card, s.timeline, FUNNEL_STAGES, s.dm) : ''}
      ${s.timelineMore ? `<button type="button" class="ld-chip" data-crm-timeline-more ${s.timelineBusy ? 'disabled' : ''}>Показать ещё</button>` : ''}
      ${s.cardBusy || s.timelineBusy ? crmLoadingHtml('Загрузка…', true) : ''}
      ${s.cardError ? crmErrorHtml(s.cardError, 'data-crm-card-retry') : ''}
      </section></div>${agentsHtml(agents.state)}</section>`;
    if (heldHeight > 0) { const screen = q('.crm-screen'); if (screen?.style) screen.style.minHeight = `${Math.ceil(heldHeight)}px`; }
    const strip = q('.crm-stage-strip');
    if (strip) strip.scrollLeft = stripLeft;
    if (stageFocus && /^[a-z][a-z0-9_]*$/.test(stageFocus)) q('[data-crm-stage="' + stageFocus + '"]')?.focus?.({ preventScroll: true });
    if (stageChanged) q('.crm-stage-strip [aria-pressed="true"]')?.scrollIntoView?.({
      inline: 'start', block: 'nearest',
      behavior: 'instant', // No animation survives the synchronous DOM replacement; also respects reduced motion.
    });
    stripObserver?.disconnect();
    stripObserver = null;
    if (strip) {
      const updateEdges = () => {
        const funnel = strip.parentElement;
        funnel?.classList.toggle('crm-scroll-left', strip.scrollLeft > 1);
        funnel?.classList.toggle('crm-scroll-right', strip.scrollWidth - strip.clientWidth - strip.scrollLeft > 1);
      };
      strip.onscroll = updateEdges;
      updateEdges();
      if (typeof ResizeObserver !== 'undefined') {
        stripObserver = new ResizeObserver(updateEdges);
        stripObserver.observe(strip);
      }
    }
    const dialog = q('.crm-dm-panel');
    if (dialog?.showModal) {
      dialog.showModal();
      dialog.oncancel = event => { event.preventDefault(); closeDm(); };
      const focusTarget = dmFocus ? dialog.querySelector('[data-dm-focus="' + dmFocus + '"]') : null;
      (focusTarget || dialog.querySelector('[data-crm-dm-close]'))?.focus({ preventScroll: true });
    }
    const dmScroll = q('.crm-dm-scroll');
    if (dmScroll) {
      dmScroll.scrollTop = !dmPosition || firstMessages
        ? dmScroll.scrollHeight
        : dmPosition.top + (dmChanged ? dmScroll.scrollHeight - dmPosition.height : 0);
      // Fine alignment: the message the reader looked at keeps its distance from the top even if its own height changed.
      const row = dmPosition?.anchor && !firstMessages ? [...dmScroll.querySelectorAll?.('[data-dm-key]') ?? []].find(r => r.getAttribute('data-dm-key') === dmPosition.anchor.key) : null;
      if (row) dmScroll.scrollTop += row.getBoundingClientRect().top - dmScroll.getBoundingClientRect().top - dmPosition.anchor.offset;
    }
    painted = { selected: s.selected, mode: s.mode, stage: s.stage, dmMore: s.dm.more, dmLoaded: s.dm.loaded, dmCount: s.dm.items.length };
    if (keep?.card) q('.crm-card').scrollTop = keep.card;
    if (keep?.list) q('.ld-list').scrollTop = keep.list;
  }
  root.onclick = null;
  paint();
  try {
    const available = await ctl.start();
    if (!live()) return true;
    if (!available) { if (active === ctl) active = null; onUnavailable(ctl.state.unavailableStatus); return false; }
    mounted = true;
    root.onclick = event => {
      if (event.target.closest('.crm-chip-more')) return;
      const el = event.target.closest('button, [data-crm-person]');
      if (!el || !root.contains(el) || !live()) return;
      if (['data-crm-mode', 'data-crm-person', 'data-crm-close', 'data-crm-stage'].some(attr => el.hasAttribute(attr))) restoreSelection = false;
      let work;
      if (el.hasAttribute('data-agents-days')) work = agents.load(Number(el.dataset.agentsDays));
      else if (el.hasAttribute('data-agents-group')) work = agents.load(agents.state.days, !agents.state.group);
      else if (el.hasAttribute('data-agents-retry')) work = agents.load();
      else if (el.hasAttribute('data-agent-name')) work = agents.select(el.dataset.agentName);
      else if (el.hasAttribute('data-agent-retry')) work = agents.select(agents.state.selected);
      else if (el.hasAttribute('data-agent-close')) agents.close();
      else if (el.hasAttribute('data-crm-segment')) {
        restoreSelection = false;
        globalThis.location.hash = hashWithSegment(globalThis.location.hash, el.dataset.crmSegment);
      }
      else if (el.hasAttribute('data-crm-stage')) {
        work = ctl.setStage(el.dataset.crmStage);
      }
      else if (el.hasAttribute('data-crm-mode')) work = ctl.switchMode(el.dataset.crmMode);
      else if (el.hasAttribute('data-crm-person')) {
        if (!ctl.state.selected) ctl.state.listScrollY = globalThis.window?.scrollY ?? 0;
        const fromAgent = Boolean(el.closest?.('.crm-agents'));
        work = ctl.select(keyFromAttr(el.dataset.crmPerson));
        const card = root.querySelector('.crm-card');
        card?.focus({ preventScroll: true });
        if (phone()) card?.scrollIntoView({ block: 'start' });
        // A sticky card's painted position is not its layout position.
        else if (fromAgent) root.querySelector('.crm-columns')?.scrollIntoView({ block: 'start' });
        // Wide screen, page unscrolled: a card that starts in the lower half would hide its «Переписка» button below the fold.
        else if (card?.getBoundingClientRect && card.getBoundingClientRect().top > (globalThis.innerHeight ?? 0) / 2) card.scrollIntoView({ block: 'start' });
      }
      else if (el.hasAttribute('data-crm-dm-open')) work = ctl.openDm();
      else if (el.hasAttribute('data-crm-dm-close')) closeDm();
      else if (el.hasAttribute('data-crm-dm-more')) work = ctl.loadDm(true);
      else if (el.hasAttribute('data-crm-dm-retry')) work = ctl.loadDm(ctl.state.dm.items.length > 0 && Boolean(ctl.state.dm.cursor));
      else if (el.hasAttribute('data-crm-timeline-more')) work = ctl.loadTimeline(true);
      else if (el.hasAttribute('data-crm-more')) work = ctl.list(true);
      else if (el.hasAttribute('data-crm-retry')) work = ctl.list(Boolean(ctl.state.cursor));
      else if (el.hasAttribute('data-crm-card-retry')) work = ctl.state.card ? ctl.loadTimeline(Boolean(ctl.state.timelineCursor)) : ctl.select(ctl.state.selected);
      else if (el.hasAttribute('data-crm-close')) {
        closePerson();
      }
      Promise.resolve(work).catch(consume);
    };
    paint();
    // The registry is independent of the person list and never blocks the existing screen.
    agents.load().catch(consume);
    if (restoreSelection && live() && previous?.stage && previous.stage !== 'all') await ctl.setStage(previous.stage);
    if (live() && previous?.mode === 'debts') await ctl.switchMode('debts');
    while (restoreSelection && live() && ctl.state.mode === previous?.mode
      && ctl.state.pageDepth < previous.pageDepth && ctl.state.more && !ctl.state.error) {
      await ctl.list(true);
    }
    if (restoreSelection && previous?.selected && live()) await ctl.select(previous.selected);
    return true;
  } catch (error) {
    // Auth was observed at the request boundary, including departed renderers.
    if (error instanceof AuthError) return true;
    throw error;
  }
}
