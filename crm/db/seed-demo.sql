-- Demo data: ten FICTIONAL people so that every screen, debt list and tool has
-- something to show. Names, ids (90000000NN), e-mails (*.example) and texts are
-- invented. Times are relative to now(). Safe to re-run: a second run changes
-- nothing. Never load it into a database with real clients.
--
--   Анна       wrote 3 h ago, nobody answered   -> reply debt
--   Борис      silent for 3 days after our reply -> follow-up debt
--   Вера       promised to pay yesterday          -> overdue promise
--   Глеб       paid; a question in the DM; accompaniment chat linked
--   Дина       declined (price)
--   Егор       invoice, first of two parts paid
--   Жанна      webinar registration by e-mail only
--   Захар      only pressed /start in the bot
--   Ирина      postponed until later
--   Кирилл     waitlist only
--
-- Materials they took (keys of content/content-map.example.json), for suggest_next:
--   Анна – the guide on replies; Борис – the table of leads; Глеб – everything but the
--   offer, and he bought; Вера – nothing, but her pain is known; Захар – nothing at all.

create function pg_temp.demo_id(p_n int) returns uuid language sql immutable as
$$ select ('00000000-0000-4000-8000-' || lpad(p_n::text, 12, '0'))::uuid $$;

-- ── source rows ─────────────────────────────────────────────────────────────
insert into public.crm_bot_users (tg_id, username, source, first_seen, last_seen) values
  (9000000001, 'demo_anna',  'reels',   now() - interval '6 days',  now() - interval '1 day'),
  (9000000008, 'demo_zahar', 'youtube', now() - interval '2 days',  now() - interval '2 days')
on conflict do nothing;

insert into public.crm_applications
  (id, name, email, telegram, role, business, task, experience, consent_at, source,
   tg_id, tg_username, tg_linked_at, created_at, dm_contacted_at, ai_temp, ai_note)
select pg_temp.demo_id(d.n), d.name, d.email, '@' || d.username, d.role, d.business, d.task,
       d.experience, now() - d.age, d.source, d.tg, d.username, now() - d.age, now() - d.age,
       now() - d.age + interval '2 hours', d.temp, d.note
  from (values
    (1, 'Анна Примерова',  'anna@demo.example',  'demo_anna',  9000000001, 'Владелец студии',
     'Студия керамики', 'Отвечать клиентам быстрее', 'Пробовала чат-бота', 'preorder',
     interval '5 days', 'hot', 'Спрашивает про формат и старт'),
    (2, 'Борис Тестов',    'boris@demo.example', 'demo_boris', 9000000002, 'Маркетолог',
     'Агентство на трёх человек', 'Собрать отчёты в одном месте', 'Нет опыта', 'preorder',
     interval '8 days', 'warm', null),
    (3, 'Вера Образцова',  'vera@demo.example',  'demo_vera',  9000000003, 'Эксперт',
     'Онлайн-курс по рисунку', 'Не терять заявки', 'Есть CRM в таблице', 'landing',
     interval '10 days', 'hot', 'Обещала оплатить'),
    (4, 'Глеб Макетов',    'gleb@demo.example',  'demo_gleb',  9000000004, 'Предприниматель',
     'Доставка цветов', 'Агент для заказов', 'Пользуется ИИ каждый день', 'landing',
     interval '30 days', null, null),
    (5, 'Дина Черновикова', 'dina@demo.example', 'demo_dina',  9000000005, 'Фрилансер',
     'Дизайн презентаций', 'Автоматизировать брифы', 'Нет опыта', 'preorder',
     interval '20 days', 'cold', null),
    (6, 'Егор Шаблонов',   'egor@demo.example',  'demo_egor',  9000000006, 'Директор',
     'Мастерская мебели', 'Учёт заявок', 'Пробовал с подрядчиком', 'landing',
     interval '14 days', 'warm', null),
    (9, 'Ирина Заглушкина', 'irina@demo.example', 'demo_irina', 9000000009, 'Продюсер',
     'Подкаст', 'Планировать выпуски', 'Нет опыта', 'preorder',
     interval '12 days', 'warm', null)
  ) as d(n, name, email, username, tg, role, business, task, experience, source, age, temp, note)
on conflict do nothing;

insert into public.crm_registrations (id, event, source, name, email, consent_at, created_at)
values (pg_temp.demo_id(107), 'demo-webinar', 'web', 'Жанна Пробная', 'zhanna@demo.example',
        now() - interval '4 days', now() - interval '4 days')
on conflict do nothing;

insert into public.crm_waitlist (id, name, email, telegram, goals, source, created_at)
values (pg_temp.demo_id(110), 'Кирилл Вымыслов', 'kirill@demo.example', '@demo_kirill',
        'Хочет разобраться с агентами', 'waiting', now() - interval '9 days')
on conflict do nothing;

insert into public.crm_acq_touches (source_ref, kind, source, tg_id, tg_username, name, occurred_at)
select 'demo:' || d.tg, 'bot_start', d.source, d.tg, d.username, d.name, now() - d.age
  from (values (9000000001, 'demo_anna',  'Анна',  'reels',   interval '6 days'),
               (9000000008, 'demo_zahar', 'Захар', 'youtube', interval '2 days'))
       as d(tg, username, name, source, age)
on conflict do nothing;

insert into public.crm_acq_touches (source_ref, kind, source, tg_id, tg_username, name, occurred_at)
select 'demo:gift:' || d.tg || ':' || d.material, 'gift_claim', d.material, d.tg, d.username, d.name, now() - d.age
  from (values (9000000001, 'demo_anna',  'Анна',  'replies-guide',   interval '5 days 20 hours'),
               (9000000002, 'demo_boris', 'Борис', 'leads-table',     interval '7 days'),
               (9000000004, 'demo_gleb',  'Глеб',  'start-checklist', interval '29 days'),
               (9000000004, 'demo_gleb',  'Глеб',  'leads-table',     interval '28 days 12 hours'),
               (9000000004, 'demo_gleb',  'Глеб',  'reports-video',   interval '28 days'),
               (9000000004, 'demo_gleb',  'Глеб',  'replies-guide',   interval '27 days 12 hours'),
               (9000000004, 'demo_gleb',  'Глеб',  'replies-video',   interval '27 days'),
               (9000000004, 'demo_gleb',  'Глеб',  'trial-lesson',    interval '26 days'))
       as d(tg, username, name, material, age)
on conflict do nothing;

-- ── orders ──────────────────────────────────────────────────────────────────
insert into public.crm_orders
  (id, tier, name, email, amount_minor, client_idempotency_key, bind_tg, application_id,
   status, provider, chosen_method, amount_paid_minor, created_at, paid_at)
values
  (pg_temp.demo_id(203), 'basic', 'Вера Образцова', 'vera@demo.example', 111100, 'demo-order-3',
   9000000003, pg_temp.demo_id(3), 'created', null, null, 0, now() - interval '3 days', null),
  (pg_temp.demo_id(204), 'group', 'Глеб Макетов', 'gleb@demo.example', 222200, 'demo-order-4',
   9000000004, pg_temp.demo_id(4), 'paid', 'demo', 'card', 222200,
   now() - interval '25 days', now() - interval '25 days'),
  (pg_temp.demo_id(206), 'group', 'Егор Шаблонов', 'egor@demo.example', 222200, 'demo-order-6',
   9000000006, pg_temp.demo_id(6), 'payment_pending', 'invoice_manual', 'invoice', 0,
   now() - interval '7 days', null)
on conflict do nothing;

-- Money of a manual invoice goes only through the ledger function.
do $x$ begin perform public.crm_record_order_payment(pg_temp.demo_id(206), 111100, now() - interval '6 days',
                                       'Первая часть (демо)', 900000001, 'demo-payment-6-1'); end $x$;

-- ── the DM archive (author: lead = the person, founder = our side) ──────────
insert into public.crm_dm_messages (chat_tg_id, msg_id, author, text, sent_at)
select d.tg, d.msg, d.author, d.body, now() - d.age
  from (values
    (9000000001, 11, 'lead',    'Здравствуйте! Оставила заявку, расскажите про формат.', interval '4 days'),
    (9000000001, 12, 'founder', 'Анна, добрый день! Это встречи в группе и общий чат. Чем занимаетесь?', interval '3 days 20 hours'),
    (9000000001, 13, 'lead',    'У меня студия керамики. Когда старт и сколько это стоит?', interval '3 hours'),
    (9000000002, 21, 'lead',    'Добрый день, хочу собрать отчёты в одном месте. Поможете?', interval '4 days'),
    (9000000002, 22, 'founder', 'Борис, да, это как раз наш случай. Сколько источников данных сейчас?', interval '3 days 2 hours'),
    (9000000003, 31, 'lead',    'Беру базовый тариф. Оплачу до конца недели.', interval '3 days'),
    (9000000003, 32, 'founder', 'Отлично, Вера, место за вами.', interval '2 days 23 hours'),
    (9000000004, 41, 'founder', 'Глеб, добро пожаловать! Доступ открыт.', interval '24 days'),
    (9000000004, 42, 'lead',    'Спасибо! А где найти запись встречи?', interval '20 hours'),
    (9000000005, 51, 'founder', 'Дина, добрый день! Удалось посмотреть программу?', interval '18 days'),
    (9000000005, 52, 'lead',    'Посмотрела, сейчас дорого для меня. Спасибо!', interval '17 days'),
    (9000000006, 61, 'lead',    'Первую часть счёта оплатили, вторую в следующем месяце.', interval '6 days'),
    (9000000006, 62, 'founder', 'Егор, деньги вижу, спасибо!', interval '5 days 22 hours'),
    (9000000009, 91, 'lead',    'Интересно, но вернусь к этому через месяц.', interval '10 days'),
    (9000000009, 92, 'founder', 'Ирина, хорошо, напомню о себе.', interval '9 days 22 hours')
  ) as d(tg, msg, author, body, age)
on conflict do nothing;

insert into public.crm_dm_chat_status (tg_id, status, covered_through)
select tg_id, 'covered', now() from public.crm_applications where tg_id between 9000000001 and 9000000009
on conflict do nothing;

update public.crm_applications a
   set last_lead_msg_at = m.lead_at, last_founder_msg_at = m.founder_at, last_dm_at = m.last_at,
       last_sender = case when m.founder_at is null or m.lead_at > m.founder_at
                          then 'lead' else 'founder' end
  from (select chat_tg_id, max(sent_at) filter (where author = 'lead') as lead_at,
               max(sent_at) filter (where author = 'founder') as founder_at,
               max(sent_at) as last_at
          from public.crm_dm_messages group by chat_tg_id) m
 where a.tg_id = m.chat_tg_id and a.tg_id between 9000000001 and 9000000009
   and a.last_dm_at is null;

-- The DM archive counts as evidence of our own messages from this moment on.
update public.crm_policy set reconcile_since = least(reconcile_since, now() - interval '60 days');

insert into public.crm_lead_tags (tg_id, kind, tag, origin, set_by) values
  (9000000001, 'pain',   'долго отвечаю клиентам', 'manual', 'demo-agent'),
  (9000000001, 'source', 'reels',                  'manual', 'demo-agent'),
  (9000000003, 'stage',  'ждём оплату',            'manual', 'demo-agent'),
  (9000000003, 'pain',   'теряю заявки',           'manual', 'demo-agent'),
  (9000000008, 'source', 'youtube',                'manual', 'demo-agent')
on conflict do nothing;

-- ── people: one person per human out of all the rows above ──────────────────
do $x$ begin perform public.crm_link_batch(1000, true); end $x$;

-- ── the CRM layer, written through the same functions the API calls ─────────
create function pg_temp.demo_person(p_tg bigint) returns uuid language sql as
$$ select public.crm_person_root(person_id) from public.crm_person_links
    where source_table = 'crm_applications'
      and source_id = (select id::text from public.crm_applications where tg_id = p_tg) $$;

create function pg_temp.demo_ctx(p_key text) returns jsonb language sql immutable as
$$ select jsonb_build_object('actor', 'demo-agent', 'actor_kind', 'agent', 'key_name', 'demo-agent',
     'idem_key', 'demo-' || p_key, 'route', 'demo', 'request_id', 'demo-' || p_key,
     'body_sha256', repeat('0', 64), 'founder_tg', 900000001) $$;

create function pg_temp.demo_founder(p_key text) returns jsonb language sql immutable as
$$ select pg_temp.demo_ctx(p_key) || jsonb_build_object('actor', 'demo-owner', 'key_name', 'demo-owner',
     'actor_kind', 'founder', 'actor_tg', 900000001) $$;

create function pg_temp.demo_check(p_what text, p_answer jsonb) returns void language plpgsql as
$$ begin
  if p_answer ? 'error' then raise exception 'demo seed: % refused: %', p_what, p_answer; end if;
end $$;

insert into public.crm_agents (name, owner, host, purpose, created_by) values
  ('demo-agent',   'owner', 'demo-host', 'Отвечает в личке по скиллу sales-dm', 'demo-owner'),
  ('demo-watcher', 'owner', 'demo-host', 'Следит за личкой и пишет в архив',    'demo-owner')
on conflict do nothing;

insert into public.crm_agent_assignments (agent_id, skills, rules, skill_version, set_by)
select a.id, '[{"name":"sales-dm","version":"1.0.0"}]'::jsonb, '[{"ref":"rules/tone.md"}]'::jsonb,
       'sales-dm@1.0.0', 'demo-owner'
  from public.crm_agents a
 where a.name = 'demo-agent'
   and not exists (select 1 from public.crm_agent_assignments s where s.agent_id = a.id);

do $x$ begin perform pg_temp.demo_check('note', public.crm_add_note(pg_temp.demo_person(9000000001),
  '{"body":"Студия керамики, хочет быстрее отвечать клиентам. Бюджет не называла.","kind":"summary"}',
  pg_temp.demo_ctx('note-1'))); end $x$;
do $x$ begin perform pg_temp.demo_check('promise', public.crm_add_promise(pg_temp.demo_person(9000000003),
  jsonb_build_object('kind', 'pay', 'due_date', (now() - interval '1 day')::date,
                     'amount_minor', 111100, 'currency', 'RUB', 'order_id', pg_temp.demo_id(203),
                     'evidence_msg', '{"chat_tg_id":9000000003,"msg_id":31}'::jsonb),
  pg_temp.demo_ctx('promise-3'))); end $x$;
do $x$ begin perform pg_temp.demo_check('next action', public.crm_set_next_action(pg_temp.demo_person(9000000003),
  jsonb_build_object('kind', 'check_payment', 'text', 'Проверить оплату базового тарифа',
                     'due_at', now() + interval '1 hour'), pg_temp.demo_ctx('next-3'))); end $x$;
do $x$ begin perform pg_temp.demo_check('next action', public.crm_set_next_action(pg_temp.demo_person(9000000006),
  jsonb_build_object('kind', 'check_payment', 'text', 'Вторая часть счёта',
                     'due_at', now() + interval '20 days'), pg_temp.demo_ctx('next-6'))); end $x$;
do $x$ begin perform pg_temp.demo_check('chat', public.crm_set_accompaniment_chat(pg_temp.demo_person(9000000004),
  '{"chat_id":-1009000000004,"title":"Глеб: сопровождение (демо)","role":"owner"}',
  pg_temp.demo_founder('chat-4'))); end $x$;
do $x$ begin perform pg_temp.demo_check('status', public.crm_set_status(pg_temp.demo_person(9000000005),
  pg_temp.demo_id(5), '{"status":"declined","reason":"price","note":"Сейчас дорого"}',
  pg_temp.demo_ctx('status-5'))); end $x$;
do $x$ begin perform pg_temp.demo_check('status', public.crm_set_status(pg_temp.demo_person(9000000009),
  pg_temp.demo_id(9), jsonb_build_object('status', 'postponed', 'reason', 'not_now',
    'until', (now() + interval '30 days')::date), pg_temp.demo_ctx('status-9'))); end $x$;
