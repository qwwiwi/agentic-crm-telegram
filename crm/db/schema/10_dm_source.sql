-- What brought a person to the DM: the field dm_source of the card (api/app/crm_dm_source.py).
-- Safe to run again, as 09.

set client_min_messages = warning;

-- The texts your buttons put into the chat: t.me/<account>?text=<phrase>. Filled by hand.
create table if not exists public.crm_dm_phrases (
  phrase     text primary key check (char_length(btrim(phrase)) between 3 and 200),
  source     text not null check (source ~ '^[a-z0-9][a-z0-9_.-]{0,47}$'),
  created_at timestamptz not null default now()
);

-- An archive older than this column: without it the function below fails and dm_source stays empty.
alter table public.crm_dm_messages add column if not exists forwarded boolean;

-- The person's first message in the archive, the phrases, and the last touch before that message.
-- A forward is not the person's own words; a typed form and an opened card brought nobody.
-- The comparison is the caller's: lower() knows no Cyrillic in a database with the locale C.
CREATE OR REPLACE FUNCTION public.crm_dm_source_facts(p_tg_ids bigint[]) RETURNS jsonb
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select jsonb_build_object(
    'at', m.sent_at,
    'text', case when m.forwarded is not true then left(m.text, 400) end,
    'phrases', (select coalesce(jsonb_object_agg(p.phrase, p.source), '{}')
                  from public.crm_dm_phrases p),
    'touch', (select t.source from public.crm_acq_touches t
               where t.tg_id = any (p_tg_ids) and t.occurred_at <= m.sent_at
                 and t.kind not in ('form_signup', 'dm_contact')
               order by t.occurred_at desc, t.created_at desc, t.id limit 1))
    from public.crm_dm_messages m
   where m.chat_tg_id = any (p_tg_ids) and m.author = 'lead'
   order by m.sent_at, m.msg_id
   limit 1
$$;
