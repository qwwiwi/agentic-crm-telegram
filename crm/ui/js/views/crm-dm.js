// Lazy correspondence dialog of the CRM person card: the Telegram messages of timeline kind=dm.
// Bubbles: left for the lead, right for us.
// Message text is untrusted: it is escaped, shown as plain text, and links are never activated.
import { escapeHtml } from '../format.js';
import { ATTACH_TEXT, dayLabel, msgDay, msgTime, parseMedia } from '../dm-text.js';

const esc = value => escapeHtml(String(value ?? ''));
const CLIP = '<svg viewBox="0 0 24 24" width="14" height="14" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" '
  + 'stroke-linecap="round" stroke-linejoin="round"><path d="M21 11.5 12.6 20a5 5 0 0 1-7.1-7.1l8.5-8.5a3.3 3.3 0 0 1 4.7 4.7l-8.5 8.5a1.7 1.7 0 0 1-2.4-2.4L15.6 7.4"/></svg>';
// The archive knows two sides only: on ours the owner or an agent wrote, it cannot tell which.
const AUTHORS = { person: 'Лид', founder: 'Мы' };

// A message is identified by (chat_tg_id, msg_id): msg_id alone repeats across chats. null = no identity (never deduplicated).
export const dmKey = m => m?.msg_id == null ? null : `${String(m.chat_tg_id ?? '')}:${String(m.msg_id)}`;

// Oldest → newest (time, then msg_id, then chat), a repeated (chat, msg) dropped.
function chronologicalDm(items) {
  const seen = new Set();
  const list = items.filter(m => {
    if (!m || typeof m !== 'object') return false;
    const key = dmKey(m);
    if (key === null) return true;
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
  const at = m => { const t = new Date(m.at).getTime(); return Number.isNaN(t) ? 0 : t; };
  const num = v => Number(v) || 0;
  return list.sort((x, y) => at(x) - at(y) || num(x.msg_id) - num(y.msg_id) || num(x.chat_tg_id) - num(y.chat_tg_id));
}

function bubbles(items) {
  const all = chronologicalDm(items).map(m => ({ ...m, sent_at: m.at }));
  let html = '', day = null, prev = null;
  for (const m of all) {
    const d = msgDay(m.sent_at);
    if (d !== day) { html += `<div class="dm-day"><span>${esc(dayLabel(d))}</span></div>`; day = d; prev = null; }
    const side = m.author === 'founder' ? 'founder' : 'lead';
    const raw = typeof m.text === 'string' ? m.text : '';
    const marker = parseMedia(raw);
    const text = marker ? marker.caption : raw;
    const who = prev !== m.author ? `<div class="dm-who">${esc(Object.hasOwn(AUTHORS, m.author) ? AUTHORS[m.author] : '—')}</div>` : '';
    const att = marker ? `<span class="dm-att dm-att-file">${CLIP}${esc(marker.label)}</span>`
        + (marker.transcript ? `<div class="dm-transcript">${esc(marker.transcript)}</div>` : '')
      : m.media || !raw ? `<span class="dm-att">${CLIP}${esc(ATTACH_TEXT)}</span>` : '';
    const key = dmKey(m);
    html += `<div class="dm-row dm-${side}"${key === null ? '' : ` data-dm-key="${esc(key)}"`}><div class="dm-bubble">${who}${att}${text ? `<div class="dm-text">${esc(text)}</div>` : ''}`
      + `${m.text_truncated === true ? '<div class="dm-cut">Текст обрезан</div>' : ''}<span class="dm-time">${esc(msgTime(m.sent_at))}</span></div></div>`;
    prev = m.author;
  }
  return html;
}

// dm: { open, items, more, busy, loaded, error } of the controller; demo mode never shows personal text.
export function dmHtml(dm, demo = false, lastDate = '') {
  const d = dm || { items: [] };
  const secondary = !demo ? lastDate || (d.loaded ? String(d.items.length) : '') : '';
  const trigger = `<button type="button" class="ld-chip crm-dm-toggle" data-crm-dm-open aria-expanded="${Boolean(d.open)}" aria-haspopup="dialog"><span>Переписка</span>${secondary ? `<small class="crm-dm-date">${esc(secondary)}</small>` : ''}<span class="crm-dm-chevron" aria-hidden="true">›</span></button>`;
  if (!d.open) return trigger;
  const head = '<header class="crm-dm-head"><h3 id="crm-dm-title">Переписка</h3><button type="button" class="ld-chip" data-crm-dm-close data-dm-focus="close" autofocus>Закрыть</button></header>';
  const panel = content => `${trigger}<dialog class="ld-sec crm-dm crm-dm-panel" aria-modal="true" aria-labelledby="crm-dm-title">${head}<div class="crm-dm-scroll" tabindex="0" data-dm-focus="scroll" aria-label="Переписка" aria-busy="${Boolean(d.busy)}">${content}</div></dialog>`;
  if (demo) return panel('<p>Переписка скрыта</p>');
  const older = d.more && d.items.length
    ? `<button type="button" class="ld-chip crm-dm-more" data-crm-dm-more data-dm-focus="more" ${d.busy ? 'disabled' : ''}>Показать ещё</button>` : '';
  const empty = d.loaded && !d.items.length && !d.error ? '<p class="dm-note muted">Переписки в архиве нет</p>' : '';
  const error = d.error ? `<p class="dm-note ld-dm-error">${esc(d.error)}</p><button type="button" class="btn ghost ld-more" data-crm-dm-retry data-dm-focus="retry">Повторить</button>` : '';
  const loading = d.busy && !d.items.length ? '<p class="dm-note muted">Загружаю…</p>' : '';
  return panel(`${older}<div class="crm-dm-thread">${bubbles(d.items || [])}</div>${empty}${loading}${error}`);
}
