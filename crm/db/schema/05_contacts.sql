-- Functions: contact permits (reserve / finish), turns, windows, reconciliation, debts.
-- Schema dump (pg_dump --schema-only). Plain PostgreSQL 16+.
set client_encoding = 'UTF8';
set standard_conforming_strings = on;
set check_function_bodies = false;
set client_min_messages = warning;

CREATE FUNCTION public.crm_acked(p_chat bigint, p_msg bigint, p_at timestamp with time zone) RETURNS boolean
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select coalesce(bool_and(not v.needs_reply), false)
    from public.crm_reply_verdicts v
   where v.tg_id = p_chat
     and (v.inbound_msg_id = p_msg
          or (v.inbound_msg_id is null and v.inbound_at = p_at
              and (select count(*) from public.crm_dm_messages d
                    where d.chat_tg_id = p_chat and d.author = 'lead'
                      and d.sent_at = p_at) = 1));
$$;

CREATE FUNCTION public.crm_contact_event(p_person uuid, p_kind text, p_ctx jsonb, p_payload jsonb, p_channel text, p_sha text, p_chat bigint, p_msg bigint, p_at timestamp with time zone, p_source_key text DEFAULT NULL::text) RETURNS bigint
    LANGUAGE sql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  insert into public.crm_events (person_id, kind, actor, actor_kind, payload, channel,
                                     text_sha256, ref_chat_tg_id, ref_msg_id, idempotency_key,
                                     request_id, source_key, created_at)
  values (p_person, p_kind, left(coalesce(p_ctx->>'actor', 'system'), 80),
          coalesce(p_ctx->>'actor_kind', 'system'),
          jsonb_strip_nulls(coalesce(p_payload, '{}'::jsonb)), p_channel, p_sha, p_chat, p_msg,
          nullif(p_ctx->>'idem_key', ''), nullif(p_ctx->>'request_id', ''), p_source_key,
          coalesce(p_at, now()))
  on conflict (source_key) do nothing
  returning id;
$$;

CREATE FUNCTION public.crm_contact_mode(p_req jsonb, p_ctx jsonb) RETURNS text
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select case when p_req->>'mode' = 'soft' and nullif(p_ctx->>'key_name', '') is not null
                   and public.crm_agent_of(p_ctx->>'key_name') is null
              then 'soft' else 'strict' end;
$$;

CREATE FUNCTION public.crm_debt_projections(p_now timestamp with time zone, p_today date, p_kinds jsonb DEFAULT NULL::jsonb) RETURNS jsonb
    LANGUAGE plpgsql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    SET jit TO 'off'
    AS $$
declare
  v_out jsonb := '{}'::jsonb;
  v_arr jsonb;
begin
  if p_now is null or p_today is null then
    raise exception 'crm_debt_projections: bad arguments' using errcode = '22023';
  end if;

  if p_kinds is null or p_kinds ? 'promise_due' then
    select coalesce(jsonb_agg(jsonb_build_object(
             'id', p.id, 'person_id', public.crm_person_root(p.person_id), 'kind', p.kind,
             'due_date', p.due_date, 'amount_minor', p.amount_minor, 'currency', p.currency)
             order by p.due_date, p.id), '[]'::jsonb)
      into v_arr
      from public.crm_promises p
     where p.state = 'open' and p.due_date is not null and p.due_date <= p_today;
    v_out := v_out || jsonb_build_object('promise_due', v_arr);
  end if;

  if p_kinds is null or p_kinds ? 'next_action_due' then
    select coalesce(jsonb_agg(jsonb_build_object(
             'id', a.id, 'person_id', public.crm_person_root(a.person_id), 'kind', a.kind,
             'text', a.text, 'due_at', a.due_at)
             order by a.due_at, a.id), '[]'::jsonb)
      into v_arr
      from public.crm_next_actions a
     where a.state = 'open' and a.due_at <= p_now;
    v_out := v_out || jsonb_build_object('next_action_due', v_arr);
  end if;

  if p_kinds is null or p_kinds ? 'evidence_mismatch' then
    select coalesce(jsonb_agg(jsonb_build_object(
             'contact_event_id', p.reserved_event_id,
             'person_id', public.crm_person_root(p.person_id),
             'chat_tg_id', p.evidence_chat_tg_id, 'msg_id', p.evidence_msg_id,
             'key', p.key_name, 'checked_at', p.evidence_checked_at)
             order by p.evidence_checked_at, p.reserved_event_id), '[]'::jsonb)
      into v_arr
      from public.crm_contact_permits p
     where p.evidence_checked_at is not null and p.evidence_found is false
       and p.evidence_msg_id is not null and p.reserved_event_id is not null
       and not exists (select 1 from public.crm_dm_messages d
                        where d.chat_tg_id = p.evidence_chat_tg_id
                          and d.msg_id = p.evidence_msg_id and d.author = 'lead');
    v_out := v_out || jsonb_build_object('evidence_mismatch', v_arr);
  end if;

  if p_kinds is null or p_kinds ? 'status_drift' then
    -- One set-based query over every person with a CRM row (no per-person helper
    -- call): the same root / closure / current state / primary application as
    -- crm_person_root, crm_closure, crm_current and
    -- crm_primary_application, joined once.
    with recursive roots as (
      select distinct case when p.merged_into is null then p.id
                           else public.crm_person_root(p.id) end as root
        from public.crm_state s
        join public.crm_people p on p.id = s.person_id
    ), clo (root, id, depth) as (
      select r.root, r.root, 0 from roots r where r.root is not null
      union
      select c.root, p.id, c.depth + 1
        from clo c join public.crm_people p on p.merged_into = c.id
       where c.depth < 32
    ), ids as (
      select c.root, array_agg(distinct c.id) as ids from clo c group by c.root
    ), cur as (
      select distinct on (c.root) c.root, s.status, s.status_at
        from clo c join public.crm_state s on s.person_id = c.id
       order by c.root, (s.person_id = c.root) desc, s.updated_at desc
    ), apps as (
      select c.root, a.id, a.created_at, a.lead_status,
             case when a.lead_status is null then a.lead_status_reopened_at
                  else a.lead_status_at end as stamp,
             (oc.id is not null) as owned
        from clo c
        join public.crm_person_links l
          on l.person_id = c.id and l.source_table = 'crm_applications'
        join public.crm_applications a on a.id = l.source_id::uuid
        left join (public.crm_person_owners o join clo oc on oc.id = o.person_id)
          on o.kind = 'tg_id' and o.value = a.tg_id::text and oc.root = c.root
    ), prim as (
      select distinct on (x.root) x.*
        from apps x
       order by x.root, x.owned desc, x.created_at desc, x.id desc
    )
    select coalesce(jsonb_agg(jsonb_build_object(
             'person_id', c.root, 'state', coalesce(c.status, 'open'),
             'legacy', coalesce(a.lead_status, 'open'), 'application_id', a.id)
             order by c.root), '[]'::jsonb)
      into v_arr
      from cur c
      join prim a on a.root = c.root
      left join public.crm_application_status_provenance pv on pv.application_id = a.id
      join ids i on i.root = c.root
     where coalesce(c.status, 'open') is distinct from coalesce(a.lead_status, 'open')
       and not (
         -- the state's own write went to another application (its mirror)
         exists (select 1
                   from public.crm_person_links l
                   join public.crm_applications x on x.id = l.source_id::uuid
                  where l.person_id = any (i.ids) and l.source_table = 'crm_applications'
                    and x.id <> a.id
                    and coalesce(x.lead_status, 'open') = coalesce(c.status, 'open')
                    and coalesce(case when x.lead_status is null then x.lead_status_reopened_at
                                      else x.lead_status_at end, '-infinity'::timestamptz)
                        >= coalesce(c.status_at, '-infinity'::timestamptz))
         -- and the primary one was not written since. The recorder knows
         -- (its last write was a status RPC's, not anyone else's); an application
         -- the recorder has not seen written falls back on the stamps.
         and (case when pv.application_id is not null then pv.origin = 'rpc'
                   else coalesce(a.stamp < c.status_at, false)
                        or (a.stamp is null
                            and not exists (select 1 from public.crm_events e
                                             where e.person_id = any (i.ids)
                                               and e.kind in ('status_changed', 'backfilled')
                                               and e.payload->>'application_id' = a.id::text))
              end));
    v_out := v_out || jsonb_build_object('status_drift', v_arr);
  end if;

  return v_out;
end
$$;

CREATE FUNCTION public.crm_dm_kind(p_text text, p_media_kind text) RETURNS text
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select case
    when translate(substring(left(coalesce(p_text, ''), 120)
                             from '^\s*\[([^]\d:\s]+(?:\s[^]\d:\s]+)*)\s*(?:\d{1,3}:\d{2})?\]'),
                   'ГОЛСВЕ', 'голсве') = 'голосовое' then 'voice'
    when substring(left(coalesce(p_text, ''), 120)
                   from '^\s*\[([^]\d:\s]+(?:\s[^]\d:\s]+)*)\s*(?:\d{1,3}:\d{2})?\]') is not null
         or p_media_kind is not null then 'other'
  end;
$$;

CREATE FUNCTION public.crm_finish_contact(p_event bigint, p_req jsonb, p_ctx jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_ctx jsonb := p_ctx;
  v_p    public.crm_contact_permits;
  v_root uuid;
  v_why  text;
begin
  if v_ctx ? 'founder_scope'
     and (nullif(v_ctx->>'key_name', '') is null
          or public.crm_agent_of(v_ctx->>'key_name') is not null) then
    v_ctx := v_ctx || jsonb_build_object('founder_scope', false);
  end if;
  -- a permit with declared media – part 2 (the higher of two ids) is
  -- only that media, within 2 minutes of part 1, judged on the archive's
  -- stored rows (not archived yet: not judged – the reconciliation re-judges
  -- the pair when either part arrives; the caller's msg_media is not read).
  if p_req->>'state' = 'sent' and jsonb_typeof(p_req->'msg_ids') = 'array'
     and jsonb_array_length(p_req->'msg_ids') = 2 then
    select * into v_p from public.crm_contact_permits where reserved_event_id = p_event;
    if found and v_p.media is not null
       and (v_p.key_name = v_ctx->>'key_name'
            or coalesce((v_ctx->>'founder_scope')::boolean, false)) then
      v_root := public.crm_person_root(v_p.person_id);
      perform public.crm_lock(v_root);
      select * into v_p from public.crm_contact_permits where id = v_p.id;
      if v_p.state in ('reserved', 'expired') then
        v_why := public.crm_media_part_refusal(
          v_p.media, (p_req->>'chat_tg_id')::bigint,
          (select min(x::bigint) from jsonb_array_elements_text(p_req->'msg_ids') x),
          (select max(x::bigint) from jsonb_array_elements_text(p_req->'msg_ids') x));
        if v_why is not null then
          return public.crm_refusal(422, 'VALIDATION_ERROR',
                                        'msg_ids: part 2 is not the declared media of this turn',
                                        jsonb_build_object('field', 'msg_ids', 'reason', v_why));
        end if;
      end if;
    end if;
  end if;
  -- a 3-part permit – part 3 (the highest id) is plain text, within 2
  -- minutes of part 1, judged on the archive's stored rows (not archived yet:
  -- not judged; the reconciliation claims only a plain text as part 3).
  if p_req->>'state' = 'sent' and jsonb_typeof(p_req->'msg_ids') = 'array'
     and jsonb_array_length(p_req->'msg_ids') = 3 then
    select * into v_p from public.crm_contact_permits where reserved_event_id = p_event;
    if found and v_p.parts = 3
       and (v_p.key_name = v_ctx->>'key_name'
            or coalesce((v_ctx->>'founder_scope')::boolean, false)) then
      v_root := public.crm_person_root(v_p.person_id);
      perform public.crm_lock(v_root);
      select * into v_p from public.crm_contact_permits where id = v_p.id;
      if v_p.state in ('reserved', 'expired') then
        v_why := public.crm_part3_refusal(
          (p_req->>'chat_tg_id')::bigint,
          (select min(x::bigint) from jsonb_array_elements_text(p_req->'msg_ids') x),
          (select max(x::bigint) from jsonb_array_elements_text(p_req->'msg_ids') x));
        if v_why is not null then
          return public.crm_refusal(422, 'VALIDATION_ERROR',
                                        'msg_ids: part 3 is a plain text within 2 minutes',
                                        jsonb_build_object('field', 'msg_ids', 'reason', v_why));
        end if;
      end if;
    end if;
  end if;
  return public.crm_finish_contact_core(p_event, p_req, v_ctx);
end
$$;

CREATE FUNCTION public.crm_finish_contact_core(p_event bigint, p_req jsonb, p_ctx jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_hit    jsonb;
  v_state  text := p_req->>'state';
  v_chat   bigint := (p_req->>'chat_tg_id')::bigint;
  v_msgs   bigint[];
  v_now    timestamptz := coalesce((p_ctx->>'now')::timestamptz, now());
  v_p      public.crm_contact_permits;
  v_root   uuid;
  v_ids    uuid[];
  v_event  bigint;
  v_conf   bigint;
  v_sent   timestamptz;
  v_archived boolean := false;
begin
  if v_state is null or v_state not in ('sent', 'failed') then
    raise exception 'crm_finish_contact: bad arguments' using errcode = '22023';
  end if;
  select coalesce(array_agg(distinct x::bigint), '{}') into v_msgs
    from jsonb_array_elements_text(case when jsonb_typeof(p_req->'msg_ids') = 'array'
                                        then p_req->'msg_ids' else '[]'::jsonb end) x;
  v_hit := public.crm_idem_get(p_ctx);
  if v_hit is not null then
    return v_hit;
  end if;
  select * into v_p from public.crm_contact_permits where reserved_event_id = p_event;
  if not found then
    return public.crm_refusal(404, 'CONTACT_EVENT_NOT_FOUND', 'contact event not found', null);
  end if;
  -- Another key's reservation is not this key's to finish (crm:founder may).
  if v_p.key_name is distinct from p_ctx->>'key_name'
     and not coalesce((p_ctx->>'founder_scope')::boolean, false) then
    return public.crm_refusal(404, 'CONTACT_EVENT_NOT_FOUND', 'contact event not found', null);
  end if;
  v_root := public.crm_person_root(v_p.person_id);
  perform public.crm_lock(v_root);
  select * into v_p from public.crm_contact_permits where id = v_p.id;
  v_ids := public.crm_closure(v_root);
  if v_p.state = v_state or (v_state = 'sent' and v_p.state = 'confirmed') then
    return public.crm_idem_put(p_ctx, jsonb_build_object('http', 200, 'body',
      public.crm_permit_json(v_p) || jsonb_build_object('changed', false)));
  end if;
  if v_p.state not in ('reserved', 'expired') then
    return public.crm_refusal(409, 'CONTACT_EVENT_CLOSED', 'the contact event is finished',
                                  jsonb_build_object('state', v_p.state));
  end if;
  if v_state = 'failed' then
    if v_chat is not null or cardinality(v_msgs) > 0 then
      return public.crm_refusal(422, 'VALIDATION_ERROR', 'failed carries no chat or messages',
                                    null);
    end if;
    update public.crm_contact_permits set state = 'failed', finished_at = v_now
     where id = v_p.id returning * into v_p;
    v_event := public.crm_contact_event(v_root, 'contact_failed', p_ctx,
                                            jsonb_build_object('permit_id', v_p.id),
                                            v_p.channel, v_p.text_sha256, null, null, v_now);
    return public.crm_idem_put(p_ctx, jsonb_build_object('http', 200, 'body',
      public.crm_permit_json(v_p) || jsonb_build_object('changed', true,
                                                            'event_id', v_event)));
  end if;
  -- sent
  if v_p.channel in ('founder_dm', 'crm_bot') then
    if v_chat is not null and not (v_chat = any (public.crm_tg_of(v_ids))) then
      return public.crm_refusal(422, 'CONTACT_NOT_OF_PERSON',
                                    'this chat is not one of the person''s', null);
    end if;
  elsif v_chat is not null then
    return public.crm_refusal(422, 'VALIDATION_ERROR', 'chat_tg_id is for Telegram channels',
                                  null);
  end if;
  if cardinality(v_msgs) > v_p.parts or (cardinality(v_msgs) > 0 and v_chat is null) then
    return public.crm_refusal(422, 'VALIDATION_ERROR',
                                  'msg_ids need chat_tg_id and at most parts ids', null);
  end if;
  -- The messages of THIS send: never claimed by another contact event, and in
  -- the archive (when there already) ours, not before the reservation and after
  -- the inbound it saw (crm_this_send: no backward skew) – an old message
  -- would move the turn before the inbound and reopen the reply.
  if cardinality(v_msgs) > 0 and exists (
      select 1 from public.crm_contact_permits c
       where c.id <> v_p.id and c.channel = v_p.channel and c.chat_tg_id = v_chat
         and c.msg_ids && v_msgs) then
    return public.crm_refusal(422, 'VALIDATION_ERROR',
                                  'msg_ids: a message of another contact event',
                                  jsonb_build_object('field', 'msg_ids', 'reason', 'claimed'));
  end if;
  if v_p.channel = 'founder_dm' and cardinality(v_msgs) > 0 then
    if exists (select 1 from public.crm_dm_messages d
                where d.chat_tg_id = v_chat and d.msg_id = any (v_msgs)
                  and (d.author is distinct from 'founder'
                       or not public.crm_this_send(v_p, d.sent_at))) then
      return public.crm_refusal(422, 'VALIDATION_ERROR',
                                    'msg_ids: not our message sent after the reservation',
                                    jsonb_build_object('field', 'msg_ids',
                                                       'reason', 'not_this_send'));
    end if;
    -- A 1-part send: its archived text, when the backend knows it, is the
    -- reserved one (a 2-part send's hash need not be one part's: not checked).
    if v_p.text_sha256 is not null and v_p.parts = 1 and cardinality(v_msgs) = 1
       and (p_req #>> array['msg_sha256', v_msgs[1]::text]) is not null
       and (p_req #>> array['msg_sha256', v_msgs[1]::text]) <> v_p.text_sha256 then
      return public.crm_refusal(422, 'VALIDATION_ERROR',
                                    'msg_ids: the archived text is not the reserved one',
                                    jsonb_build_object('field', 'msg_ids',
                                                       'reason', 'text_mismatch'));
    end if;
    select min(d.sent_at) into v_sent from public.crm_dm_messages d
     where d.chat_tg_id = v_chat and d.msg_id = any (v_msgs) and d.author = 'founder';
  end if;
  v_archived := v_sent is not null;
  -- The turn's time: the archived message's (never before the reservation),
  -- else the reservation's – never the PATCH time: the person may have answered
  -- between the send and a late report, and that answer is owed a reply (the
  -- archive corrects it later, reconcile).
  update public.crm_contact_permits
     set state = case when v_archived then 'confirmed' else 'sent' end,
         sent_at = greatest(v_sent, v_p.created_at),
         finished_at = v_now, chat_tg_id = v_chat, msg_ids = v_msgs,
         confirmed_at = case when v_archived then v_now end
   where id = v_p.id returning * into v_p;
  v_event := public.crm_contact_event(v_root, 'contact_sent', p_ctx,
                                          jsonb_build_object('permit_id', v_p.id,
                                                             'purpose', v_p.purpose,
                                                             'msg_ids', to_jsonb(v_msgs)),
                                          v_p.channel, v_p.text_sha256, v_chat, v_msgs[1], v_now);
  if v_archived then
    v_conf := public.crm_contact_event(v_root, 'contact_confirmed', p_ctx,
                                           jsonb_build_object('permit_id', v_p.id, 'by', 'patch'),
                                           v_p.channel, v_p.text_sha256, v_chat, v_msgs[1], v_now);
    update public.crm_unlogged set resolved_at = v_now, resolved_by = v_p.id
     where chat_tg_id = v_chat and msg_id = any (v_msgs) and resolved_at is null;
  end if;
  return public.crm_idem_put(p_ctx, jsonb_build_object('http', 200, 'body',
    public.crm_permit_json(v_p) || jsonb_build_object('changed', true, 'event_id', v_event)));
end
$$;

CREATE FUNCTION public.crm_media_drop_part2(p_permit uuid, p_root uuid, p_ctx jsonb, p_now timestamp with time zone) RETURNS void
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_p     public.crm_contact_permits;
  v_part2 bigint;
  v_at1   timestamptz;
  v_d     record;
  v_event bigint;
  v_n     int;
begin
  select * into v_p from public.crm_contact_permits where id = p_permit;
  if not found or cardinality(v_p.msg_ids) <> 2 then
    return;
  end if;
  v_part2 := v_p.msg_ids[2];
  select d.sent_at into v_at1 from public.crm_dm_messages d
   where d.chat_tg_id = v_p.chat_tg_id and d.msg_id = v_p.msg_ids[1] and d.author = 'founder';
  update public.crm_contact_permits
     set msg_ids = msg_ids[1:1],
         sent_at = case when v_at1 is not null and sent_at is not null
                        then greatest(v_at1, created_at) else sent_at end
   where id = v_p.id;
  update public.crm_unlogged set resolved_at = null, resolved_by = null
   where chat_tg_id = v_p.chat_tg_id and msg_id = v_part2 and resolved_by = v_p.id;
  select d.sent_at into v_d from public.crm_dm_messages d
   where d.chat_tg_id = v_p.chat_tg_id and d.msg_id = v_part2 and d.author = 'founder';
  if found and v_d.sent_at >= (public.crm_policy_row()).reconcile_since then
    insert into public.crm_unlogged (person_id, chat_tg_id, msg_id, sent_at, text_sha256)
    values (p_root, v_p.chat_tg_id, v_part2, v_d.sent_at, null)
    on conflict (chat_tg_id, msg_id) do nothing;
    get diagnostics v_n = row_count;
    if v_n > 0 then
      v_event := public.crm_contact_event(
        p_root, 'unlogged_outbound', p_ctx, jsonb_build_object('sent_at', v_d.sent_at),
        'founder_dm', null, v_p.chat_tg_id, v_part2, p_now,
        'unlogged:' || v_p.chat_tg_id::text || ':' || v_part2::text);
      update public.crm_unlogged set event_id = v_event
       where chat_tg_id = v_p.chat_tg_id and msg_id = v_part2;
    end if;
  end if;
end
$$;

CREATE FUNCTION public.crm_media_ok(p_media jsonb, p_parts integer, p_channel text) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $_$
  select coalesce(
    jsonb_typeof(p_media) = 'array' and jsonb_array_length(p_media) = 1
    and p_parts = 2 and p_channel = 'founder_dm'
    and jsonb_typeof(p_media->0) = 'object'
    and (select bool_and(k in ('part', 'kind', 'duration_s', 'asset_sha256'))
           from jsonb_object_keys(p_media->0) k)
    and p_media->0->'part' = '2'::jsonb
    and p_media->0->>'kind' = 'voice' and jsonb_typeof(p_media->0->'kind') = 'string'
    and (not (p_media->0 ? 'duration_s')
         or (jsonb_typeof(p_media->0->'duration_s') = 'number'
             and (p_media->0->>'duration_s') ~ '^[0-9]{1,4}$'
             and (p_media->0->>'duration_s')::int between 1 and 3600))
    and (not (p_media->0 ? 'asset_sha256')
         or (jsonb_typeof(p_media->0->'asset_sha256') = 'string'
             and p_media->0->>'asset_sha256' ~ '^[0-9a-f]{64}$')),
    false);
$_$;

CREATE FUNCTION public.crm_media_part_refusal(p_media jsonb, p_chat bigint, p_part1 bigint, p_part2 bigint) RETURNS text
    LANGUAGE plpgsql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_at   timestamptz;
  v_kind text;
  v_at1  timestamptz;
begin
  select d.sent_at, public.crm_dm_kind(d.text, d.media_kind) into v_at, v_kind
    from public.crm_dm_messages d
   where d.chat_tg_id = p_chat and d.msg_id = p_part2 and d.author = 'founder';
  if v_at is null then
    return null;
  end if;
  if v_kind is distinct from (p_media->0->>'kind') then
    return 'not_declared_media';
  end if;
  select d.sent_at into v_at1 from public.crm_dm_messages d
   where d.chat_tg_id = p_chat and d.msg_id = p_part1 and d.author = 'founder';
  if v_at1 is not null
     and not (v_at - v_at1 between interval '0' and interval '2 minutes') then
    return 'outside_turn';
  end if;
  return null;
end
$$;

CREATE FUNCTION public.crm_note_verdicts(p_items jsonb) RETURNS integer
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  i   jsonb;
  v_n int := 0;
begin
  for i in select x from jsonb_array_elements(case when jsonb_typeof(p_items) = 'array'
                                                   then p_items else '[]'::jsonb end) x
  loop
    if (i->>'tg_id') is null or jsonb_typeof(i->'needs_reply') is distinct from 'boolean' then
      continue;
    end if;
    if (i->>'inbound_msg_id') is not null then
      insert into public.crm_reply_verdicts (tg_id, inbound_msg_id, inbound_at, needs_reply)
      values ((i->>'tg_id')::bigint, (i->>'inbound_msg_id')::bigint,
              (i->>'inbound_at')::timestamptz, (i->>'needs_reply')::boolean)
      on conflict (tg_id, inbound_msg_id) where inbound_msg_id is not null
      do update set needs_reply = excluded.needs_reply, inbound_at = excluded.inbound_at,
                    noted_at = now();
    elsif (i->>'inbound_at') is not null then
      insert into public.crm_reply_verdicts (tg_id, inbound_at, needs_reply)
      values ((i->>'tg_id')::bigint, (i->>'inbound_at')::timestamptz,
              (i->>'needs_reply')::boolean)
      on conflict (tg_id, inbound_at) where inbound_msg_id is null
      do update set needs_reply = excluded.needs_reply, noted_at = now();
    else
      continue;
    end if;
    v_n := v_n + 1;
  end loop;
  return v_n;
end
$$;

CREATE FUNCTION public.crm_outbox_touch() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_root  uuid;
  v_key   text;
  v_event bigint;
  v_lt    text := current_setting('lock_timeout');
begin
  -- Never hold the worker: BEFORE any read a lock wait fails fast (200 ms) and
  -- is swallowed below; the worker's own lock_timeout is restored on every path
  -- (no return inside the block). statement_timeout is not set: changed inside
  -- a running statement it would not apply to it, only to the worker's next ones.
  perform set_config('lock_timeout', '200ms', true);
  begin
    -- The cheapest check first: one primary-key row (outbox_touches is off by
    -- default) – nothing else is read while the switch is off.
    if coalesce((select p.outbox_touches from public.crm_policy p where p.id = 1), false)
    then
      v_root := public.crm_person_of_chat(new.chat_id);
      v_key := 'outbox:' || new.id::text;
      if v_root is not null and not exists (
          select 1 from public.crm_contact_permits where source_key = v_key) then
        v_event := public.crm_contact_event(
          v_root, 'contact_reserved',
          jsonb_build_object('actor', 'outbox', 'actor_kind', 'system'),
          jsonb_build_object('purpose', 'service', 'rule', 'outbox',
                             'event_type', left(new.event_type, 40)),
          'crm_bot', null, new.chat_id, null, coalesce(new.sent_at, now()), v_key);
        insert into public.crm_contact_permits (person_id, key_name, purpose, rule, channel,
                                                    parts, state, chat_tg_id, reserved_event_id,
                                                    source_key, created_at, expires_at, sent_at,
                                                    finished_at)
        values (v_root, 'outbox', 'service', 'outbox', 'crm_bot', 1, 'sent', new.chat_id,
                v_event, v_key, coalesce(new.sent_at, now()), coalesce(new.sent_at, now()),
                coalesce(new.sent_at, now()), now());
        perform public.crm_contact_event(
          v_root, 'contact_sent', jsonb_build_object('actor', 'outbox', 'actor_kind', 'system'),
          jsonb_build_object('rule', 'outbox', 'event_type', left(new.event_type, 40)),
          'crm_bot', null, new.chat_id, null, coalesce(new.sent_at, now()), v_key || ':sent');
      end if;
    end if;
  exception when query_canceled or others then
    raise warning 'crm_outbox_touch: skipped (%)', sqlstate;
  end;
  perform set_config('lock_timeout', v_lt, true);
  return null;
end
$$;

CREATE FUNCTION public.crm_part3_drop(p_permit uuid, p_root uuid, p_ctx jsonb, p_now timestamp with time zone) RETURNS void
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_p     public.crm_contact_permits;
  v_part3 bigint;
  v_d     record;
  v_event bigint;
  v_n     int;
begin
  select * into v_p from public.crm_contact_permits where id = p_permit;
  if not found or cardinality(v_p.msg_ids) <> 3 then
    return;
  end if;
  v_part3 := (select max(x) from unnest(v_p.msg_ids) x);
  update public.crm_contact_permits set msg_ids = array_remove(msg_ids, v_part3)
   where id = v_p.id;
  update public.crm_unlogged set resolved_at = null, resolved_by = null
   where chat_tg_id = v_p.chat_tg_id and msg_id = v_part3 and resolved_by = v_p.id;
  select d.sent_at into v_d from public.crm_dm_messages d
   where d.chat_tg_id = v_p.chat_tg_id and d.msg_id = v_part3 and d.author = 'founder';
  if found and v_d.sent_at >= (public.crm_policy_row()).reconcile_since then
    insert into public.crm_unlogged (person_id, chat_tg_id, msg_id, sent_at, text_sha256)
    values (p_root, v_p.chat_tg_id, v_part3, v_d.sent_at, null)
    on conflict (chat_tg_id, msg_id) do nothing;
    get diagnostics v_n = row_count;
    if v_n > 0 then
      v_event := public.crm_contact_event(
        p_root, 'unlogged_outbound', p_ctx, jsonb_build_object('sent_at', v_d.sent_at),
        'founder_dm', null, v_p.chat_tg_id, v_part3, p_now,
        'unlogged:' || v_p.chat_tg_id::text || ':' || v_part3::text);
      update public.crm_unlogged set event_id = v_event
       where chat_tg_id = v_p.chat_tg_id and msg_id = v_part3;
    end if;
  end if;
end
$$;

CREATE FUNCTION public.crm_part3_refusal(p_chat bigint, p_part1 bigint, p_part3 bigint) RETURNS text
    LANGUAGE plpgsql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_at   timestamptz;
  v_kind text;
  v_at1  timestamptz;
begin
  select d.sent_at, public.crm_dm_kind(d.text, d.media_kind) into v_at, v_kind
    from public.crm_dm_messages d
   where d.chat_tg_id = p_chat and d.msg_id = p_part3 and d.author = 'founder';
  if v_at is null then
    return null;
  end if;
  if v_kind is not null then
    return 'part3_not_text';
  end if;
  select d.sent_at into v_at1 from public.crm_dm_messages d
   where d.chat_tg_id = p_chat and d.msg_id = p_part1 and d.author = 'founder';
  if v_at1 is not null
     and not (v_at - v_at1 between interval '0' and interval '2 minutes') then
    return 'outside_turn';
  end if;
  return null;
end
$$;

CREATE FUNCTION public.crm_permit_counts(p public.crm_contact_permits) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select p.state in ('sent', 'confirmed')
      or (p.state in ('reserved', 'expired') and p.reconciled_at is null);
$$;

CREATE FUNCTION public.crm_permit_json(p public.crm_contact_permits) RETURNS jsonb
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select jsonb_build_object(
    'permit_id', p.id, 'contact_event_id', p.reserved_event_id, 'person_id', p.person_id,
    'state', p.state, 'purpose', p.purpose, 'channel', p.channel, 'parts', p.parts,
    'expires_at', p.expires_at, 'sent_at', p.sent_at, 'confirmed_at', p.confirmed_at,
    'chat_tg_id', p.chat_tg_id, 'msg_ids', to_jsonb(p.msg_ids))
  -- a permit without media keeps the original body byte for byte.
  || case when p.media is null then '{}'::jsonb
          else jsonb_build_object('media', p.media,
                                  'parts_claimed', coalesce(cardinality(p.msg_ids), 0)) end;
$$;

CREATE FUNCTION public.crm_person_of_chat(p_chat bigint) RETURNS uuid
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select public.crm_person_root(x.person_id)
    from (select o.person_id, 0 as pri from public.crm_person_owners o
           where o.kind = 'tg_id' and o.value = p_chat::text
          union all
          select l.person_id, 1 from public.crm_person_links l
           where l.source_table = 'crm_dm_messages' and l.source_id = p_chat::text) x
   order by x.pri
   limit 1;
$$;

CREATE FUNCTION public.crm_policy_row() RETURNS public.crm_policy
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select p.* from public.crm_policy p where p.id = 1;
$$;

CREATE FUNCTION public.crm_reconcile(p_messages jsonb, p_ctx jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_pol       public.crm_policy := public.crm_policy_row();
  v_now       timestamptz := coalesce((p_ctx->>'now')::timestamptz, now());
  v_win       interval;
  v_chat      record;
  v_m         record;
  v_root      uuid;
  v_ids       uuid[];
  v_p         public.crm_contact_permits;
  v_ctx       jsonb := jsonb_build_object('actor', 'dm-reconcile', 'actor_kind', 'system')
                       || coalesce(p_ctx, '{}'::jsonb);
  v_event     bigint;
  v_confirmed int := 0;
  v_unlogged  int := 0;
  v_checked   int := 0;
  v_unknown   int := 0;
  v_n         int;
  v_found     boolean;
  v_mismatch  int := 0;
  v_claimed   boolean;
begin
  v_win := make_interval(mins => v_pol.reconcile_minutes);
  -- One person at a time, in a fixed order (no deadlock between two batches).
  for v_chat in
    select x.root, array_agg(distinct x.chat) as chats
      from (select (m->>'chat_tg_id')::bigint as chat,
                   public.crm_person_of_chat((m->>'chat_tg_id')::bigint) as root
              from jsonb_array_elements(case when jsonb_typeof(p_messages) = 'array'
                                             then p_messages else '[]'::jsonb end) m
             where m->>'chat_tg_id' is not null) x
     group by x.root
     order by x.root nulls last
  loop
    if v_chat.root is null then
      v_unknown := v_unknown + cardinality(v_chat.chats);
      continue;
    end if;
    v_root := v_chat.root;
    perform public.crm_lock(v_root);
    v_ids := public.crm_closure(v_root);
    for v_m in
      select (m->>'chat_tg_id')::bigint as chat, (m->>'msg_id')::bigint as msg,
             (m->>'sent_at')::timestamptz as at, m->>'text_sha256' as sha
        from jsonb_array_elements(p_messages) m
       where (m->>'chat_tg_id')::bigint = any (v_chat.chats) and m->>'author' = 'founder'
         and m->>'msg_id' is not null and m->>'sent_at' is not null
       order by (m->>'sent_at')::timestamptz, (m->>'msg_id')::bigint
    loop
      -- Claimed by a permit already (PATCH sent with msg_ids, or an earlier pass).
      -- The archive is the source of truth for the send time; a message older
      -- than the reservation or than the inbound it saw, or (one claimed message)
      -- of another text, is not that send: no confirmation.
      select * into v_p from public.crm_contact_permits p
       where p.person_id = any (v_ids) and p.channel = 'founder_dm'
         and p.chat_tg_id = v_m.chat and v_m.msg = any (p.msg_ids)
       limit 1;
      -- a pair of a permit with media, claimed by a PATCH before the
      -- archive held both parts, is re-judged when EITHER part arrives; an
      -- invalid part 2 is taken off the permit (its debt reopens). This
      -- message, when it was that part 2, goes on as any unclaimed message.
      v_claimed := found;
      if v_claimed and v_p.media is not null and cardinality(v_p.msg_ids) = 2
         and public.crm_media_part_refusal(
               v_p.media, v_m.chat, v_p.msg_ids[1], v_p.msg_ids[2]) is not null then
        perform public.crm_media_drop_part2(v_p.id, v_root, v_ctx, v_now);
        if v_m.msg = v_p.msg_ids[2] then
          v_claimed := false;
        else
          select * into v_p from public.crm_contact_permits where id = v_p.id;
        end if;
      end if;
      -- the part 3 of a 3-part permit claimed by a PATCH before
      -- the archive held it is re-judged when part 1 or part 3 arrives (plain
      -- text within 2 minutes of part 1); an invalid one is taken off the
      -- permit and, when it is this message, goes on as an unclaimed one.
      if v_claimed and v_p.parts = 3 and cardinality(v_p.msg_ids) = 3
         and public.crm_part3_refusal(
               v_m.chat, (select min(x) from unnest(v_p.msg_ids) x),
               (select max(x) from unnest(v_p.msg_ids) x)) is not null then
        perform public.crm_part3_drop(v_p.id, v_root, v_ctx, v_now);
        if v_m.msg = (select max(x) from unnest(v_p.msg_ids) x) then
          v_claimed := false;
        else
          select * into v_p from public.crm_contact_permits where id = v_p.id;
        end if;
      end if;
      if v_claimed then
        if v_p.state = 'sent' and public.crm_this_send(v_p, v_m.at)
           and (v_p.text_sha256 is null or v_m.sha is null or v_p.parts > 1
                or v_m.sha = v_p.text_sha256) then
          update public.crm_contact_permits
             set state = 'confirmed', confirmed_at = v_now,
                 sent_at = greatest(v_m.at, v_p.created_at)
           where id = v_p.id;
          perform public.crm_contact_event(v_root, 'contact_confirmed', v_ctx,
                                               jsonb_build_object('permit_id', v_p.id,
                                                                  'by', 'msg_id'),
                                               v_p.channel, v_p.text_sha256, v_m.chat, v_m.msg,
                                               v_now, 'confirmed:' || v_p.id::text);
          v_confirmed := v_confirmed + 1;
        end if;
        continue;
      end if;
      -- The closest reservation of the same text.
      select * into v_p from public.crm_contact_permits p
       where p.person_id = any (v_ids) and p.channel = 'founder_dm'
         and v_m.sha is not null and p.text_sha256 = v_m.sha
         and p.state in ('reserved', 'sent', 'expired') and cardinality(p.msg_ids) = 0
         and (p.chat_tg_id is null or p.chat_tg_id = v_m.chat)
         and public.crm_this_send(p, v_m.at)
         and v_m.at <= greatest(coalesce(p.sent_at, p.created_at), p.expires_at) + v_win
       order by abs(extract(epoch from v_m.at - coalesce(p.sent_at, p.created_at))), p.created_at
       limit 1;
      if not found then
        -- The next part of a 2- or 3-part permit whose first part is claimed
        -- (up to parts, each after the previous, within 2 minutes of part 1).
        select * into v_p from public.crm_contact_permits p
         where p.person_id = any (v_ids) and p.channel = 'founder_dm' and p.parts >= 2
           and cardinality(p.msg_ids) between 1 and p.parts - 1 and p.chat_tg_id = v_m.chat
           and p.state = 'confirmed' and p.msg_ids[cardinality(p.msg_ids)] < v_m.msg
           and exists (select 1 from public.crm_dm_messages d
                        where d.chat_tg_id = v_m.chat and d.msg_id = p.msg_ids[1]
                          and v_m.at - d.sent_at between interval '0' and interval '2 minutes')
           -- with declared media, only that media (as stored) is part 2.
           and (p.media is null
                or (exists (select 1 from public.crm_dm_messages d2
                             where d2.chat_tg_id = v_m.chat and d2.msg_id = v_m.msg
                               and d2.author = 'founder')
                    and public.crm_media_part_refusal(
                          p.media, v_m.chat, p.msg_ids[1], v_m.msg) is null))
           -- part 3 is a plain text (its kind as stored).
           and (cardinality(p.msg_ids) < 2
                or exists (select 1 from public.crm_dm_messages d3
                            where d3.chat_tg_id = v_m.chat and d3.msg_id = v_m.msg
                              and d3.author = 'founder'
                              and public.crm_dm_kind(d3.text, d3.media_kind) is null))
         limit 1;
        if found then
          update public.crm_contact_permits set msg_ids = msg_ids || v_m.msg
           where id = v_p.id;
          continue;
        end if;
        if v_m.at >= v_pol.reconcile_since then
          insert into public.crm_unlogged (person_id, chat_tg_id, msg_id, sent_at, text_sha256)
          values (v_root, v_m.chat, v_m.msg, v_m.at, v_m.sha)
          on conflict (chat_tg_id, msg_id) do nothing;
          get diagnostics v_n = row_count;
          if v_n > 0 then
            v_event := public.crm_contact_event(
              v_root, 'unlogged_outbound', v_ctx, jsonb_build_object('sent_at', v_m.at),
              'founder_dm', v_m.sha, v_m.chat, v_m.msg, v_now,
              'unlogged:' || v_m.chat::text || ':' || v_m.msg::text);
            update public.crm_unlogged set event_id = v_event
             where chat_tg_id = v_m.chat and msg_id = v_m.msg;
            v_unlogged := v_unlogged + 1;
          end if;
        end if;
        continue;
      end if;
      update public.crm_contact_permits
         set state = 'confirmed', confirmed_at = v_now, chat_tg_id = v_m.chat,
             msg_ids = array[v_m.msg], sent_at = greatest(v_m.at, v_p.created_at)
       where id = v_p.id;
      perform public.crm_contact_event(v_root, 'contact_confirmed', v_ctx,
                                           jsonb_build_object('permit_id', v_p.id,
                                                              'by', 'text_sha256'),
                                           v_p.channel, v_p.text_sha256, v_m.chat, v_m.msg,
                                           v_now, 'confirmed:' || v_p.id::text);
      update public.crm_unlogged set resolved_at = v_now, resolved_by = v_p.id
       where chat_tg_id = v_m.chat and msg_id = v_m.msg and resolved_at is null;
      v_confirmed := v_confirmed + 1;
    end loop;
    -- Expired reservations the archive is read past without a match.
    update public.crm_contact_permits p
       set state = 'expired', reconciled_at = v_now
     where p.person_id = any (v_ids) and p.channel = 'founder_dm'
       and p.state in ('reserved', 'expired') and p.expires_at <= v_now
       and p.reconciled_at is null
       and exists (select 1 from jsonb_array_elements(p_messages) m
                    where (m->>'chat_tg_id')::bigint = any (v_chat.chats)
                      and (p.chat_tg_id is null or p.chat_tg_id = (m->>'chat_tg_id')::bigint)
                      and (m->>'sent_at')::timestamptz > p.expires_at + v_win);
    get diagnostics v_n = row_count;
    v_checked := v_checked + v_n;
    -- seen_inbound_msg_id: the archive read past created_at +
    -- reconcile_minutes in the evidence chat must hold that message of the
    -- person; else an evidence_mismatch event (the journal / audit, once).
    for v_p in
      select * from public.crm_contact_permits p
       where p.person_id = any (v_ids) and p.evidence_msg_id is not null
         and p.evidence_checked_at is null and p.evidence_chat_tg_id = any (v_chat.chats)
         and exists (select 1 from jsonb_array_elements(p_messages) m
                      where (m->>'chat_tg_id')::bigint = p.evidence_chat_tg_id
                        and (m->>'sent_at')::timestamptz > p.created_at + v_win)
       order by p.created_at
    loop
      v_found := exists (select 1 from public.crm_dm_messages d
                          where d.chat_tg_id = v_p.evidence_chat_tg_id
                            and d.msg_id = v_p.evidence_msg_id and d.author = 'lead');
      update public.crm_contact_permits
         set evidence_checked_at = v_now, evidence_found = v_found
       where id = v_p.id;
      if not v_found then
        perform public.crm_contact_event(
          v_root, 'evidence_mismatch', v_ctx,
          jsonb_build_object('permit_id', v_p.id, 'contact_event_id', v_p.reserved_event_id),
          v_p.channel, null, v_p.evidence_chat_tg_id, v_p.evidence_msg_id, v_now,
          'evidence:' || v_p.id::text);
        v_mismatch := v_mismatch + 1;
      end if;
    end loop;
  end loop;
  return jsonb_build_object('confirmed', v_confirmed, 'unlogged', v_unlogged,
                            'checked', v_checked, 'unknown_chats', v_unknown,
                            'evidence_mismatch', v_mismatch);
end
$$;

CREATE FUNCTION public.crm_refusal(p_http integer, p_code text, p_message text, p_details jsonb) RETURNS jsonb
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select jsonb_strip_nulls(jsonb_build_object('error', p_code, 'http', p_http,
                                              'message', p_message, 'details', p_details));
$$;

CREATE FUNCTION public.crm_reserve_contact(p_person uuid, p_req jsonb, p_facts jsonb, p_ctx jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $_$
declare
  v_hit      jsonb;
  v_root     uuid;
  v_ids      uuid[];
  v_pol      public.crm_policy;
  v_now      timestamptz := coalesce((p_ctx->>'now')::timestamptz, now());
  v_channel  text := p_req->>'channel';
  v_purpose  text := p_req->>'purpose';
  v_sha      text := p_req->>'text_sha256';
  v_parts    int := coalesce((p_req->>'parts')::int, 1);
  v_override boolean := coalesce((p_req->>'override')::boolean, false);
  v_tg_ch    boolean;
  v_ev       boolean := false;
  v_coverage text := coalesce(p_facts->>'coverage', 'unknown');
  v_tg_in    timestamptz := (p_facts->>'tg_last_inbound_at')::timestamptz;
  v_ch_in    timestamptz;
  v_contact_in timestamptz;
  v_any_in   timestamptz;
  v_c_in     timestamptz;
  v_owes     boolean;
  v_known    boolean;
  v_never_wrote boolean;
  v_care_buyer boolean;
  v_care_archived boolean;
  v_evidence_chat bigint;
  v_evidence_msg bigint;
  v_never_wrote_refusal constant jsonb := public.crm_refusal(
    409, 'NEVER_WROTE', 'the person never wrote: we do not write first', null);
  v_inbound_unknown constant jsonb := public.crm_refusal(
    409, 'INBOUND_UNKNOWN', 'the chat is not archived: pass seen_inbound_msg_id',
    jsonb_build_object('need', 'seen_inbound_msg_id'));
  v_turns_c  int;
  v_turns    int;
  v_last     timestamptz;
  v_cur      public.crm_state;
  v_status   text;
  v_rule     text;
  v_win      record;
  v_next     timestamptz;
  v_n        int;
  v_expires  timestamptz;
  v_warn     jsonb := '[]'::jsonb;
  v_event    bigint;
  v_permit   public.crm_contact_permits;
  v_policy   jsonb;
  v_open     jsonb;
  v_ours     timestamptz;
  v_fu       int;
  v_ack      boolean;
  v_needs    boolean;
  v_last_fu  timestamptz;
  v_in_after boolean;
  v_chats    bigint[];
  v_from     timestamptz;
  v_cd_from  timestamptz;
  v_in_at    timestamptz;
  v_code     text;
  v_http     int;
  v_msg      text;
  v_details  jsonb;
  v_cap_at   timestamptz;
  v_oref     text := p_req->>'owner_ref_sha256';
  -- the declared media of a 2-part turn (JSON null = none).
  v_media    jsonb := nullif(p_req->'media', 'null'::jsonb);
  -- the mode, decided in ONE place – crm_contact_mode (the backend
  -- asks for soft only for a crm:founder key; an agent's key is strict here
  -- whatever it asks). Soft: the rules listed there warn instead of refusing.
  v_soft     boolean := public.crm_contact_mode(p_req, p_ctx) = 'soft';
  v_out      jsonb;
  v_soft_w   jsonb := '[]'::jsonb;
  v_over     jsonb;
  v_persons  int;
  v_dup      record;
begin
  if v_channel is null or v_channel not in ('founder_dm', 'crm_bot', 'email', 'call', 'other')
     or v_purpose is null
     or v_purpose not in ('reply', 'followup', 'first_touch', 'payment_reminder', 'service',
                          'client_care')
     or v_sha is null or v_sha !~ '^[0-9a-f]{64}$'
     -- 3 parts only in soft mode; mode is soft | strict | absent.
     or v_parts not between 1 and (case when v_soft then 3 else 2 end)
     or coalesce(p_req->>'mode', 'strict') not in ('soft', 'strict')
     -- owner_ref_sha256 goes with client_care only, and never with override.
     or (v_purpose = 'client_care') <> (v_oref is not null)
     or (v_oref is not null and (v_oref !~ '^[0-9a-f]{64}$' or v_override))
     -- media only for a 2-part founder_dm turn, never client_care.
     or (v_media is not null and (v_purpose = 'client_care'
                                  or not public.crm_media_ok(v_media, v_parts, v_channel))) then
    raise exception 'crm_reserve_contact: bad arguments' using errcode = '22023';
  end if;
  v_hit := public.crm_idem_get(p_ctx);
  if v_hit is not null then
    return v_hit;
  end if;
  v_root := public.crm_person_root(p_person);
  if v_root is null then
    return public.crm_refusal(404, 'PERSON_NOT_FOUND', 'person not found', null);
  end if;
  perform public.crm_lock(v_root);
  v_ids := public.crm_closure(v_root);
  v_pol := public.crm_policy_row();
  -- Unconfirmed reservations past their TTL are expired. In the DM chat they
  -- still count as a turn until the archive is read past them (the message may
  -- have gone out unreported); a channel without an archive has nothing to read:
  -- there the reservation stops counting at once.
  update public.crm_contact_permits
     set state = 'expired', reconciled_at = case when channel <> 'founder_dm' then v_now end
   where person_id = any (v_ids) and state = 'reserved' and expires_at <= v_now;

  -- 1. DNC on this channel (or all), or the person opted out of the bot.
  if coalesce((p_facts->>'opted_out')::boolean, false) or exists (
      select 1 from public.crm_dnc d
       where d.person_id = any (v_ids) and d.lifted_at is null
         and d.channel in ('all', v_channel)) then
    return public.crm_refusal(403, 'CONTACT_BLOCKED', 'the person is on the do-not-contact list',
                                  jsonb_build_object('channel', v_channel));
  end if;

  -- Buyers keep the fast path. Lead care validates both evidence ids
  -- before using the ordinary freshness check. The locked person's closure
  -- supplies the chat membership (Telegram owners and linked archive chats).
  if v_purpose = 'client_care' then
    v_care_buyer := p_facts->>'status' = 'bought' or public.crm_bought(v_ids, null);
    if v_care_buyer is not true and jsonb_typeof(p_req->'evidence') = 'object' then
      v_evidence_chat := case when (p_req #>> '{evidence,chat_tg_id}') ~ '^[1-9][0-9]{0,15}$'
                             then (p_req #>> '{evidence,chat_tg_id}')::bigint end;
      v_evidence_msg := case when (p_req #>> '{evidence,msg_id}') ~ '^[1-9][0-9]{0,15}$'
                            then (p_req #>> '{evidence,msg_id}')::bigint end;
    end if;
  end if;
  if v_care_buyer is not true then
    v_tg_ch := v_channel in ('founder_dm', 'crm_bot');
    -- Match the HTTP bounds (positive integers below 2^53). A NULL id
    -- cannot satisfy this IF, and an unowned chat cannot supply evidence.
    if v_purpose <> 'client_care'
       or (v_evidence_chat < 9007199254740992 and v_evidence_msg < 9007199254740992
           and v_evidence_chat = any (public.crm_tg_of(v_ids))) then
      -- seen_inbound_msg_id: the agent read a message of the person newer
      -- than everything the server knows in that chat – the archive AND each of our
      -- own Telegram turns since the archived inbound (a founder_dm permit counts as
      -- older only with its msg_ids below the evidence; a bot one never can). Else
      -- it is no evidence: a repeated or stale id never reopens a reply.
      v_ev := v_tg_ch and jsonb_typeof(p_req->'evidence') = 'object'
              and (p_req #>> '{evidence,msg_id}')::bigint
                  > coalesce((p_facts->>'evidence_archive_max')::bigint, 0)
              and not exists (
                select 1 from public.crm_contact_permits p
                 where p.person_id = any (v_ids) and p.channel in ('founder_dm', 'crm_bot')
                   and p.rule <> 'outbox' and public.crm_permit_counts(p)
                   and (v_tg_in is null or coalesce(p.sent_at, p.created_at) > v_tg_in)
                   and not (p.channel = 'founder_dm'
                            and p.chat_tg_id = (p_req #>> '{evidence,chat_tg_id}')::bigint
                            and cardinality(p.msg_ids) > 0
                            and (select max(x) from unnest(p.msg_ids) x)
                                < (p_req #>> '{evidence,msg_id}')::bigint));
    end if;
    if v_ev then
      -- The person wrote after every turn of ours: the inbound is «now».
      v_tg_in := greatest(v_tg_in, v_now);
    end if;
    select max(e.created_at) into v_ch_in from public.crm_events e
     where e.person_id = any (v_ids) and e.kind = 'contact_inbound' and e.channel = v_channel;
    select max(e.created_at) into v_contact_in from public.crm_events e
     where e.person_id = any (v_ids) and e.kind = 'contact_inbound';
    v_any_in := greatest(v_tg_in, v_contact_in);
    -- Known: every chat archived, the agent's evidence, or an inbound of this
    -- e-mail / call channel. The archive holding the person's unanswered message
    -- (tg_owes, a chat not fully archived) proves only that a REPLY is owed: it
    -- unlocks a reply, never an initiative.
    v_known := v_coverage = 'known' or v_ev or (not v_tg_ch and v_ch_in is not null);
    v_never_wrote := v_any_in is null and v_known;
  end if;

  -- 1b. client_care: the owner's service message to a buyer or a
  -- person who wrote. The person's lock and do-not-contact check precede this gate.
  -- Incomplete coverage requires an archived lead message, valid Telegram
  -- evidence or a logged inbound on any channel. Rows 4–12 do not apply.
  if v_purpose = 'client_care' then
    if v_care_buyer is not true then
      v_care_archived := coalesce(p_facts->'tg_has_archived_lead_message' = 'true'::jsonb, false);
      if v_never_wrote and not v_care_archived then
        return v_never_wrote_refusal;
      end if;
      -- A direct call missing coverage cannot establish lead eligibility.
      if (p_facts->>'coverage' is not null
          and (v_known or v_contact_in is not null or v_care_archived)) is not true then
        return v_inbound_unknown;
      end if;
    end if;
    -- One at a time: finish (PATCH sent | failed) the reserved one first.
    select coalesce(jsonb_agg(p.reserved_event_id order by p.created_at), '[]'::jsonb)
      into v_open
      from public.crm_contact_permits p
     where p.person_id = any (v_ids) and p.rule = 'client_care' and p.state = 'reserved';
    if jsonb_array_length(v_open) > 0 then
      return public.crm_refusal(409, 'CLIENT_CARE_PENDING',
                                    'a client_care message to this person is still reserved',
                                    jsonb_build_object('unfinished_contact_event_ids', v_open));
    end if;
    -- Counting (duplicate text, cap): EVERY permit not «failed» – an
    -- expired or cleared reservation may have gone out unreported (a late
    -- PATCH sent is accepted), so it keeps its slot; to retry it the
    -- agent PATCHes it failed first (then it can never become sent).
    -- The same text to the same person is refused for the same order at any age
    -- and for any other order within duplicate_hours.
    if exists (select 1 from public.crm_contact_permits p
                where p.person_id = any (v_ids) and p.text_sha256 = v_sha
                  and p.state <> 'failed'
                  and (p.created_at > v_now - make_interval(hours => v_pol.duplicate_hours)
                       or p.owner_ref_sha256 = v_oref)) then
      return public.crm_refusal(409, 'CLIENT_CARE_DUPLICATE_TEXT',
                                    'the same text was already reserved or sent to this person',
                                    jsonb_build_object('duplicate_hours', v_pol.duplicate_hours));
    end if;
    -- The person's own daily cap (the key's follow-up cap is not used).
    select count(*) into v_n
      from public.crm_contact_permits p
     where p.person_id = any (v_ids) and p.rule = 'client_care'
       and p.state <> 'failed' and p.created_at > v_now - interval '24 hours';
    if v_n >= v_pol.client_care_per_day then
      select p.created_at + interval '24 hours' into v_next
        from public.crm_contact_permits p
       where p.person_id = any (v_ids) and p.rule = 'client_care'
         and p.state <> 'failed' and p.created_at > v_now - interval '24 hours'
       order by p.created_at
       offset v_n - v_pol.client_care_per_day
       limit 1;
      return public.crm_refusal(429, 'CLIENT_CARE_CAP',
                                    'the daily client_care cap of this person is reached',
                                    jsonb_build_object(
                                      'cap', v_pol.client_care_per_day,
                                      'next_allowed_at', v_next,
                                      'retry_after_s',
                                      greatest(1, ceil(extract(epoch from v_next - v_now))::int)));
    end if;
    v_rule := 'client_care';
    v_expires := v_now + make_interval(mins => v_pol.reserve_minutes);
    -- The inbound this reservation saw (crm_this_send), as for every permit.
    v_in_at := case when v_channel in ('founder_dm', 'crm_bot')
                    then (p_facts->>'tg_last_inbound_at')::timestamptz
                    else (select max(e.created_at) from public.crm_events e
                           where e.person_id = any (v_ids) and e.kind = 'contact_inbound'
                             and e.channel = v_channel) end;
    v_event := public.crm_contact_event(
      v_root, 'contact_reserved', p_ctx,
      jsonb_build_object('purpose', v_purpose, 'rule', v_rule, 'parts', v_parts,
                         'requested_purpose', v_purpose,
                         'owner_ref_sha256', v_oref,
                         'key_name', left(coalesce(p_ctx->>'key_name', '-'), 80)),
      v_channel, v_sha, case when v_ev then v_evidence_chat end,
      case when v_ev then v_evidence_msg end, v_now);
    insert into public.crm_contact_permits (person_id, key_name, purpose, rule, channel,
                                                text_sha256, parts, note, owner_ref_sha256,
                                                evidence_chat_tg_id, evidence_msg_id,
                                                reserved_event_id, created_at, expires_at,
                                                inbound_at)
    values (v_root, left(coalesce(p_ctx->>'key_name', '-'), 80), v_purpose, v_rule, v_channel,
            v_sha, v_parts, left(p_req->>'note', 200), v_oref,
            case when v_ev then v_evidence_chat end,
            case when v_ev then v_evidence_msg end,
            v_event, v_now, v_expires, v_in_at)
    returning * into v_permit;
    return public.crm_idem_put(p_ctx, jsonb_build_object('http', 201, 'body',
      public.crm_permit_json(v_permit)
      || jsonb_build_object('rule', v_rule, 'warnings', '[]'::jsonb,
                            'policy', jsonb_build_object(
                              'client_care_per_day', v_pol.client_care_per_day,
                              'client_care_last_24h', v_n + 1))));
  end if;

  v_c_in := case when v_tg_ch then v_tg_in else v_ch_in end;
  -- The inbound the reservation saw (before the evidence's «now»): a message the
  -- send claims later must be newer (crm_this_send).
  v_in_at := case when v_tg_ch then (p_facts->>'tg_last_inbound_at')::timestamptz
                  else v_ch_in end;
  -- The person's latest message (of any channel) is an archived Telegram one
  -- the AI bound «no answer needed» to – not the agent's evidence of a newer one.
  v_ack := coalesce((p_facts->>'tg_ack')::boolean, false) and not v_ev
           and v_tg_in is not null and v_tg_in >= v_any_in;
  -- The person's latest message positively needs an answer: an e-mail / call /
  -- other inbound (no AI verdict there), or the AI's needs_reply = true bound to
  -- the archived Telegram one. Unbound / evidence-only is not (cooldown, 8b).
  v_needs := v_any_in is not null
             and (v_tg_in is null or v_tg_in < v_any_in
                  or (not v_ev and coalesce((p_facts->>'tg_needs_reply')::boolean, false)));
  v_owes := v_c_in is not null
            and (not v_tg_ch or coalesce((p_facts->>'tg_owes')::boolean, false) or v_ev);
  -- Our turns from the archive of the person's chats (the card's and the
  -- server's own) + the permits it has not got, from the cooldown's start or the
  -- latest inbound before it, whichever is earlier (that inbound opens the
  -- first turn of the window: an answer or a follow-up) – and never after this
  -- channel's latest inbound (our turns are counted since it).
  v_chats := array(select distinct x
                     from unnest(public.crm_tg_of(v_ids)
                                 || array(select c::bigint
                                            from jsonb_array_elements_text(
                                                   case when jsonb_typeof(p_facts->'tg_ids') = 'array'
                                                        then p_facts->'tg_ids'
                                                        else '[]'::jsonb end) c)) x);
  v_cd_from := v_now - make_interval(days => v_pol.followup_cooldown_days);
  v_from := least(v_cd_from, v_tg_in, v_any_in, v_c_in,
                  (select max(d.sent_at) from public.crm_dm_messages d
                    where d.chat_tg_id = any (v_chats) and d.author = 'lead'
                      and d.sent_at <= v_cd_from),
                  (select max(e.created_at) from public.crm_events e
                    where e.person_id = any (v_ids) and e.kind = 'contact_inbound'
                      and e.created_at <= v_cd_from));
  -- Row 4 «none of our turns since»: an answer by the bot or in the DM is the
  -- same Telegram answer (automatic bot notifications are not one); e-mail,
  -- call and other each on their own.
  select t.turns_grp, t.turns, t.followups, t.last_at, t.last_turn_at, t.last_fu_at,
         t.in_after_fu
    into v_turns_c, v_turns, v_fu, v_last, v_ours, v_last_fu, v_in_after
    from public.crm_turns(v_ids, v_chats, case when v_tg_ch then 'tg' else v_channel end,
                              v_from, v_tg_in, (p_facts->>'last_outbound_at')::timestamptz,
                              v_ack) t;
  select coalesce(jsonb_agg(p.reserved_event_id order by p.created_at), '[]'::jsonb)
    into v_open
    from public.crm_contact_permits p
   where p.person_id = any (v_ids) and p.state in ('reserved', 'expired')
     and p.reconciled_at is null and p.rule <> 'outbox';
  v_policy := jsonb_build_object('turns_since_inbound', v_turns,
                                 'channel_turns_since_inbound', v_turns_c,
                                 'owes_reply', v_owes, 'coverage', v_coverage,
                                 'last_inbound_at', v_any_in,
                                 'window', to_char(v_pol.window_start, 'HH24:MI') || '-'
                                           || to_char(v_pol.window_end, 'HH24:MI') || ' '
                                           || v_pol.timezone,
                                 'mode', case when v_soft then 'soft' else 'strict' end);

  if v_override then
    v_rule := 'override';
    -- in soft mode override never passes a stale view
    -- of the chat (STALE_VIEW, INBOUND_NOT_NEW: the server knows the operator's
    -- picture is outdated – a second answer to one inbound); nor the ceiling
    -- (below). Strict (an agent's key cannot override): unchanged.
    if v_soft then
      if jsonb_typeof(p_facts->'stale') = 'object' then
        return public.crm_refusal(409, 'STALE_VIEW',
                                      'the chat has a newer message of ours: re-read it',
                                      p_facts->'stale');
      end if;
      -- The same condition as the non-override path: an
      -- archived, still unanswered inbound in a chat not fully archived owes a
      -- reply – citing it is no stale view.
      if jsonb_typeof(p_req->'evidence') = 'object' and not v_known
         and not (v_tg_ch and v_owes and v_turns_c = 0) then
        return public.crm_refusal(409, 'INBOUND_NOT_NEW',
          'seen_inbound_msg_id was supplied but does not prove a new unanswered '
          || 'inbound newer than the archive and all our turns: re-read the chat',
          jsonb_build_object('need', 'new_unanswered_inbound'));
      end if;
    end if;
  else
    -- 2. Never wrote (and the server would know it).
    if v_any_in is null and v_known then
      return public.crm_refusal(409, 'NEVER_WROTE',
                                    'the person never wrote: we do not write first', null);
    end if;
    -- 3. Not every chat is archived and there is no evidence of an inbound.
    if not v_known and not (v_tg_ch and v_owes) then
      v_out := public.crm_refusal(409,
        case when jsonb_typeof(p_req->'evidence') = 'object'
             then 'INBOUND_NOT_NEW' else 'INBOUND_UNKNOWN' end,
        case when jsonb_typeof(p_req->'evidence') = 'object'
             then 'seen_inbound_msg_id was supplied but does not prove a new unanswered '
                  || 'inbound newer than the archive and all our turns: re-read the chat'
             else 'the chat is not archived: pass seen_inbound_msg_id' end,
        jsonb_build_object('need',
          case when jsonb_typeof(p_req->'evidence') = 'object'
               then 'new_unanswered_inbound' else 'seen_inbound_msg_id' end));
      -- INBOUND_UNKNOWN is soft only when the person is known to have
      -- written (any channel): else NEVER_WROTE cannot be ruled out (an
      -- unreadable archive included). INBOUND_NOT_NEW is never soft (
      -- the cited inbound is already answered – a stale view of the chat).
      if not (v_soft and v_any_in is not null and v_out->>'error' = 'INBOUND_UNKNOWN') then
        return v_out;
      end if;
      v_soft_w := public.crm_soft_warn(v_soft_w, v_out, null);
    end if;
    -- The agent's view of the chat is older than our archived message.
    -- hard in soft mode too – re-read the chat and retry.
    if jsonb_typeof(p_facts->'stale') = 'object' then
      return public.crm_refusal(409, 'STALE_VIEW',
                                    'the chat has a newer message of ours: re-read it',
                                    p_facts->'stale');
    end if;
    -- 4. The person waits for an answer in this channel: any hour.
    if v_owes and v_turns_c = 0
       and v_purpose in ('reply', 'service', 'payment_reminder') then
      v_rule := 'reply';
    end if;
  end if;

  if v_rule is null then
    -- 5–12: silence (or a turn after a «closing» ack) – an initiative. Row 3
    -- again: an initiative needs every chat archived (or evidence).
    if not v_override and not v_known then
      v_out := public.crm_refusal(409,
        case when jsonb_typeof(p_req->'evidence') = 'object'
             then 'INBOUND_NOT_NEW' else 'INBOUND_UNKNOWN' end,
        case when jsonb_typeof(p_req->'evidence') = 'object'
             then 'seen_inbound_msg_id was supplied but does not prove a new unanswered '
                  || 'inbound newer than the archive and all our turns: re-read the chat'
             else 'the chat is not archived: pass seen_inbound_msg_id' end,
        jsonb_build_object('need',
          case when jsonb_typeof(p_req->'evidence') = 'object'
               then 'new_unanswered_inbound' else 'seen_inbound_msg_id' end));
      -- INBOUND_UNKNOWN is soft only when the person is known to have
      -- written (any channel): else NEVER_WROTE cannot be ruled out (an
      -- unreadable archive included). INBOUND_NOT_NEW is never soft (
      -- the cited inbound is already answered – a stale view of the chat).
      if not (v_soft and v_any_in is not null and v_out->>'error' = 'INBOUND_UNKNOWN') then
        return v_out;
      end if;
      v_soft_w := public.crm_soft_warn(v_soft_w, v_out, null);
    end if;
    v_cur := public.crm_current(v_root);
    v_status := case when v_cur.person_id is not null then coalesce(v_cur.status, 'open')
                     else coalesce(p_facts->>'status', 'open') end;
    -- 6. Closed or postponed.
    if v_status in ('declined', 'no_response') then
      return public.crm_refusal(409, 'PERSON_CLOSED', 'the person is closed',
                                    jsonb_build_object('status', v_status));
    end if;
    if v_status = 'postponed' then
      v_out := public.crm_refusal(409, 'PERSON_POSTPONED', 'the person is postponed',
                                      jsonb_build_object('until', v_cur.status_until));
      if not v_soft then
        return v_out;
      end if;
      v_soft_w := public.crm_soft_warn(v_soft_w, v_out, null);
    end if;
    -- 7. A buyer: client care is another loop, not sales.
    if p_facts->>'status' = 'bought' or public.crm_bought(v_ids, null) then
      return public.crm_refusal(409, 'PERSON_BOUGHT_NO_OUTREACH',
                                    'the person bought: no sales outreach', null);
    end if;
    -- 8. Our reply and the one follow-up were both used – or the follow-up
    -- alone (ONE follow-up to a person who went silent). Every turn of
    -- ours after the person's last message is a follow-up – permits of any rule
    -- and our archived messages sent past the API alike – except the first one
    -- when it answered that message (it was owed: not a «closing» ack).
    if v_turns >= v_pol.max_turns_per_silence
       or v_fu >= v_pol.max_turns_per_silence - 1 then
      v_out := public.crm_refusal(409, 'FOLLOWUP_LIMIT',
                                      'the follow-up after the person''s last message was used',
                                      jsonb_build_object('last_inbound_at', v_any_in,
                                                         'turns_since_inbound', v_turns,
                                                         'followups_since_inbound', v_fu,
                                                         'unfinished_contact_event_ids', v_open));
      if not v_soft then
        return v_out;
      end if;
      v_soft_w := public.crm_soft_warn(v_soft_w, v_out, null);
    end if;
    -- 8b–11: EVERY time-bound rule is evaluated; the
    -- first one refused names the answer (its code, message, details), and
    -- next_allowed_at is the latest time ANY of them allows – their max, then
    -- pulled into the window (its next opening). A cap freeing at 12:00 MSK
    -- tomorrow is never hidden behind tomorrow's 10:00 of OUTSIDE_WINDOW.
    --
    -- 8b. One follow-up per followup_cooldown_days (the «ок»-loop: follow-up →
    -- «ок» → follow-up …), unless the person's last message since our last
    -- follow-up positively needs an answer (v_needs: an unbound AI verdict is no
    -- proof – conservative: never spam). The follow-ups are the
    -- archive's (logged or not) and the permits' it has not got (crm_turns):
    -- a manual answer to a message that needed one is none.
    if v_last_fu > v_cd_from and not coalesce(v_in_after and v_needs, false) then
      v_code := 'FOLLOWUP_LIMIT';
      v_http := 409;
      v_msg := 'one follow-up a person per cooldown: it was used';
      v_details := jsonb_build_object('last_followup_at', v_last_fu,
                                      'cooldown_days', v_pol.followup_cooldown_days,
                                      'last_inbound_at', v_any_in,
                                      'unfinished_contact_event_ids', v_open);
      v_next := v_last_fu + make_interval(days => v_pol.followup_cooldown_days);
      if v_soft then
        v_soft_w := public.crm_soft_warn(v_soft_w,
          public.crm_refusal(v_http, v_code, v_msg, v_details),
          (select w.opens_at from public.crm_window(v_next, v_pol) w));
      end if;
    end if;
    -- 9. Too soon after our last turn.
    if v_turns >= 1 and v_last + make_interval(hours => v_pol.followup_after_hours) > v_now then
      if v_code is null then
        v_code := 'TOO_SOON';
        v_http := 409;
        v_msg := 'too soon after our last message';
        v_details := jsonb_build_object('last_outbound_at', v_last,
                                        'unfinished_contact_event_ids', v_open);
      end if;
      v_next := greatest(v_next, v_last + make_interval(hours => v_pol.followup_after_hours));
      if v_soft then
        v_soft_w := public.crm_soft_warn(v_soft_w,
          public.crm_refusal(409, 'TOO_SOON', 'too soon after our last message',
                                 jsonb_build_object('last_outbound_at', v_last,
                                                    'unfinished_contact_event_ids', v_open)),
          (select w.opens_at from public.crm_window(
             v_last + make_interval(hours => v_pol.followup_after_hours), v_pol) w));
      end if;
    end if;
    -- 10. Outside 10:00–18:00 MSK.
    select * into v_win from public.crm_window(v_now, v_pol);
    if not v_win.open_now then
      if v_code is null then
        v_code := 'OUTSIDE_WINDOW';
        v_http := 422;
        v_msg := 'outside the follow-up window';
        v_details := jsonb_build_object('window', v_policy->'window');
      end if;
      v_next := greatest(v_next, v_win.opens_at);
      if v_soft then
        v_soft_w := public.crm_soft_warn(v_soft_w,
          public.crm_refusal(422, 'OUTSIDE_WINDOW', 'outside the follow-up window',
                                 jsonb_build_object('window', v_policy->'window')),
          v_win.opens_at);
      end if;
    end if;
    -- 11. The key's daily cap of follow-ups, or a turn of ours to this person
    -- within a day (an initiative right after our answer and a «closing» ack).
    -- The cap spans persons: the key's own lock (always after the person's, so
    -- never a deadlock) serialises two reservations of one key to two persons.
    -- A slot frees when enough of the key's follow-ups are 24 h old to leave
    -- fewer than the cap (a lowered cap may need more than the oldest one).
    perform pg_advisory_xact_lock(hashtextextended('crm_key:'
                                                   || coalesce(p_ctx->>'key_name', '-'), 0));
    select count(*) into v_n
      from public.crm_contact_permits p
     where p.key_name = p_ctx->>'key_name' and p.rule = 'followup'
       and public.crm_permit_counts(p) and p.created_at > v_now - interval '24 hours';
    v_cap_at := null;
    if v_n >= v_pol.key_followups_per_day then
      select p.created_at + interval '24 hours' into v_cap_at
        from public.crm_contact_permits p
       where p.key_name = p_ctx->>'key_name' and p.rule = 'followup'
         and public.crm_permit_counts(p) and p.created_at > v_now - interval '24 hours'
       order by p.created_at
       offset v_n - v_pol.key_followups_per_day
       limit 1;
    end if;
    if v_ours > v_now - interval '24 hours' then
      v_cap_at := greatest(v_cap_at, v_ours + interval '24 hours');
    end if;
    if v_cap_at is not null then
      if v_code is null then
        v_code := 'DAILY_CAP';
        v_http := 429;
        v_msg := 'the daily follow-up cap is reached';
        v_details := jsonb_build_object(
          'scope', case when v_n >= v_pol.key_followups_per_day then 'key' else 'person' end);
      end if;
      v_next := greatest(v_next, v_cap_at);
      if v_soft then
        v_soft_w := public.crm_soft_warn(v_soft_w,
          public.crm_refusal(429, 'DAILY_CAP', 'the daily follow-up cap is reached',
                                 jsonb_build_object(
                                   'scope', case when v_n >= v_pol.key_followups_per_day
                                                 then 'key' else 'person' end)),
          (select w.opens_at from public.crm_window(v_cap_at, v_pol) w));
      end if;
    end if;
    -- Strict: the first rule refuses. Soft: every one is a warning above.
    if v_code is not null and not v_soft then
      select w.opens_at into v_next from public.crm_window(v_next, v_pol) w;
      v_details := v_details || jsonb_build_object('next_allowed_at', v_next);
      if v_code = 'DAILY_CAP' then
        v_details := v_details || jsonb_build_object(
          'retry_after_s', greatest(1, ceil(extract(epoch from v_next - v_now))::int));
      end if;
      return public.crm_refusal(v_http, v_code, v_msg, v_details);
    end if;
    -- 12. One follow-up to a silent person: recorded as a follow-up.
    v_rule := 'followup';
    v_purpose := 'followup';
  end if;

  -- the HARD ceiling of soft mode (Telegram spam risk: many people
  -- written to from one account): the distinct persons this key followed up or
  -- wrote to by override within 24 h – every soft initiative, override or not
  --. A person already among them is never stopped (a live dialogue); a
  -- new one past the ceiling is refused, 429 DAILY_CAP. Under the key's lock
  -- (taken again here for an override: re-entrant within the transaction).
  if v_soft and v_rule in ('followup', 'override') then
    perform pg_advisory_xact_lock(hashtextextended('crm_key:'
                                                   || coalesce(p_ctx->>'key_name', '-'), 0));
    select count(*) into v_persons
      from (select distinct p.person_id from public.crm_contact_permits p
             where p.key_name = p_ctx->>'key_name' and p.rule in ('followup', 'override')
               and public.crm_permit_counts(p)
               and p.created_at > v_now - interval '24 hours') x;
    if v_persons >= v_pol.soft_key_persons_per_day and not exists (
        select 1 from public.crm_contact_permits p
         where p.key_name = p_ctx->>'key_name' and p.rule in ('followup', 'override')
           and p.person_id = any (v_ids) and public.crm_permit_counts(p)
           and p.created_at > v_now - interval '24 hours') then
      select x.last_at + interval '24 hours' into v_next
        from (select max(p.created_at) as last_at from public.crm_contact_permits p
               where p.key_name = p_ctx->>'key_name' and p.rule in ('followup', 'override')
                 and public.crm_permit_counts(p)
                 and p.created_at > v_now - interval '24 hours'
               group by p.person_id) x
       order by x.last_at
       offset v_persons - v_pol.soft_key_persons_per_day
       limit 1;
      select w.opens_at into v_next from public.crm_window(v_next, v_pol) w;
      return public.crm_refusal(429, 'DAILY_CAP',
                                    'the key reached its daily ceiling of persons written to',
                                    jsonb_build_object(
                                      'scope', 'key_ceiling',
                                      'ceiling', v_pol.soft_key_persons_per_day,
                                      'next_allowed_at', v_next,
                                      'retry_after_s',
                                      greatest(1, ceil(extract(epoch from v_next - v_now))::int)));
    end if;
  end if;

  v_expires := v_now + make_interval(mins => v_pol.reserve_minutes);
  -- a soft follow-up is not clipped to the window it may override.
  if v_rule = 'followup' and not v_soft then
    select least(v_expires, w.closes_at) into v_expires from public.crm_window(v_now, v_pol) w;
  end if;
  if exists (select 1 from public.crm_contact_permits p
              where p.person_id = any (v_ids) and p.text_sha256 = v_sha
                and public.crm_permit_counts(p)
                and p.created_at > v_now - make_interval(hours => v_pol.duplicate_hours)) then
    v_warn := '["DUPLICATE_TEXT"]'::jsonb;
    -- soft mode – the same text while the earlier permit with
    -- it is unfinished (reserved / expired and not read past) or minutes old
    -- (within reserve_minutes) is a double send: refused. PATCH it failed (or
    -- wait) to resend; an older finished one stays a warning.
    if v_soft then
      select p.reserved_event_id, p.state into v_dup
        from public.crm_contact_permits p
       where p.person_id = any (v_ids) and p.text_sha256 = v_sha
         and public.crm_permit_counts(p)
         and (p.state in ('reserved', 'expired')
              or p.created_at > v_now - make_interval(mins => v_pol.reserve_minutes))
       order by p.created_at desc
       limit 1;
      if found then
        return public.crm_refusal(409, 'DUPLICATE_TEXT',
                                      'the same text to this person is unfinished or minutes old',
                                      jsonb_build_object('contact_event_id', v_dup.reserved_event_id,
                                                         'state', v_dup.state,
                                                         'reserve_minutes', v_pol.reserve_minutes));
      end if;
    end if;
  end if;
  -- soft – the overridden rules (check order), then the plain warnings.
  v_over := (select coalesce(jsonb_agg(w->'code' order by o), '[]'::jsonb)
               from jsonb_array_elements(v_soft_w) with ordinality t(w, o));
  if v_soft then
    if jsonb_array_length(v_warn) > 0 then
      v_soft_w := v_soft_w || jsonb_build_array(jsonb_build_object(
        'code', 'DUPLICATE_TEXT', 'message', 'the same text went to this person recently'));
    end if;
    if jsonb_array_length(v_over) > 0 and nullif(p_req->>'override_reason', '') is null then
      v_soft_w := v_soft_w || jsonb_build_array(jsonb_build_object(
        'code', 'OVERRIDE_REASON_MISSING',
        'message', 'rules were overridden without override_reason: pass it next time'));
    end if;
    v_warn := (select coalesce(jsonb_agg(w->'code' order by o), '[]'::jsonb)
                 from jsonb_array_elements(v_soft_w) with ordinality t(w, o));
  end if;
  v_event := public.crm_contact_event(
    v_root, 'contact_reserved', p_ctx,
    jsonb_build_object('purpose', v_purpose, 'rule', v_rule, 'parts', v_parts,
                       'media', v_media,
                       'requested_purpose', p_req->>'purpose',
                       'override', case when v_override then true end,
                       'override_reason', p_req->>'override_reason',
                       'evidence_msg_id', (p_req #>> '{evidence,msg_id}')::bigint,
                       'warnings', case when jsonb_array_length(v_warn) > 0 then v_warn end,
                       -- absent for a strict reservation (its payload unchanged).
                       'mode', case when v_soft then 'soft' end,
                       'overridden_rules', case when v_soft then v_over end),
    v_channel, v_sha, (p_req #>> '{evidence,chat_tg_id}')::bigint,
    (p_req #>> '{evidence,msg_id}')::bigint, v_now);
  insert into public.crm_contact_permits (person_id, key_name, purpose, rule, channel,
                                              text_sha256, parts, note, override_reason,
                                              evidence_chat_tg_id, evidence_msg_id,
                                              reserved_event_id, created_at, expires_at,
                                              inbound_at, media, overridden_rules)
  values (v_root, left(coalesce(p_ctx->>'key_name', '-'), 80), v_purpose, v_rule, v_channel,
          v_sha, v_parts, left(p_req->>'note', 200), left(p_req->>'override_reason', 300),
          case when v_ev then (p_req #>> '{evidence,chat_tg_id}')::bigint end,
          case when v_ev then (p_req #>> '{evidence,msg_id}')::bigint end,
          v_event, v_now, v_expires, v_in_at, v_media,
          case when v_soft then array(select jsonb_array_elements_text(v_over)) end)
  returning * into v_permit;
  return public.crm_idem_put(p_ctx, jsonb_build_object('http', 201, 'body',
    public.crm_permit_json(v_permit)
    || case when v_soft
            then jsonb_build_object('rule', v_rule, 'warnings', v_soft_w, 'policy', v_policy,
                                    'send_allowed', true, 'overridden_rules', v_over,
                                    'override_reason', v_permit.override_reason)
            else jsonb_build_object('rule', v_rule, 'warnings', v_warn, 'policy', v_policy) end));
end
$_$;

CREATE FUNCTION public.crm_soft_warn(p_list jsonb, p_refusal jsonb, p_next timestamp with time zone) RETURNS jsonb
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select case
    when exists (select 1 from jsonb_array_elements(p_list) w
                  where w->>'code' = p_refusal->>'error') then p_list
    else p_list || jsonb_build_array(jsonb_strip_nulls(jsonb_build_object(
           'code', p_refusal->>'error', 'message', p_refusal->>'message',
           'details', p_refusal->'details', 'next_allowed_at', p_next)))
  end;
$$;

CREATE FUNCTION public.crm_this_send(p public.crm_contact_permits, p_at timestamp with time zone) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select p_at is not null and p_at >= date_trunc('second', p.created_at)
     and (p.inbound_at is null or p_at >= p.inbound_at);
$$;

CREATE FUNCTION public.crm_turn_media() RETURNS jsonb
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select '["voice"]'::jsonb;
$$;

CREATE FUNCTION public.crm_turns(p_people uuid[], p_chats bigint[], p_grp text, p_from timestamp with time zone, p_tg_in timestamp with time zone, p_tg_out timestamp with time zone, p_last_ack boolean, OUT turns integer, OUT turns_grp integer, OUT followups integer, OUT last_at timestamp with time zone, OUT last_turn_at timestamp with time zone, OUT last_fu_at timestamp with time zone, OUT in_after_fu boolean) RETURNS record
    LANGUAGE plpgsql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  r          record;
  v_start    timestamptz;
  v_grp      text;
  v_parts    int := 0;
  v_cap      int := 0;
  v_permit   boolean := false;
  v_in       boolean := false;
  v_grp_in   boolean := false;
  v_pending  boolean := false;
  v_ack      boolean := false;
  v_fu       boolean;
  v_first_at timestamptz;
  v_first_fu boolean := false;
  v_rest_fu  timestamptz;
  v_fu_prev  timestamptz;
begin
  turns := 0;
  turns_grp := 0;
  for r in
    with dm as (
      select d.chat_tg_id, d.msg_id, d.author, d.sent_at,
             last_value(d.author) over (partition by d.chat_tg_id, d.sent_at order by d.msg_id
                                        rows between unbounded preceding
                                                 and unbounded following) as sec_last
        from public.crm_dm_messages d
       where d.chat_tg_id = any (p_chats) and d.sent_at >= p_from
         and d.author in ('lead', 'founder'))
    select x.* from (
      -- an archived message of ours opens a turn of up to 2
      -- parts – or of as many parts as the confirmed founder_dm permit claiming
      -- it really claims (cardinality(msg_ids), never the declared parts: a part
      -- 3 dropped by crm_part3_drop is a turn of its own, ); a
      -- confirmed permit is no row below: its archived parts are the turn.
      select dm.sent_at as at, dm.sent_at as k, case when dm.sec_last = 'lead' then 1 else 0 end
               as rk, dm.chat_tg_id as chat, dm.msg_id as msg, dm.author = 'lead' as is_in,
             'tg'::text as grp, false as is_permit,
             case when dm.author = 'founder' then greatest(2, coalesce(
               (select max(cardinality(p.msg_ids)) from public.crm_contact_permits p
                 where p.person_id = any (p_people) and p.channel = 'founder_dm'
                   and p.state = 'confirmed' and p.chat_tg_id = dm.chat_tg_id
                   and dm.msg_id = any (p.msg_ids)), 2)) else 1 end as parts
        from dm
      union all
      select p_tg_in, p_tg_in, 2, null, null, true, 'tg', false, 1
       where p_tg_in >= p_from
         and p_tg_in > coalesce((select max(d.sent_at) from public.crm_dm_messages d
                                  where d.chat_tg_id = any (p_chats) and d.author = 'lead'),
                                '-infinity')
      union all
      select p_tg_out, p_tg_out, -1, null, null, false, 'tg', false, 2
       where p_tg_out >= p_from
         and p_tg_out > coalesce((select max(d.sent_at) from public.crm_dm_messages d
                                   where d.chat_tg_id = any (p_chats) and d.author = 'founder'),
                                 '-infinity')
      union all
      select t.at,
             case when t.grp <> 'tg' or t.inbound_at >= date_trunc('second', t.at) then t.at
                  else date_trunc('second', t.at) - interval '1 microsecond' end,
             0, null, null, false, t.grp, true, t.parts
        from (select coalesce(p.sent_at, p.created_at) as at, p.inbound_at, p.parts::int as parts,
                     case when p.channel in ('founder_dm', 'crm_bot') then 'tg'
                          else p.channel end as grp
                from public.crm_contact_permits p
               where p.person_id = any (p_people) and public.crm_permit_counts(p)
                 and p.rule <> 'outbox'
                 and coalesce(p.sent_at, p.created_at) >= p_from
                 and not (p.channel = 'founder_dm' and p.state = 'confirmed')) t
      union all
      select e.created_at, e.created_at, 2, null, null, true, e.channel, false, 1
        from public.crm_events e
       where e.person_id = any (p_people) and e.kind = 'contact_inbound'
         and e.created_at >= p_from) x
     order by x.k, x.rk, x.chat nulls first, x.msg nulls first
  loop
    if r.is_in then
      -- An inbound closes the segment of our turns since the previous one.
      v_fu_prev := greatest(v_fu_prev, case when v_first_fu then v_first_at end, v_rest_fu);
      v_first_at := null;
      v_first_fu := false;
      v_rest_fu := null;
      v_ack := r.chat is not null and public.crm_acked(r.chat, r.msg, r.at);
      v_pending := true;
      v_in := true;
      v_start := null;
      turns := 0;
      last_at := null;
      if r.grp = p_grp then
        turns_grp := 0;
        v_grp_in := true;
      end if;
      continue;
    end if;
    if v_start is not null and r.grp = v_grp and r.at - v_start <= interval '2 minutes'
       and ((r.is_permit and not v_permit) or (not r.is_permit and v_parts < v_cap)) then
      -- A part of the current turn.
      if r.is_permit then
        v_permit := true;
        v_cap := greatest(v_cap, r.parts);
      else
        v_parts := v_parts + 1;
      end if;
    else
      turns := turns + 1;
      if v_grp_in and r.grp = p_grp then
        turns_grp := turns_grp + 1;
      end if;
      v_start := r.at;
      v_grp := r.grp;
      v_permit := r.is_permit;
      v_parts := case when r.is_permit then 0 else 1 end;
      -- an archived opener carries its cap (2, or its confirmed permit's).
      v_cap := r.parts;
      v_fu := not (v_pending and not v_ack);
      if v_pending then
        v_first_at := r.at;
        v_first_fu := v_fu;
      else
        v_rest_fu := greatest(v_rest_fu, r.at);
      end if;
      v_pending := false;
    end if;
    last_at := greatest(last_at, r.at);
    last_turn_at := greatest(last_turn_at, r.at);
  end loop;
  -- The latest inbound's verdict is the caller's (bound to the latest message,
  -- the rule /debts shows): its first turn after it is an answer unless an ack.
  if v_in and v_first_at is not null then
    v_first_fu := coalesce(p_last_ack, false);
  end if;
  followups := case when v_in then turns - case when v_first_at is not null and not v_first_fu
                                                then 1 else 0 end
                    else turns end;
  last_fu_at := greatest(v_fu_prev, case when v_first_fu then v_first_at end, v_rest_fu);
  in_after_fu := v_in and not v_first_fu and v_rest_fu is null;
end
$$;

CREATE FUNCTION public.crm_unlogged_mark_mine(p_chat bigint, p_msg bigint, p_ctx jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_row     public.crm_unlogged;
  v_changed boolean := false;
  v_no      jsonb := public.crm_agent_actor_refusal(p_ctx);
begin
  if v_no is not null then
    return v_no;
  end if;
  if nullif(p_ctx->>'actor', '') is null then
    return public.crm_refusal(403, 'FOUNDER_KEY_REQUIRED', 'the owner''s key is required',
                                  null);
  end if;
  select * into v_row from public.crm_unlogged
   where chat_tg_id = p_chat and msg_id = p_msg;
  if not found then
    return public.crm_refusal(404, 'UNLOGGED_NOT_FOUND', 'no such unlogged outbound', null);
  end if;
  -- the person's lock of the finish / reconcile (the order of every
  -- claim: person lock, then the row), then the row and the permits read again –
  -- a claim in flight is waited for and seen.
  perform public.crm_lock(coalesce(public.crm_person_root(v_row.person_id), v_row.person_id));
  select * into v_row from public.crm_unlogged where id = v_row.id for update;
  if not found then
    return public.crm_refusal(404, 'UNLOGGED_NOT_FOUND', 'no such unlogged outbound', null);
  end if;
  -- A permit names this very message (its msg_ids) but has not closed the row
  -- yet: an agent's logged send, never the owner's.
  if v_row.origin = 'permit'
     or exists (select 1 from public.crm_contact_permits p
                 where p.channel = 'founder_dm' and p.chat_tg_id = v_row.chat_tg_id
                   and v_row.msg_id = any (p.msg_ids)) then
    return public.crm_refusal(409, 'UNLOGGED_CLAIMED',
                                  'a contact permit claims this message: an agent''s send',
                                  jsonb_build_object('resolved_by', v_row.resolved_by));
  end if;
  if v_row.origin <> 'owner' then
    update public.crm_unlogged
       set origin = 'owner', origin_set_at = now(), origin_set_by = left(p_ctx->>'actor', 80),
           resolved_at = coalesce(resolved_at, now())
     where id = v_row.id
    returning * into v_row;
    v_changed := true;
  end if;
  return jsonb_build_object('http', 200, 'body', jsonb_build_object(
    'id', v_row.id,
    'person_id', coalesce(public.crm_person_root(v_row.person_id), v_row.person_id),
    'chat_tg_id', v_row.chat_tg_id, 'msg_id', v_row.msg_id, 'sent_at', v_row.sent_at,
    'origin', v_row.origin, 'origin_set_at', v_row.origin_set_at,
    'resolved_at', v_row.resolved_at, 'changed', v_changed));
end
$$;

CREATE FUNCTION public.crm_unlogged_open(p_after_at timestamp with time zone, p_after_id bigint, p_limit integer) RETURNS jsonb
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select jsonb_build_object(
    'total', (select count(*) from public.crm_unlogged u where u.resolved_at is null),
    'rows', coalesce((
      select jsonb_agg(to_jsonb(x) order by x.sent_at, x.id)
        from (select u.id, coalesce(public.crm_person_root(u.person_id), u.person_id) as person_id,
                     u.chat_tg_id, u.msg_id, u.sent_at
                from public.crm_unlogged u
               where u.resolved_at is null
                 and (p_after_at is null
                      or (u.sent_at, u.id) > (p_after_at, coalesce(p_after_id, 0)))
               order by u.sent_at, u.id
               limit greatest(1, least(coalesce(p_limit, 1), 1001))) x), '[]'::jsonb));
$$;

CREATE FUNCTION public.crm_unlogged_origin_stamp() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
begin
  if new.resolved_by is not null and new.resolved_by is distinct from old.resolved_by then
    new.origin := 'permit';
    -- The claim's time: the resolved_at when the claim closes the row, now()
    -- when the row was closed before (an owner mark).
    new.origin_set_at := case when new.resolved_at is distinct from old.resolved_at
                              then coalesce(new.resolved_at, now()) else now() end;
    new.origin_set_by := null;
  end if;
  return new;
end
$$;

CREATE FUNCTION public.crm_unlogged_permit_claim() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
begin
  if new.channel = 'founder_dm' and new.chat_tg_id is not null
     and cardinality(new.msg_ids) > 0 then
    update public.crm_unlogged u
       set resolved_by = new.id
     where u.chat_tg_id = new.chat_tg_id and u.msg_id = any (new.msg_ids)
       and u.origin = 'owner' and u.resolved_by is null;
  end if;
  return null;
end
$$;

CREATE FUNCTION public.crm_window(p_at timestamp with time zone, p_policy public.crm_policy, OUT open_now boolean, OUT opens_at timestamp with time zone, OUT closes_at timestamp with time zone) RETURNS record
    LANGUAGE plpgsql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_local timestamp := p_at at time zone p_policy.timezone;
  v_day   date := v_local::date;
begin
  open_now := v_local::time >= p_policy.window_start and v_local::time < p_policy.window_end;
  if open_now then
    opens_at := p_at;
    closes_at := (v_day + p_policy.window_end) at time zone p_policy.timezone;
  elsif v_local::time < p_policy.window_start then
    opens_at := (v_day + p_policy.window_start) at time zone p_policy.timezone;
  else
    opens_at := (v_day + 1 + p_policy.window_start) at time zone p_policy.timezone;
  end if;
end
$$;
