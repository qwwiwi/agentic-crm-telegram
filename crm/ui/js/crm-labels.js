// Shared CRM timeline and agent-action labels.
const kinds = { reply: 'Ждут ответа', followup_due: 'Пора напомнить', unlogged_outbound: 'Касание без записи',
  postpone_expired: 'Отсрочка истекла', blind_spot: 'Нет покрытия', promise_due: 'Обещание просрочено',
  next_action_due: 'Действие просрочено', evidence_mismatch: 'Свидетельство не совпало', status_drift: 'Статусы расходятся',
  note: 'Заметка', note_added: 'Заметка', status: 'Статус', status_changed: 'Статус изменён',
  lead_wrote_first: 'Человек написал сам', terms_sent: 'Условия отправлены', tg_linked: 'Telegram привязан', bot_start: 'Запустил бота', person_added: 'Карточка открыта',
  touch: 'Касание', contact: 'Касание', contact_reserved: 'Касание зарезервировано', contact_failed: 'Касание не удалось', contact_sent: 'Касание отправлено', contact_confirmed: 'Касание подтверждено',
  contact_inbound: 'Входящее касание', payment: 'Оплата', order: 'Заказ', promise: 'Обещание', next_action: 'Следующий шаг', tag: 'Тег' };
export const actionLabel = kind => Object.hasOwn(kinds, kind) ? kinds[kind] : kind;
