import { FUNNEL_STAGES } from './funnel-stages.mjs';

// The words the people behind the links are used to: extend with your own source slugs.
const sources = { instagram: 'Instagram', reels: 'Reels', youtube: 'YouTube', stories: 'Сторис', site: 'Сайт', ads: 'Реклама',
  tg_channel: 'Telegram-канал', webinar: 'Вебинар', referral: 'Рекомендация', order_only: 'Только заказ', bot: 'Бот', dm: 'Личка' };
export const statusTags = { open: { label: 'Открыт', tone: 'neutral' }, bought: { label: 'Купил', tone: 'paid' },
  declined: { label: 'Отказ', tone: 'danger' }, postponed: { label: 'Отложил', tone: 'deferred' }, no_response: { label: 'Нет ответа', tone: 'neutral' } };
const stageTones = { form: 'neutral', new: 'neutral', talk: 'source', terms: 'source', awaiting: 'waiting',
  partial: 'partial', paid: 'paid', cancel: 'danger', refund: 'danger', declined: 'danger', postponed: 'deferred' };
export const stageTags = Object.fromEntries([...FUNNEL_STAGES.map(s => [s.key, { label: s.label, tone: stageTones[s.key] || 'neutral' }]),
  ['cancel', { label: 'Отмена', tone: 'danger' }]]);
const money = { paid: { label: 'Оплачено', tone: 'paid' }, waiting_payment: { label: 'Ждёт оплату', tone: 'waiting' }, wants_installments: { label: 'Хочет рассрочку', tone: 'waiting' } };
const temperatures = { hot: { label: 'Горячий', tone: 'hot' }, warm: { label: 'Тёплый', tone: 'waiting' }, cold: { label: 'Холодный', tone: 'cold' } };
const own = (map, key) => Object.hasOwn(map, key) ? map[key] : null;
const text = value => typeof value === 'string' ? value.trim() : '';
export function crmTag(tag) {
  const raw = typeof tag === 'string' ? tag : typeof tag?.tag === 'string' ? tag.tag : '';
  const kind = typeof tag === 'object' && tag ? tag.kind : null;
  if (kind === 'source') {
    const label = own(sources, raw);
    if (label) return { label, tone: 'source' };
  }
  const map = { stage: money, status: statusTags, temp: temperatures };
  const known = own(map, kind);
  if (known && own(known, raw)) return { ...known[raw] };
  if (kind === 'pain' && raw) return { label: `Боль: ${raw[0].toUpperCase()}${raw.slice(1)}`, tone: 'pain' };
  return { label: raw, tone: 'neutral' };
}
export function personTags(p) {
  const st = typeof p.status === 'object' && p.status ? p.status.value : p.status;
  const tags = Array.isArray(p.tags) ? [...p.tags] : [];
  // First among the source tags, so the +N overflow does not hide where the person came from.
  if (text(p.acq_source)) tags.unshift({ kind: 'source', tag: p.acq_source });
  if (typeof p.temperature === 'string' && p.temperature) tags.unshift({ kind: 'temp', tag: p.temperature });
  const seen = new Set();
  const order = ['temp', 'stage', 'source', 'pain'];
  return tags.filter(t => {
    if (t?.kind === 'stage' && t.tag === 'paid' && p.stage === 'paid') return false;
    if (t?.kind === 'status' && t.tag === st && own(statusTags, st)) return false;
    // Source tags are compared by what the owner reads: two slugs may share one label.
    const key = JSON.stringify([typeof t === 'object' ? t?.kind : null,
      t?.kind === 'source' ? crmTag(t).label : typeof t === 'string' ? t : t?.tag]);
    if (seen.has(key)) return false;
    seen.add(key); return Boolean(crmTag(t).label);
  }).sort((a, b) => {
    const rank = t => order.includes(t?.kind) ? order.indexOf(t.kind) : order.length;
    return rank(a) - rank(b);
  });
}
