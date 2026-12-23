// Texts of the correspondence: Moscow time, days, and the media marker of an archived message.
const DASH = "–";
const MONTHS_GEN = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября",
  "ноября", "декабря"];
export const ATTACH_TEXT = "Вложение";
const MSK_PARTS = new Intl.DateTimeFormat("en-GB", { timeZone: "Europe/Moscow", year: "numeric", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", hourCycle: "h23" });

// {y, m, d, hh, mm} in Moscow time, or null for nothing / garbage.
function mskParts(ts) {
  if (!ts) return null;
  const t = new Date(ts);
  if (Number.isNaN(t.getTime())) return null;
  const o = {};
  for (const { type, value } of MSK_PARTS.formatToParts(t)) o[type] = value;
  return { y: o.year, m: o.month, d: o.day, hh: o.hour, mm: o.minute };
}

// «14:52» (Moscow) on a bubble.
export function msgTime(ts) {
  const p = mskParts(ts);
  return p ? `${p.hh}:${p.mm}` : DASH;
}

// «2026-10-14»: the Moscow day a message belongs to ("" when the time is unknown).
export function msgDay(ts) {
  const p = mskParts(ts);
  return p ? `${p.y}-${p.m}-${p.d}` : "";
}

// «14 октября»; another year than ``now``'s gets it: «28 декабря 2025».
export function dayLabel(day, now = new Date()) {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(day || "");
  if (!m) return "Дата неизвестна";
  const label = `${Number(m[3])} ${MONTHS_GEN[Number(m[2]) - 1]}`;
  return msgDay(now).slice(0, 4) === m[1] ? label : `${label} ${m[1]}`;
}

// Media in an archived DM text (the archiver writes it): the text starts
// with one chip marker «[kind…]» – «[фото]», «[файл: name, size]», «[голосовое 0:11]», «[кружок 0:12]», «[видео 0:35]»,
// «[аудио: title, 0:40]», «[GIF]», «[стикер]», «[опрос: q]», «[геолокация]», «[контакт: name]», «[вложение: Type]» –
// then the caption; for голосовое / кружок the first « Расшифровка: » after the marker starts the transcript.
const MEDIA_KINDS = ["фото", "файл", "голосовое", "кружок", "видео", "аудио", "GIF", "стикер", "опрос", "геолокация", "контакт",
  "вложение"];
const MEDIA_RE = new RegExp(`^\\[(${MEDIA_KINDS.join("|")})(?:([: ])([^\\]\\n]*))?\\]`);
export const TX_LABEL = "Расшифровка: ";
const VOICE_KINDS = new Set(["голосовое", "кружок"]);

// {kind, label, caption, transcript} for a marker text, or null for a plain message. ``label`` is the badge:
// «Голосовое 0:11», «Файл: brief.pdf, 350 KB», «Фото», «Кружок 0:12».
export function parseMedia(text) {
  if (typeof text !== "string") return null;
  const m = MEDIA_RE.exec(text);
  if (!m) return null;
  const kind = m[1];
  const detail = (m[3] || "").trim();
  const head = kind === "GIF" ? kind : kind[0].toUpperCase() + kind.slice(1);
  const label = detail ? `${head}${m[2] === ":" ? ":" : ""} ${detail}` : head;
  let caption = text.slice(m[0].length);
  let transcript = "";
  if (VOICE_KINDS.has(kind)) {
    const i = caption.indexOf(TX_LABEL);
    if (i !== -1) { transcript = caption.slice(i + TX_LABEL.length).trim(); caption = caption.slice(0, i); }
  }
  return { kind, label, caption: caption.trim(), transcript };
}
