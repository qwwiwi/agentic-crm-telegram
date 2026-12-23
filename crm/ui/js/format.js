// Formatting shared by all views: Russian locale, en dash, «нет данных» for null.
const NBSP = " ";
export const NO_DATA = "нет данных";

export function fmtNum(v) {
  if (v === null || v === undefined || Number.isNaN(v)) return NO_DATA;
  return Math.round(v).toLocaleString("ru-RU").replace(/\s/g, NBSP);
}

// «Режим показа» (js/demo.js): screen sharing. A masked value never reaches the DOM.
const MASK = "•••";
let demo = false;

export function demoMode() {
  return demo;
}

export function setDemoMode(v) {
  demo = Boolean(v);
}

// A money value as HTML; the currency code or sign goes after the number.
export function moneyHtml(v, { sign = "" } = {}) {
  if (v === null || v === undefined || Number.isNaN(v)) return NO_DATA;
  return `<span class="money">${demo ? MASK : escapeHtml(`${fmtNum(v)}${sign ? NBSP + sign : ""}`)}</span>`;
}

export function escapeHtml(s) {
  const map = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
  return String(s).replace(/[&<>"']/g, (c) => map[c]);
}


// Timestamps share Moscow time; calendar-only deadlines keep their calendar date.
export function formatLeadDate(value, none = '—') {
  if (typeof value !== 'string' || !value.trim()) return none;
  const input = value.trim();
  const calendar = /^(\d{4})-(\d{2})-(\d{2})(?:$|[Tt\s])/.exec(input);
  if (calendar) {
    const [, y, m, d] = calendar.map(Number);
    const leap = y % 4 === 0 && (y % 100 !== 0 || y % 400 === 0);
    const days = [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
    if (m < 1 || m > 12 || d < 1 || d > days[m - 1]) return none;
    if (/^\d{4}-\d{2}-\d{2}$/.test(input)) return `${calendar[3]}.${calendar[2]}`;
  }
  const date = new Date(input);
  if (!Number.isFinite(date.getTime())) return none;
  return date.toLocaleString('ru-RU', { day: '2-digit', month: '2-digit', hour: '2-digit',
    minute: '2-digit', hourCycle: 'h23', timeZone: 'Europe/Moscow' });
}

// Whole elapsed days for CRM bot tenure; missing/invalid dates are not zero days.
export function elapsedDays(value, now = Date.now()) {
  if (formatLeadDate(value, '') === '') return null;
  const time = Date.parse(value);
  return Number.isFinite(time) ? Math.max(0, Math.floor((now - time) / 86400000)) : null;
}
