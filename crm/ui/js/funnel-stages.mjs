// Static ES module, loaded and cached with the app's existing module graph.
// A step your CRM does not record yet may stand here with recorded: false: the tile then says «нет данных».
// `match` is what a tile counts in the facets and also the list filter the CRM is asked for it, so the list holds exactly
// the people the number counts: an outcome status is asked alone (facets.status counts it whatever the stage is).
// stage=none is a 400 for the CRM, hence the count-only tile.
// `badge` is the singular label of one person where the tile's `label` is plural.
export const FUNNEL_STAGES = [
  { key: 'registered', label: 'Регистрации', badge: 'Регистрация', match: { stage: ['registered'] }, recorded: true, group: 'line' },
  { key: 'form', label: 'Анкета', match: { stage: ['form'] }, recorded: true, group: 'line' },
  { key: 'new', label: 'Новый', match: { stage: ['new'] }, recorded: true, group: 'line' },
  { key: 'talk', label: 'В работе', match: { stage: ['talk'] }, recorded: true, group: 'line' },
  { key: 'terms', label: 'Условия', match: { stage: ['terms'] }, recorded: true, group: 'line' },
  { key: 'awaiting', label: 'Ждём оплату', match: { stage: ['awaiting'] }, recorded: true, group: 'line' },
  { key: 'partial', label: 'Предоплата', match: { stage: ['partial'] }, recorded: true, group: 'line' },
  { key: 'paid', label: 'Оплатил', match: { stage: ['paid'] }, recorded: true, group: 'line' },
  { key: 'postponed', label: 'Отложил', match: { status: ['postponed'] }, recorded: true, group: 'outcome' },
  { key: 'declined', label: 'Отказ', match: { status: ['declined'] }, recorded: true, group: 'outcome' },
  { key: 'no_response', label: 'Нет ответа', match: { status: ['no_response'] }, recorded: true, group: 'outcome' },
  { key: 'refund', label: 'Возврат', match: { stage: ['refund'] }, recorded: true, group: 'outcome' },
  { key: 'none', label: 'Без этапа', match: { stage: ['none'] }, recorded: true, group: 'outcome', countOnly: true },
  { key: 'other', label: 'Другое', match: {}, recorded: true, group: 'outcome', remainder: true },
];

export function validateStages(stages) {
  const keys = new Set(), matches = new Set();
  for (const s of stages) {
    if (!/^[a-z][a-z0-9_]*$/.test(s.key) || s.key === 'all' || keys.has(s.key)
      || typeof s.label !== 'string' || !s.label.trim() || typeof s.recorded !== 'boolean'
      || !['line', 'outcome'].includes(s.group) || !s.match || typeof s.match !== 'object') throw new Error('Invalid funnel stage');
    keys.add(s.key);
    const entries = Object.entries(s.match);
    // Marginal facets cannot count intersections. Status outcomes imply cancel in the CRM contract.
    if (entries.length > 1 || (s.recorded && !s.remainder && entries.length !== 1)) throw new Error('Uncountable funnel match');
    for (const [param, values] of entries) {
      if (!['stage', 'status'].includes(param) || !Array.isArray(values) || !values.length) throw new Error('Invalid funnel match');
      for (const value of values) {
        if (typeof value !== 'string' || !value || value.includes(',') || matches.has(`${param}:${value}`)
          || (param === 'status' && !['postponed', 'declined', 'no_response'].includes(value))) throw new Error('Overlapping or uncountable funnel match');
        matches.add(`${param}:${value}`);
      }
    }
  }
  if (stages.filter(s => s.remainder).length !== 1
    || (matches.has('stage:cancel') && [...matches].some(m => m.startsWith('status:')))) throw new Error('Invalid funnel partition');
  return stages;
}
validateStages(FUNNEL_STAGES);

// Event segments share the CRM list contract: ``value`` is the ``segment`` filter of GET /persons.
export const CRM_SEGMENTS = [
  { id: 'webinar', title: 'Вебинар', value: 'webinar' },
  { id: 'main', title: 'Основной продукт', value: 'main' },
];
export function validateSegments(segments) {
  const ids = new Set(), values = new Set();
  for (const s of segments) {
    if (typeof s.id !== 'string' || !/^[a-z][a-z0-9_]*$/.test(s.id) || s.id === 'all' || ids.has(s.id)
      || typeof s.title !== 'string' || !s.title.trim()
      || typeof s.value !== 'string' || !/^[a-z][a-z0-9_]*$/.test(s.value) || values.has(s.value)) throw new Error('Invalid CRM segment');
    ids.add(s.id); values.add(s.value);
  }
  return segments;
}
validateSegments(CRM_SEGMENTS);
