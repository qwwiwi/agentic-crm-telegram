-- The card of a person who only wrote in the DM: POST /crm/v1/persons:from-dm.
-- Safe to run again: install.sh applies this file to an installed database too, so an update
-- of the repository reaches it. Needs 01–08.

set client_min_messages = warning;
set check_function_bodies = false;

alter table public.crm_acq_touches drop constraint if exists crm_acq_touches_kind_check;
alter table public.crm_acq_touches add constraint crm_acq_touches_kind_check check (
  kind in ('bot_start', 'gift_claim', 'order_bind', 'form_signup', 'dm_contact')
  and (kind <> 'dm_contact' or tg_id is not null));

alter table public.crm_events drop constraint if exists crm_events_kind_check;
alter table public.crm_events add constraint crm_events_kind_check check (kind in (
  'status_changed', 'note_added', 'tag_added', 'tag_removed', 'next_action_set',
  'next_action_done', 'promise_added', 'promise_resolved', 'contact_reserved', 'contact_sent',
  'contact_failed', 'contact_confirmed', 'contact_inbound', 'temperature_set', 'backfilled',
  'primary_contact_set', 'unlogged_outbound', 'evidence_mismatch', 'payment_link_issued',
  'payment_received', 'payment_adjusted', 'promise_moved', 'accompaniment_chat_set',
  'accompaniment_chat_removed', 'person_added'));

CREATE OR REPLACE FUNCTION public.crm_source_rows() RETURNS TABLE(source_table text, source_id text, prio integer, tg bigint, tg_col text, tg_assurance text, tg_evidence text, email text, email_col text, email_assurance text, email_evidence text, application_id uuid, anchor_tg bigint, activity_at timestamp with time zone)
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  with app as (
    select a.id, a.tg_id, a.created_at, a.tg_linked_at,
           public.crm_norm_email(a.email) as m
      from public.crm_applications a
  )
  select 'crm_bot_users', b.tg_id::text, 1,
         b.tg_id, 'tg_id', 'verified', 'bot_start',
         null, null, null, null, null::uuid, b.tg_id, b.created_at
    from public.crm_bot_users b
  union all
  select 'crm_applications', a.id::text, 2,
         a.tg_id, 'tg_id', case when a.tg_id is not null then 'verified' end,
         case when a.tg_id is null then null
              when exists (select 1 from public.crm_application_tg_binds j
                            where j.application_id = a.id and j.tg_id = a.tg_id
                              and j.outcome = 'bound') then 'bind_journal'
              else 'tg_linked_at' end,
         a.m, 'email', case when a.m is not null then 'own' end,
         case when a.m is not null then 'form' end,
         null::uuid, a.tg_id, greatest(a.created_at, coalesce(a.tg_linked_at, a.created_at))
    from app a
  union all
  select 'crm_registrations', r.id::text, 3,
         r.tg_id, 'tg_id', case when r.tg_id is not null then 'verified' end,
         case when r.tg_id is null then null
              when r.source = 'tg' then 'bot_register' else 'tg_linked_at' end,
         e.m, 'email', case when e.m is not null then 'own' end,
         case when e.m is not null then 'form' end,
         null::uuid, r.tg_id, greatest(r.created_at, coalesce(r.tg_linked_at, r.created_at))
    from public.crm_registrations r
    cross join lateral (select case when r.source = 'web'
                                    then public.crm_norm_email(r.email) end as m) e
  union all
  select 'crm_dm_messages', d.chat_tg_id::text, 4,
         d.chat_tg_id, 'chat_tg_id', 'verified', 'dm_chat',
         null, null, null, null, null::uuid, d.chat_tg_id, max(d.created_at)
    from public.crm_dm_messages d
   group by d.chat_tg_id
  union all
  select 'crm_gifts', g.id::text, 5,
         g.tg_id, 'tg_id', case when g.tg_id is not null then 'founder' end,
         case when g.tg_id is not null then 'founder_gift' end,
         e.m, 'email', case when e.m is not null then 'founder' end,
         case when e.m is not null then 'founder_gift' end,
         null::uuid, g.tg_id, g.created_at
    from public.crm_gifts g
    cross join lateral (select public.crm_norm_email(g.email) as m) e
   where g.revoked_at is null
  union all
  select 'crm_waitlist', w.id::text, 6,
         null, null, null, null,
         e.m, 'email', case when e.m is not null then 'own' end,
         case when e.m is not null then 'form' end,
         null::uuid, null::bigint, w.created_at
    from public.crm_waitlist w
    cross join lateral (select public.crm_norm_email(w.email) as m) e
  union all
  -- Order e-mail rule, for the order's own tg. 'own' needs affirmative evidence: (a) the order's application is
  -- that tg's (or the order has no tg) and carries the same e-mail; or (b) the
  -- order is bound to a tg, the application (if any) is that tg's, and the
  -- e-mail is on one of the tg's applications / active member rows.
  -- Otherwise 'payer' (a forwarded link binds a friend to the payer's order).
  select 'crm_orders', o.id::text, 7,
         o.bind_tg, 'bind_tg', case when o.bind_tg is not null then 'verified' end,
         case when o.bind_tg is not null then 'order_bind' end,
         e.m, 'email',
         case when e.m is null then null when own.ok then 'own' else 'payer' end,
         case when e.m is null then null when own.ok then 'order_own' else 'order_payer' end,
         o.application_id, coalesce(o.bind_tg, oa.tg_id), greatest(o.created_at, o.updated_at)
    from public.crm_orders o
    left join app oa on oa.id = o.application_id
    cross join lateral (select public.crm_norm_email(o.email) as m) e
    cross join lateral (
      select (oa.m is not null and oa.m = e.m
              and (o.bind_tg is null or oa.tg_id = o.bind_tg))
          or (o.bind_tg is not null
              and (o.application_id is null or oa.tg_id = o.bind_tg)
              and (exists (select 1 from app x where x.tg_id = o.bind_tg and x.m = e.m)
                   or exists (select 1 from public.crm_order_members mm
                               where mm.tg_id = o.bind_tg and mm.removed_at is null
                                 and public.crm_norm_email(mm.email) = e.m))) as ok
    ) own
  union all
  select 'crm_order_members', m.id::text, 8,
         m.tg_id, 'tg_id', case when m.tg_id is not null then 'founder' end,
         case when m.tg_id is not null then 'founder_added' end,
         e.m, 'email', case when e.m is not null then 'founder' end,
         case when e.m is not null then 'founder_added' end,
         m.application_id, coalesce(m.tg_id, ma.tg_id), m.created_at
    from public.crm_order_members m
    left join app ma on ma.id = m.application_id
    cross join lateral (select public.crm_norm_email(m.email) as m) e
   where m.removed_at is null
  union all
  -- a tg that a tagging job (or the founder)
  -- tagged is a person too, even with no other source row: observation
  -- evidence 'tag_tg', rule row_tg; one row per tg id. Assurance 'founder': a
  -- tag proves nothing about who uses the account, so a tag-only tg's owner
  -- has basis founder_tg and any verified source row upgrades it.
  select 'crm_lead_tags', t.tg_id::text, 9,
         t.tg_id, 'tg_id', 'founder', 'tag_tg',
         null, null, null, null, null::uuid, t.tg_id, max(t.created_at)
    from public.crm_lead_tags t
   group by t.tg_id
  union all
  -- an acquisition touch (a bot start, a
  -- gift / bind, a form signup), one row per touch.
  --   tg: one a bot saw (bot_start, gift, bind) is 'verified' (rule row_tg). One
  --     TYPED into a signup form is 'weak' and observed only when a bot
  --     already saw that id: a bot touch of it or the CRM bot's first sight
  --     (crm_bot_users.first_seen) at or before the signup, or a verified /
  --     manual owner since before the signup arrived. It then joins that person
  --     (row_tg finds the owner; a 'weak' basis never upgrades it). If the pass
  --     reaches the signup before the bot row of the same id, the signup creates
  --     the owner (founder_tg) and the bot row upgrades it to verified_tg: one
  --     person either way. An id no bot saw by then is not observed: a mistyped
  --     id never creates an owner nor pulls the signup onto a later starter.
  --     dm_contact (a card opened by crm_person_from_dm) is an agent's word about a
  --     chat: 'founder', and it proves no id typed into a form.
  --   e-mail: never joins people. A form e-mail is unverified ('weak'), a bind
  --     e-mail is the order's ('payer'): observed for the card, and a typed
  --     address of somebody else never puts the touch on that person's card.
  select 'crm_acq_touches', t.id::text, 10,
         g.tg, 'tg_id',
         case when g.tg is null then null
              when t.kind = 'form_signup' then 'weak'
              when t.kind = 'dm_contact' then 'founder' else 'verified' end,
         case when g.tg is null then null
              when t.kind = 'form_signup' then 'acq_form_tg' else 'acq_' || t.kind end,
         e.m, 'email',
         case when e.m is null then null
              when t.kind = 'order_bind' then 'payer' else 'weak' end,
         case when e.m is null then null
              when t.kind = 'order_bind' then 'acq_bind' else 'acq_form' end,
         null::uuid, g.tg, t.created_at
    from public.crm_acq_touches t
    cross join lateral (
      select case
               when t.kind <> 'form_signup' then t.tg_id
               when t.tg_id is null then null
               when exists (select 1 from public.crm_acq_touches b
                             where b.tg_id = t.tg_id and b.kind not in ('form_signup', 'dm_contact')
                               and b.occurred_at <= t.occurred_at)
                 or exists (select 1 from public.crm_bot_users u
                             where u.tg_id = t.tg_id and u.first_seen <= t.occurred_at)
                 or exists (select 1 from public.crm_person_owners o
                             where o.kind = 'tg_id' and o.value = t.tg_id::text
                               and o.basis in ('verified_tg', 'manual')
                               and o.since <= t.created_at)
                 then t.tg_id
             end as tg) g
    cross join lateral (select public.crm_norm_email(t.email) as m) e
$$;

-- The person behind a private chat: known – the same person and not a single row written;
-- unknown – one dm_contact touch, linked at once by the people layer's own function.
-- The card permits no message: that is crm_reserve_contact. The caller is the only witness
-- of the message (the archive drops the chats of strangers), see docs/SECURITY.md, F1.
CREATE OR REPLACE FUNCTION public.crm_person_from_dm(p_req jsonb, p_ctx jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_tg     bigint := (p_req ->> 'tg_id')::bigint;
  v_hit    jsonb;
  v_people uuid[];
  v_touch  uuid;
  v_person uuid;
  v_same   jsonb := '[]'::jsonb;
begin
  v_hit := public.crm_idem_get(p_ctx);
  if v_hit is not null then
    return v_hit;
  end if;
  begin
    perform public.crm_mutex_wait();
  exception when lock_not_available then
    return public.crm_refusal(503, 'CRM_UNAVAILABLE',
                              'the people layer is busy, retry the whole call', null);
  end;

  -- The owner of the id, and every card a row with this id was pinned to by hand.
  select coalesce(array_agg(distinct x.id order by x.id), '{}') into v_people
    from (select public.crm_person_root(o.person_id) as id
            from public.crm_person_owners o
           where o.kind = 'tg_id' and o.value = v_tg::text
          union all
          select public.crm_person_root(l.person_id)
            from public.crm_person_identities i
            join public.crm_person_links l
              on l.source_table = i.source_table and l.source_id = i.source_id
           where i.kind = 'tg_id' and i.value = v_tg::text and i.retracted_at is null
             and l.pinned) x
   where x.id is not null;
  if cardinality(v_people) > 1 then
    return public.crm_refusal(409, 'PERSON_CONFLICT',
                              'several cards carry this Telegram id: the owner merges them',
                              jsonb_build_object('person_ids', to_jsonb(v_people)));
  end if;
  if cardinality(v_people) = 1 then
    return public.crm_idem_put(p_ctx, jsonb_build_object('http', 200, 'body', jsonb_build_object(
      'person_id', v_people[1], 'created', false, 'warnings', v_same)));
  end if;
  if not coalesce((select c.enabled from public.crm_linker_config c where c.id), false) then
    return public.crm_refusal(503, 'CRM_UNAVAILABLE',
                              'the people linker is switched off, retry later', null);
  end if;

  insert into public.crm_acq_touches as t (source_ref, kind, source, tg_id, name, occurred_at)
  values ('dm_contact:' || v_tg, 'dm_contact', 'dm', v_tg, p_req ->> 'name',
          (p_req ->> 'sent_at')::timestamptz)
  on conflict (source_ref) do update set source = t.source  -- returns the kept row
  returning t.id into v_touch;
  -- The same arguments as the row of crm_source_rows(): the next pass changes nothing.
  perform public.crm_link_row('crm_acq_touches', v_touch::text, v_tg, 'tg_id', 'founder',
                              'acq_dm_contact', null, null, null, null, null, false);
  select public.crm_person_root(l.person_id) into v_person
    from public.crm_person_links l
   where l.source_table = 'crm_acq_touches' and l.source_id = v_touch::text;
  perform public.crm_event(v_person, 'person_added', p_ctx, jsonb_build_object('source', 'dm'),
                           null, v_tg, (p_req ->> 'msg_id')::bigint);
  if jsonb_array_length(coalesce(p_req -> 'same_name', '[]'::jsonb)) > 0 then
    v_same := jsonb_build_array(jsonb_build_object('code', 'POSSIBLE_DUPLICATE',
                                                   'person_ids', p_req -> 'same_name'));
  end if;
  return public.crm_idem_put(p_ctx, jsonb_build_object('http', 201, 'body', jsonb_build_object(
    'person_id', v_person, 'created', true, 'warnings', v_same)));
end
$$;
