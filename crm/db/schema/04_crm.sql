-- Functions: status, notes, tags, promises, next actions, chats, idempotency.
-- Schema dump (pg_dump --schema-only). Plain PostgreSQL 16+.
set client_encoding = 'UTF8';
set standard_conforming_strings = on;
set check_function_bodies = false;
set client_min_messages = warning;

CREATE FUNCTION public.crm_accompaniment_by_chat(p_chat bigint) RETURNS jsonb
    LANGUAGE plpgsql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_title   text;
  v_owner   jsonb;
  v_root    uuid;
  v_members jsonb;
  v_active  boolean;
begin
  if p_chat is null or p_chat >= -1000000000000 then
    raise exception 'crm_accompaniment_by_chat: chat_id must be a supergroup id (-100...)'
      using errcode = '22023';
  end if;
  if not exists (select 1 from public.crm_accompaniment_chats a where a.chat_id = p_chat) then
    return null;
  end if;
  select a.title, a.status = 'active' into v_title, v_active
    from public.crm_accompaniment_chats a
   where a.chat_id = p_chat
   order by (a.status = 'active') desc, a.linked_at desc, a.id desc
   limit 1;
  select coalesce(public.crm_person_root(a.person_id), a.person_id),
         jsonb_build_object('person_id', coalesce(public.crm_person_root(a.person_id),
                                                  a.person_id),
                            'linked_at', a.linked_at)
    into v_root, v_owner
    from public.crm_accompaniment_chats a
   where a.chat_id = p_chat and a.status = 'active' and a.role = 'owner'
   limit 1;
  select coalesce(jsonb_agg(jsonb_build_object('person_id', m.root, 'linked_at', m.linked_at)
                            order by m.linked_at, m.root), '[]'::jsonb)
    into v_members
    from (select coalesce(public.crm_person_root(a.person_id), a.person_id) as root,
                 min(a.linked_at) as linked_at
            from public.crm_accompaniment_chats a
           where a.chat_id = p_chat and a.status = 'active' and a.role = 'member'
           group by 1) m
   where m.root is distinct from v_root;
  return jsonb_build_object('chat_id', p_chat, 'title', v_title,
                            'status', case when v_active then 'active' else 'removed' end,
                            'owner', v_owner, 'members', v_members);
end
$$;

CREATE FUNCTION public.crm_accompaniment_json(p_root uuid) RETURNS jsonb
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  with c as (
    select public.crm_closure(p_root) as ids
  ), act as (
    select a.*
      from public.crm_accompaniment_chats a, c
     where a.person_id = any (c.ids) and a.status = 'active'
  )
  select case
    when p_root is null then null
    when (select count(distinct chat_id) from act) > 1 then
      jsonb_build_object('chat_id', null, 'title', null, 'status', 'conflict', 'role', null,
                         'chat_ids', (select jsonb_agg(distinct chat_id order by chat_id)
                                        from act))
    when exists (select 1 from act) then
      (select jsonb_build_object('chat_id', a.chat_id, 'title', a.title, 'status', 'active',
                                 'role', case when bool_or(a.role = 'owner') over ()
                                              then 'owner' else 'member' end)
         from act a
        order by (a.person_id = p_root) desc, a.linked_at desc, a.id desc
        limit 1)
    else
      (select jsonb_build_object('chat_id', a.chat_id, 'title', a.title, 'status', 'removed',
                                 'role', a.role)
         from public.crm_accompaniment_chats a, c
        where a.person_id = any (c.ids)
        order by a.removed_at desc nulls last, a.id desc
        limit 1)
  end;
$$;

CREATE FUNCTION public.crm_accompaniment_of(p_people jsonb) RETURNS jsonb
    LANGUAGE plpgsql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $_$
declare
  v_out jsonb := '{}'::jsonb;
  v_el  jsonb;
  v_id  uuid;
begin
  if jsonb_typeof(p_people) is distinct from 'array' or jsonb_array_length(p_people) > 500 then
    raise exception 'crm_accompaniment_of: a json array of at most 500 person ids'
      using errcode = '22023';
  end if;
  for v_el in select e from jsonb_array_elements(p_people) e
  loop
    if jsonb_typeof(v_el) <> 'string'
       or (v_el #>> '{}') !~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' then
      raise exception 'crm_accompaniment_of: a person id is not a uuid'
        using errcode = '22023';
    end if;
    v_id := (v_el #>> '{}')::uuid;
    v_out := v_out || jsonb_build_object(
      v_id::text, public.crm_accompaniment_json(public.crm_person_root(v_id)));
  end loop;
  return v_out;
end
$_$;

CREATE FUNCTION public.crm_add_note(p_person uuid, p_req jsonb, p_ctx jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_hit   jsonb;
  v_root  uuid;
  v_body  text := p_req->>'body';
  v_kind  text := coalesce(p_req->>'kind', 'general');
  v_fix   bigint := (p_req->>'corrects')::bigint;
  v_id    bigint;
  v_at    timestamptz;
begin
  if coalesce(btrim(v_body), '') = '' or char_length(v_body) > 2000
     or v_kind not in ('general', 'pay_terms', 'objection', 'summary') then
    raise exception 'crm_add_note: bad arguments' using errcode = '22023';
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
  if v_fix is not null and not exists (
      select 1 from public.crm_events e
       where e.id = v_fix and e.kind = 'note_added'
         and e.person_id = any (public.crm_closure(v_root))) then
    return public.crm_refusal(404, 'NOTE_NOT_FOUND', 'the corrected note is not found', null);
  end if;
  v_id := public.crm_event(v_root, 'note_added', p_ctx,
                               jsonb_build_object('note_kind', v_kind, 'corrects', v_fix), v_body);
  select created_at into v_at from public.crm_events where id = v_id;
  return public.crm_idem_put(p_ctx, jsonb_build_object('http', 201, 'body',
    jsonb_build_object('person_id', v_root, 'note_id', v_id, 'at', v_at)));
end
$$;

CREATE FUNCTION public.crm_add_promise(p_person uuid, p_req jsonb, p_ctx jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_hit     jsonb;
  v_root    uuid;
  v_row     public.crm_promises;
  v_event   bigint;
  v_version bigint;
  v_kind    text := p_req->>'kind';
  v_source  text := case p_ctx->>'actor_kind' when 'founder' then 'founder' else 'agent' end;
begin
  if v_kind is null or v_kind not in ('pay', 'decide', 'reply') then
    raise exception 'crm_add_promise: bad arguments' using errcode = '22023';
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
  insert into public.crm_promises (person_id, kind, due_date, amount_minor, currency,
                                       order_id, source, evidence_chat_tg_id, evidence_msg_id,
                                       set_by)
  values (v_root, v_kind, (p_req->>'due_date')::date, (p_req->>'amount_minor')::bigint,
          p_req->>'currency', (p_req->>'order_id')::uuid, v_source,
          (p_req->'evidence_msg'->>'chat_tg_id')::bigint,
          (p_req->'evidence_msg'->>'msg_id')::bigint, left(p_ctx->>'actor', 80))
  returning * into v_row;
  v_event := public.crm_event(v_root, 'promise_added', p_ctx,
    jsonb_build_object('promise_id', v_row.id, 'kind', v_kind, 'due_date', v_row.due_date,
                       'amount_minor', v_row.amount_minor, 'currency', v_row.currency,
                       'order_id', v_row.order_id),
    null, v_row.evidence_chat_tg_id, v_row.evidence_msg_id);
  update public.crm_promises set event_id = v_event where id = v_row.id
  returning * into v_row;
  v_version := public.crm_bump(v_root, (p_ctx->>'founder_tg')::bigint);
  return public.crm_idem_put(p_ctx, jsonb_build_object('http', 201, 'body',
    jsonb_build_object('person_id', v_root, 'promise', public.crm_promise_json(v_row),
                       'version', v_version, 'event_id', v_event)));
end
$$;

CREATE FUNCTION public.crm_append_only() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
begin
  raise exception '% is append-only', tg_table_name using errcode = '42501';
end
$$;

CREATE FUNCTION public.crm_audit_add(p_row jsonb) RETURNS jsonb
    LANGUAGE sql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  insert into public.crm_audit (key_name, method, route, person_id, status, error_code,
                                    request_id, latency_ms)
  values (left(p_row->>'key_name', 80), left(coalesce(p_row->>'method', '-'), 10),
          left(coalesce(p_row->>'route', '-'), 120), (p_row->>'person_id')::uuid,
          coalesce((p_row->>'status')::int, 0), left(p_row->>'error_code', 64),
          left(p_row->>'request_id', 64), (p_row->>'latency_ms')::int)
  returning jsonb_build_object('id', id);
$$;

CREATE FUNCTION public.crm_backfill(p_founder_tg bigint, p_after text DEFAULT NULL::text, p_limit integer DEFAULT 100) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_links    text[];
  v_apps     uuid[];
  v_roots    uuid[];
  v_root     uuid;
  v_state    int := 0;
  v_unknown  int := 0;
  v_resynced int := 0;
  v_notes    int := 0;
  v_promises int := 0;
  v_p        record;
  v_event    bigint;
  v_ai       jsonb := jsonb_build_object('actor', 'backfill', 'actor_kind', 'ai');
  v_div      jsonb;
begin
  if p_limit is null or p_limit not between 1 and 1000 then
    raise exception 'crm_backfill: p_limit 1..1000' using errcode = '22023';
  end if;
  select coalesce(array_agg(l.source_id order by l.source_id), '{}'::text[]) into v_links
    from (select l.source_id from public.crm_person_links l
           where l.source_table = 'crm_applications'
             and (p_after is null or l.source_id > p_after)
           order by l.source_id
           limit p_limit) l;
  v_apps := array(select x::uuid from unnest(v_links) x);
  select coalesce(array_agg(distinct public.crm_person_root(l.person_id)), '{}'::uuid[])
    into v_roots
    from public.crm_person_links l
   where l.source_table = 'crm_applications' and l.source_id = any (v_links);

  for v_root in select r from unnest(v_roots) r where r is not null order by 1
  loop
    perform public.crm_lock(v_root);
    if public.crm_seed(v_root, p_founder_tg) then
      v_state := v_state + 1;
      if (select s.status_source from public.crm_state s where s.person_id = v_root)
         = 'unknown' then
        v_unknown := v_unknown + 1;
      end if;
    elsif public.crm_resync(v_root, p_founder_tg) then
      v_resynced := v_resynced + 1;
    end if;
  end loop;

  with ins as (
    insert into public.crm_events (person_id, kind, actor, actor_kind, body, payload,
                                       source_key, created_at)
    select public.crm_person_root(l.person_id), 'note_added',
           coalesce('tg:' || a.manual_note_by::text, 'founder'),
           case when a.manual_note_by is null or a.manual_note_by = p_founder_tg then 'founder'
                else 'agent' end,
           left(a.manual_note, 2000),
           jsonb_build_object('note_kind', 'general', 'source', 'manual_note',
                              'application_id', a.id, 'backfilled', true),
           'manual_note:' || a.id::text || ':'
             || coalesce(to_char(a.manual_note_at at time zone 'UTC', 'YYYYMMDD"T"HH24MISSUS'),
                         'none') || ':' || md5(a.manual_note),
           coalesce(a.manual_note_at, now())
      from public.crm_applications a
      join public.crm_person_links l
        on l.source_table = 'crm_applications' and l.source_id = a.id::text
     where a.id = any (v_apps) and a.manual_note is not null and btrim(a.manual_note) <> ''
       and public.crm_person_root(l.person_id) is not null
    on conflict (source_key) do nothing
    returning 1
  )
  select count(*) into v_notes from ins;

  -- One statement cannot update a row it inserted in another CTE: a loop.
  for v_p in
    insert into public.crm_promises (person_id, kind, due_date, source, set_by, backfill_key,
                                         created_at)
    select public.crm_person_root(l.person_id), 'pay', a.ai_pay_by, 'ai', 'backfill',
           'ai_pay:' || a.id::text, coalesce(a.ai_updated_at, now())
      from public.crm_applications a
      join public.crm_person_links l
        on l.source_table = 'crm_applications' and l.source_id = a.id::text
     where a.id = any (v_apps) and a.ai_pay_later is true
       and public.crm_person_root(l.person_id) is not null
    on conflict (backfill_key) do nothing
    returning id, person_id, due_date, backfill_key, created_at
  loop
    v_event := public.crm_event(v_p.person_id, 'promise_added', v_ai,
      jsonb_build_object('promise_id', v_p.id, 'kind', 'pay', 'due_date', v_p.due_date,
                         'backfilled', true),
      null, null, null, v_p.backfill_key, v_p.created_at);
    update public.crm_promises set event_id = v_event where id = v_p.id;
    v_promises := v_promises + 1;
  end loop;

  with d as (
    select r.root
      from unnest(v_roots) r(root)
      join public.crm_applications a
        on a.id = any (public.crm_link_ids(public.crm_closure(r.root),
                                               'crm_applications'))
     where r.root is not null
     group by 1
    having count(distinct coalesce(a.lead_status, 'open')) > 1
  )
  select jsonb_build_object('count', count(*),
                            'person_ids', coalesce(jsonb_agg(root order by root), '[]'::jsonb))
    into v_div from d;

  return jsonb_build_object('states', v_state, 'unknown_source', v_unknown,
                            'resynced', v_resynced, 'notes', v_notes, 'promises', v_promises,
                            'divergent', v_div, 'batch', cardinality(v_links),
                            'next', case when cardinality(v_links) = p_limit
                                         then v_links[cardinality(v_links)] end);
end
$$;

CREATE FUNCTION public.crm_bought(p_people uuid[], p_application uuid) RETURNS boolean
    LANGUAGE plpgsql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  -- Read once (not per order row): the ids by the links' person index.
  v_orders  uuid[] := public.crm_link_ids(p_people, 'crm_orders');
  v_apps    uuid[] := public.crm_link_ids(p_people, 'crm_applications')
                      || case when p_application is null then '{}'::uuid[]
                              else array[p_application] end;
  v_members uuid[] := public.crm_link_ids(p_people, 'crm_order_members');
begin
  return exists (select 1 from public.crm_orders o
                  where o.id = any (v_orders)
                    and o.status in ('paid', 'fulfilled', 'partially_paid', 'comp'))
      or exists (select 1 from public.crm_orders o
                  where o.application_id = any (v_apps)
                    and o.status in ('paid', 'fulfilled', 'partially_paid', 'comp'))
      or exists (select 1 from public.crm_order_members m
                   join public.crm_orders o on o.id = m.order_id
                  where m.removed_at is null
                    and (m.id = any (v_members) or m.application_id = any (v_apps))
                    and o.status in ('paid', 'fulfilled', 'partially_paid', 'comp'));
end
$$;

CREATE FUNCTION public.crm_bump(p_root uuid, p_founder_tg bigint) RETURNS bigint
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_cur public.crm_state;
  v_version bigint;
begin
  perform public.crm_seed(p_root, p_founder_tg);
  v_cur := public.crm_current(p_root);
  v_version := coalesce(v_cur.version, 0) + 1;
  v_cur.person_id := p_root;
  v_cur.version := v_version;
  v_cur.updated_at := now();
  insert into public.crm_state select (v_cur).*
  on conflict (person_id) do update set version = excluded.version,
                                        updated_at = excluded.updated_at;
  return v_version;
end
$$;

CREATE FUNCTION public.crm_close_next_action(p_id bigint, p_req jsonb, p_ctx jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_hit     jsonb;
  v_state   text := p_req->>'state';
  v_row     public.crm_next_actions;
  v_root    uuid;
  v_event   bigint;
  v_version bigint;
begin
  if v_state is null or v_state not in ('done', 'cancelled') then
    raise exception 'crm_close_next_action: bad arguments' using errcode = '22023';
  end if;
  v_hit := public.crm_idem_get(p_ctx);
  if v_hit is not null then
    return v_hit;
  end if;
  select * into v_row from public.crm_next_actions where id = p_id;
  if not found then
    return public.crm_refusal(404, 'NEXT_ACTION_NOT_FOUND', 'next action not found', null);
  end if;
  v_root := coalesce(public.crm_person_root(v_row.person_id), v_row.person_id);
  perform public.crm_lock(v_root);
  select * into v_row from public.crm_next_actions where id = p_id for update;
  if v_row.state = v_state then
    return public.crm_idem_put(p_ctx, jsonb_build_object('http', 200, 'body',
      jsonb_build_object('person_id', v_root, 'next_action', public.crm_next_action_json(v_row),
                         'changed', false, 'version', coalesce((public.crm_current(v_root)).version, 0),
                         'event_id', null)));
  end if;
  if v_row.state <> 'open' then
    return public.crm_refusal(409, 'NEXT_ACTION_CLOSED', 'the next action is already closed',
                                  jsonb_build_object('state', v_row.state));
  end if;
  update public.crm_next_actions
     set state = v_state, closed_at = now(), closed_by = left(p_ctx->>'actor', 80)
   where id = p_id
  returning * into v_row;
  v_event := public.crm_event(v_root, 'next_action_done', p_ctx,
    jsonb_build_object('next_action_id', p_id, 'state', v_state));
  v_version := public.crm_bump(v_root, (p_ctx->>'founder_tg')::bigint);
  return public.crm_idem_put(p_ctx, jsonb_build_object('http', 200, 'body',
    jsonb_build_object('person_id', v_root, 'next_action', public.crm_next_action_json(v_row),
                       'changed', true, 'version', v_version, 'event_id', v_event)));
end
$$;

CREATE FUNCTION public.crm_closure(p_root uuid) RETURNS uuid[]
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  with recursive c (id, depth) as (
    select p_root, 0 where p_root is not null
    union
    select p.id, c.depth + 1
      from public.crm_people p join c on p.merged_into = c.id
     where c.depth < 32
  )
  select coalesce(array_agg(distinct id), array[]::uuid[]) from c;
$$;

CREATE FUNCTION public.crm_current(p_root uuid) RETURNS public.crm_state
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select s.*
    from public.crm_state s
   where s.person_id = any (public.crm_closure(p_root))
   order by (s.person_id = p_root) desc, s.updated_at desc
   limit 1;
$$;

CREATE FUNCTION public.crm_event(p_person uuid, p_kind text, p_ctx jsonb, p_payload jsonb, p_body text DEFAULT NULL::text, p_chat bigint DEFAULT NULL::bigint, p_msg bigint DEFAULT NULL::bigint, p_source_key text DEFAULT NULL::text, p_at timestamp with time zone DEFAULT NULL::timestamp with time zone) RETURNS bigint
    LANGUAGE sql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  insert into public.crm_events (person_id, kind, actor, actor_kind, body, payload,
                                     ref_chat_tg_id, ref_msg_id, idempotency_key, request_id,
                                     source_key, created_at)
  values (p_person, p_kind, left(coalesce(p_ctx->>'actor', 'system'), 80),
          coalesce(p_ctx->>'actor_kind', 'system'), p_body,
          jsonb_strip_nulls(coalesce(p_payload, '{}'::jsonb)), p_chat, p_msg,
          nullif(p_ctx->>'idem_key', ''), nullif(p_ctx->>'request_id', ''), p_source_key,
          coalesce(p_at, now()))
  returning id;
$$;

CREATE FUNCTION public.crm_idem_get(p_ctx jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_row public.crm_idempotency;
begin
  if coalesce(p_ctx->>'idem_key', '') = '' then
    return null;
  end if;
  if not pg_try_advisory_xact_lock(hashtextextended(
      'crm_idem:' || (p_ctx->>'key_name') || ':' || (p_ctx->>'idem_key'), 0)) then
    return public.crm_refusal(409, 'IDEMPOTENCY_IN_PROGRESS',
                                  'a request with this Idempotency-Key is still running', null);
  end if;
  select * into v_row from public.crm_idempotency
   where key_name = p_ctx->>'key_name' and idem_key = p_ctx->>'idem_key';
  if not found then
    return null;
  end if;
  if v_row.created_at < now() - interval '7 days' then
    delete from public.crm_idempotency
     where key_name = v_row.key_name and idem_key = v_row.idem_key;
    return null;
  end if;
  if v_row.body_sha256 <> coalesce(p_ctx->>'body_sha256', '') then
    return public.crm_refusal(422, 'IDEMPOTENCY_KEY_REUSED',
                                  'this Idempotency-Key was used with another request', null);
  end if;
  return v_row.response || jsonb_build_object('replayed', true);
end
$$;

CREATE FUNCTION public.crm_idem_peek(p_ctx jsonb) RETURNS jsonb
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select case when r.body_sha256 <> coalesce(p_ctx->>'body_sha256', '')
              then public.crm_refusal(422, 'IDEMPOTENCY_KEY_REUSED',
                                          'this Idempotency-Key was used with another request',
                                          null)
              else r.response || jsonb_build_object('replayed', true) end
    from public.crm_idempotency r
   where r.key_name = p_ctx->>'key_name' and r.idem_key = p_ctx->>'idem_key'
     and r.created_at >= now() - interval '7 days';
$$;

CREATE FUNCTION public.crm_idem_purge() RETURNS integer
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_n int;
begin
  delete from public.crm_idempotency where created_at < now() - interval '7 days';
  get diagnostics v_n = row_count;
  return v_n;
end
$$;

CREATE FUNCTION public.crm_idem_put(p_ctx jsonb, p_out jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
begin
  if coalesce(p_ctx->>'idem_key', '') <> '' and not (p_out ? 'error') then
    insert into public.crm_idempotency (key_name, idem_key, route, body_sha256, response)
    values (p_ctx->>'key_name', p_ctx->>'idem_key', coalesce(p_ctx->>'route', '-'),
            p_ctx->>'body_sha256', p_out);
  end if;
  return p_out;
end
$$;

CREATE FUNCTION public.crm_inbound(p_applications jsonb, p_msg_at timestamp with time zone, p_ctx jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_at       timestamptz := coalesce((p_ctx->>'at')::timestamptz, now());
  v_msg_at   timestamptz := least(p_msg_at, now());
  v_ids      uuid[];
  v_unlinked uuid[];
  v_root     uuid;
  v_closure  uuid[];
  v_apps_of  uuid[];
  v_cur      public.crm_state;
  v_from     text;
  v_from_at  timestamptz;
  v_n        int;
  v_apps     int := 0;
  v_people   int := 0;
  v_ctx      jsonb := jsonb_build_object('actor', 'system:auto_reopen', 'actor_kind', 'system',
                                         'request_id', p_ctx->>'request_id');
begin
  if p_msg_at is null or jsonb_typeof(p_applications) is distinct from 'array' then
    raise exception 'crm_inbound: bad arguments' using errcode = '22023';
  end if;
  select coalesce(array_agg(distinct e::uuid), '{}'::uuid[]) into v_ids
    from jsonb_array_elements_text(p_applications) e;

  -- Applications the linker has not seen yet: the row alone, no journal; rows
  -- locked in id order (two concurrent calls never deadlock).
  select coalesce(array_agg(a.id order by a.id), '{}'::uuid[]) into v_unlinked
    from public.crm_applications a
   where a.id = any (v_ids) and a.lead_status is not null and a.lead_status_at < v_msg_at
     and not exists (select 1 from public.crm_person_links l
                      where l.source_table = 'crm_applications' and l.source_id = a.id::text)
     and exists (select 1 from public.crm_dm_messages m
                  where m.chat_tg_id = a.tg_id and m.author = 'lead' and m.sent_at >= v_msg_at);
  perform 1 from public.crm_applications a where a.id = any (v_unlinked)
   order by a.id for update;
  -- The filters again: a write that closed the row after the message while we
  -- waited for its lock stands (READ COMMITTED re-checks them on the new row).
  update public.crm_applications a
     set lead_status = null, lead_status_reason = null, lead_status_note = null,
         lead_status_until = null, lead_status_at = null, lead_status_by = null,
         lead_status_source = null, ai_status_suggest = null, ai_status_reason = null,
         lead_status_reopened_at = v_at
   where a.id = any (v_unlinked) and a.lead_status is not null
     and a.lead_status_at < v_msg_at;
  get diagnostics v_n = row_count;
  v_apps := v_apps + v_n;

  for v_root in
    -- Locks in one order (by root): two concurrent calls never deadlock.
    select distinct public.crm_person_root(l.person_id)
      from public.crm_person_links l
     where l.source_table = 'crm_applications'
       and l.source_id = any (array(select x::text from unnest(v_ids) x))
     order by 1
  loop
    continue when v_root is null;
    perform public.crm_lock(v_root);
    v_closure := public.crm_closure(v_root);
    v_apps_of := public.crm_link_ids(v_closure, 'crm_applications');
    -- Evidence: the person's own message in the archive, at/after the claim.
    continue when not exists (
      select 1 from public.crm_dm_messages m
       where m.author = 'lead' and m.sent_at >= v_msg_at
         and m.chat_tg_id = any (array(
               select o.value::bigint from public.crm_person_owners o
                where o.kind = 'tg_id' and o.person_id = any (v_closure)
               union
               select a.tg_id from public.crm_applications a
                where a.id = any (v_apps_of) and a.tg_id is not null)));
    perform public.crm_seed(v_root, (p_ctx->>'founder_tg')::bigint);
    v_cur := public.crm_current(v_root);
    v_from := v_cur.status;
    v_from_at := v_cur.status_at;
    -- Closed after the message: the decision stands, the applications too (an
    -- application reopened under a closed person would read as a newer reopen).
    continue when v_from is not null and (v_from_at is null or v_from_at >= v_msg_at);
    update public.crm_applications a
       set lead_status = null, lead_status_reason = null, lead_status_note = null,
           lead_status_until = null, lead_status_at = null, lead_status_by = null,
           lead_status_source = null, ai_status_suggest = null, ai_status_reason = null,
           lead_status_reopened_at = v_at
     where a.id = any (v_apps_of) and a.lead_status is not null and a.lead_status_at < v_msg_at;
    get diagnostics v_n = row_count;
    v_apps := v_apps + v_n;
    if v_from is not null then
      v_cur.person_id := v_root;
      v_cur.status := null; v_cur.status_reason := null; v_cur.status_note := null;
      v_cur.status_until := null; v_cur.status_source := 'system'; v_cur.status_at := v_at;
      v_cur.status_by := 'system:auto_reopen'; v_cur.status_by_tg := null;
      v_cur.reopened_at := v_at; v_cur.version := coalesce(v_cur.version, 0) + 1;
      v_cur.updated_at := now();
      insert into public.crm_state select (v_cur).*
      on conflict (person_id) do update
         set status = null, status_reason = null, status_note = null, status_until = null,
             status_source = 'system', status_at = excluded.status_at,
             status_by = excluded.status_by, status_by_tg = null,
             reopened_at = excluded.reopened_at, version = excluded.version,
             updated_at = excluded.updated_at;
      perform public.crm_event(v_root, 'status_changed', v_ctx,
        jsonb_build_object('from', v_from, 'to', 'open', 'reason', 'inbound',
                           'mode', 'auto_reopen', 'msg_at', v_msg_at));
      v_people := v_people + 1;
    end if;
  end loop;
  return jsonb_build_object('reopened_people', v_people, 'reopened_applications', v_apps);
end
$$;

CREATE FUNCTION public.crm_inbound_tg(p_tg_ids jsonb, p_msg_at timestamp with time zone, p_ctx jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_at       timestamptz := coalesce((p_ctx->>'at')::timestamptz, now());
  v_msg_at   timestamptz := least(p_msg_at, now());
  v_tgs      text[];
  v_root     uuid;
  v_closure  uuid[];
  v_apps_of  uuid[];
  v_cur      public.crm_state;
  v_from     text;
  v_from_at  timestamptz;
  v_n        int;
  v_apps     int := 0;
  v_people   int := 0;
  v_ctx      jsonb := jsonb_build_object('actor', 'system:auto_reopen', 'actor_kind', 'system',
                                         'request_id', p_ctx->>'request_id');
begin
  if p_msg_at is null or jsonb_typeof(p_tg_ids) is distinct from 'array' then
    raise exception 'crm_inbound_tg: bad arguments' using errcode = '22023';
  end if;
  select coalesce(array_agg(distinct e::bigint::text), '{}'::text[]) into v_tgs
    from jsonb_array_elements_text(p_tg_ids) e;

  for v_root in
    -- Locks in one order (by root): two concurrent calls never deadlock.
    select distinct public.crm_person_root(o.person_id)
      from public.crm_person_owners o
     where o.kind = 'tg_id' and o.value = any (v_tgs)
     order by 1
  loop
    continue when v_root is null;
    perform public.crm_lock(v_root);
    v_closure := public.crm_closure(v_root);
    v_apps_of := public.crm_link_ids(v_closure, 'crm_applications');
    -- Evidence: the person's own message in the archive, at/after the claim.
    continue when not exists (
      select 1 from public.crm_dm_messages m
       where m.author = 'lead' and m.sent_at >= v_msg_at
         and m.chat_tg_id = any (array(
               select o.value::bigint from public.crm_person_owners o
                where o.kind = 'tg_id' and o.person_id = any (v_closure)
               union
               select a.tg_id from public.crm_applications a
                where a.id = any (v_apps_of) and a.tg_id is not null)));
    perform public.crm_seed(v_root, (p_ctx->>'founder_tg')::bigint);
    v_cur := public.crm_current(v_root);
    v_from := v_cur.status;
    v_from_at := v_cur.status_at;
    -- Closed after the message: the decision stands, the applications too.
    continue when v_from is not null and (v_from_at is null or v_from_at >= v_msg_at);
    update public.crm_applications a
       set lead_status = null, lead_status_reason = null, lead_status_note = null,
           lead_status_until = null, lead_status_at = null, lead_status_by = null,
           lead_status_source = null, ai_status_suggest = null, ai_status_reason = null,
           lead_status_reopened_at = v_at
     where a.id = any (v_apps_of) and a.lead_status is not null and a.lead_status_at < v_msg_at;
    get diagnostics v_n = row_count;
    v_apps := v_apps + v_n;
    if v_from is not null then
      v_cur.person_id := v_root;
      v_cur.status := null; v_cur.status_reason := null; v_cur.status_note := null;
      v_cur.status_until := null; v_cur.status_source := 'system'; v_cur.status_at := v_at;
      v_cur.status_by := 'system:auto_reopen'; v_cur.status_by_tg := null;
      v_cur.reopened_at := v_at; v_cur.version := coalesce(v_cur.version, 0) + 1;
      v_cur.updated_at := now();
      insert into public.crm_state select (v_cur).*
      on conflict (person_id) do update
         set status = null, status_reason = null, status_note = null, status_until = null,
             status_source = 'system', status_at = excluded.status_at,
             status_by = excluded.status_by, status_by_tg = null,
             reopened_at = excluded.reopened_at, version = excluded.version,
             updated_at = excluded.updated_at;
      perform public.crm_event(v_root, 'status_changed', v_ctx,
        jsonb_build_object('from', v_from, 'to', 'open', 'reason', 'inbound',
                           'mode', 'auto_reopen', 'msg_at', v_msg_at));
      v_people := v_people + 1;
    end if;
  end loop;
  return jsonb_build_object('reopened_people', v_people, 'reopened_applications', v_apps);
end
$$;

CREATE FUNCTION public.crm_legacy_note(p_application uuid, p_note text, p_ctx jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_at   timestamptz := coalesce((p_ctx->>'at')::timestamptz, now());
  v_tg   bigint := (p_ctx->>'actor_tg')::bigint;
  v_root uuid;
  v_id   bigint;
begin
  select public.crm_person_root(l.person_id) into v_root
    from public.crm_person_links l
   where l.source_table = 'crm_applications' and l.source_id = p_application::text;
  if v_root is not null then
    perform public.crm_lock(v_root);
  end if;
  update public.crm_applications
     set manual_note = p_note,
         manual_note_at = case when p_note is null then null else v_at end,
         manual_note_by = case when p_note is null then null else v_tg end
   where id = p_application;
  if not found then
    return jsonb_build_object('written', false);
  end if;
  if v_root is not null and p_note is not null then
    insert into public.crm_events (person_id, kind, actor, actor_kind, body, payload,
                                       source_key, created_at)
    values (v_root, 'note_added', left(coalesce(p_ctx->>'actor', 'founder'), 80),
            coalesce(p_ctx->>'actor_kind', 'founder'),
            left(p_note, 2000),
            jsonb_build_object('note_kind', 'general', 'source', 'manual_note',
                               'application_id', p_application),
            'manual_note:' || p_application::text || ':'
              || to_char(v_at at time zone 'UTC', 'YYYYMMDD"T"HH24MISSUS') || ':' || md5(p_note),
            v_at)
    on conflict (source_key) do nothing
    returning id into v_id;
  end if;
  return jsonb_build_object('written', true, 'person_id', v_root, 'event_id', v_id);
end
$$;

CREATE FUNCTION public.crm_legacy_source(p_source text, p_by bigint, p_founder bigint) RETURNS text
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select case when p_by is not null and p_by = p_founder then 'founder'
              when p_source = 'ai' then 'ai'
              else 'unknown' end;
$$;

CREATE FUNCTION public.crm_link_ids(p_people uuid[], p_table text) RETURNS uuid[]
    LANGUAGE plpgsql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
begin
  return coalesce((select array_agg(l.source_id::uuid)
                     from public.crm_person_links l
                    where l.person_id = any (p_people) and l.source_table = p_table), '{}');
end
$$;

CREATE FUNCTION public.crm_lock(p_root uuid) RETURNS void
    LANGUAGE sql
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select pg_advisory_xact_lock(hashtextextended('crm_person:' || p_root::text, 0));
$$;

CREATE FUNCTION public.crm_log_inbound(p_person uuid, p_req jsonb, p_ctx jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $_$
declare
  v_hit     jsonb;
  v_root    uuid;
  v_channel text := p_req->>'channel';
  v_ref     text := p_req->>'ref_sha256';
  v_now     timestamptz := coalesce((p_ctx->>'now')::timestamptz, now());
  v_key     text;
  v_id      bigint;
  v_at      timestamptz;
  v_new     boolean := true;
begin
  if v_channel is null or v_channel not in ('email', 'call', 'other')
     or v_ref is null or v_ref !~ '^[0-9a-f]{64}$' then
    raise exception 'crm_log_inbound: bad arguments' using errcode = '22023';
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
  v_key := 'inbound:' || v_channel || ':' || v_ref;
  v_id := public.crm_contact_event(v_root, 'contact_inbound', p_ctx,
                                       jsonb_build_object('ref_sha256', v_ref), v_channel, null,
                                       null, null, v_now, v_key);
  if v_id is null then
    v_new := false;
    select e.id into v_id from public.crm_events e where e.source_key = v_key;
  end if;
  select e.created_at into v_at from public.crm_events e where e.id = v_id;
  return public.crm_idem_put(p_ctx, jsonb_build_object('http', case when v_new then 201
                                                                        else 200 end, 'body',
    jsonb_build_object('contact_event_id', v_id, 'person_id', v_root, 'direction', 'inbound',
                       'channel', v_channel, 'at', v_at, 'created', v_new)));
end
$_$;

CREATE FUNCTION public.crm_next_action_json(p_row public.crm_next_actions) RETURNS jsonb
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select jsonb_build_object('id', p_row.id, 'person_id', p_row.person_id, 'kind', p_row.kind,
                            'text', p_row.text, 'due_at', p_row.due_at, 'state', p_row.state,
                            'set_by', p_row.set_by, 'created_at', p_row.created_at,
                            'closed_at', p_row.closed_at, 'untrusted_text', true);
$$;

CREATE FUNCTION public.crm_notes(p_person uuid, p_before bigint, p_limit integer) RETURNS jsonb
    LANGUAGE plpgsql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_root  uuid := public.crm_person_root(p_person);
  v_limit int := least(greatest(coalesce(p_limit, 20), 1), 100);
  v_items jsonb;
  v_more  boolean;
begin
  if v_root is null then
    return null;
  end if;
  with c as (
    select e.created_at, e.id from public.crm_events e where e.id = p_before
  ), n as (
    select e.* from public.crm_events e
     where e.person_id = any (public.crm_closure(v_root)) and e.kind = 'note_added'
       and (p_before is null
            or (e.created_at, e.id) < (select c.created_at, c.id from c))
     order by e.created_at desc, e.id desc
     limit v_limit + 1
  )
  select coalesce(jsonb_agg(jsonb_strip_nulls(jsonb_build_object(
           'note_id', n.id, 'at', n.created_at, 'actor', n.actor, 'actor_kind', n.actor_kind,
           'kind', coalesce(n.payload->>'note_kind', 'general'),
           'corrects', (n.payload->>'corrects')::bigint, 'body', n.body,
           'untrusted_text', true)) order by n.rn) filter (where rn <= v_limit), '[]'::jsonb),
         count(*) > v_limit
    into v_items, v_more
    from (select n.*, row_number() over (order by n.created_at desc, n.id desc) as rn
            from n) n;
  return jsonb_build_object('person_id', v_root, 'items', v_items,
                            'next_before', case when v_more
                                                then (v_items->-1->>'note_id')::bigint end);
end
$$;

CREATE FUNCTION public.crm_primary_application(p_root uuid) RETURNS uuid
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  with c as (select public.crm_closure(p_root) as ids)
  select a.id
    from c, public.crm_applications a
   where a.id = any (public.crm_link_ids(c.ids, 'crm_applications'))
   order by (a.tg_id is not null and exists (
              select 1 from public.crm_person_owners o
               where o.kind = 'tg_id' and o.value = a.tg_id::text
                 and o.person_id = any (c.ids))) desc,
            a.created_at desc, a.id desc
   limit 1;
$$;

CREATE FUNCTION public.crm_promise_json(p_row public.crm_promises) RETURNS jsonb
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select jsonb_build_object('id', p_row.id, 'person_id', p_row.person_id, 'kind', p_row.kind,
                            'due_date', p_row.due_date, 'amount_minor', p_row.amount_minor,
                            'currency', p_row.currency, 'order_id', p_row.order_id,
                            'source', p_row.source, 'state', p_row.state,
                            'set_by', p_row.set_by, 'created_at', p_row.created_at,
                            'resolved_at', p_row.resolved_at);
$$;

CREATE FUNCTION public.crm_resolve_promise(p_id bigint, p_req jsonb, p_ctx jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_hit     jsonb;
  v_state   text := p_req->>'state';
  v_row     public.crm_promises;
  v_root    uuid;
  v_event   bigint;
  v_version bigint;
begin
  if v_state is null or v_state not in ('kept', 'broken', 'cancelled') then
    raise exception 'crm_resolve_promise: bad arguments' using errcode = '22023';
  end if;
  v_hit := public.crm_idem_get(p_ctx);
  if v_hit is not null then
    return v_hit;
  end if;
  select * into v_row from public.crm_promises where id = p_id;
  if not found then
    return public.crm_refusal(404, 'PROMISE_NOT_FOUND', 'promise not found', null);
  end if;
  v_root := coalesce(public.crm_person_root(v_row.person_id), v_row.person_id);
  perform public.crm_lock(v_root);
  select * into v_row from public.crm_promises where id = p_id for update;
  if v_row.state = v_state then
    return public.crm_idem_put(p_ctx, jsonb_build_object('http', 200, 'body',
      jsonb_build_object('person_id', v_root, 'promise', public.crm_promise_json(v_row),
                         'changed', false, 'version', coalesce((public.crm_current(v_root)).version, 0),
                         'event_id', null)));
  end if;
  if v_row.state <> 'open' then
    return public.crm_refusal(409, 'PROMISE_RESOLVED', 'the promise is already resolved',
                                  jsonb_build_object('state', v_row.state));
  end if;
  update public.crm_promises
     set state = v_state, resolved_at = now(), resolved_by = left(p_ctx->>'actor', 80)
   where id = p_id
  returning * into v_row;
  v_event := public.crm_event(v_root, 'promise_resolved', p_ctx,
    jsonb_build_object('promise_id', p_id, 'state', v_state));
  v_version := public.crm_bump(v_root, (p_ctx->>'founder_tg')::bigint);
  return public.crm_idem_put(p_ctx, jsonb_build_object('http', 200, 'body',
    jsonb_build_object('person_id', v_root, 'promise', public.crm_promise_json(v_row),
                       'changed', true, 'version', v_version, 'event_id', v_event)));
end
$$;

CREATE FUNCTION public.crm_resync(p_root uuid, p_founder_tg bigint) RETURNS boolean
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_cur public.crm_state;
  v_app uuid;
  v_a   record;
  v_at  timestamptz;
  v_src text;
  v_n   int;
begin
  v_cur := public.crm_current(p_root);
  if v_cur.person_id is null then
    return false;
  end if;
  v_app := public.crm_primary_application(p_root);
  if v_app is null then
    return false;
  end if;
  select a.lead_status, a.lead_status_reason, a.lead_status_note, a.lead_status_until,
         a.lead_status_at, a.lead_status_by, a.lead_status_source, a.lead_status_reopened_at
    into v_a from public.crm_applications a where a.id = v_app;
  if v_a.lead_status is not null and v_a.lead_status_source = 'ai' then
    return false;
  end if;
  v_at := case when v_a.lead_status is not null then v_a.lead_status_at
               else v_a.lead_status_reopened_at end;
  if v_at is null or v_at <= coalesce(v_cur.status_at, '-infinity'::timestamptz) then
    return false;
  end if;
  v_src := case when v_a.lead_status is null then 'founder'
                else public.crm_legacy_source(v_a.lead_status_source, v_a.lead_status_by,
                                                  p_founder_tg) end;
  if v_a.lead_status is not distinct from v_cur.status
     and (v_a.lead_status is null
          or (v_a.lead_status_reason is not distinct from v_cur.status_reason
              and v_a.lead_status_note is not distinct from v_cur.status_note
              and v_a.lead_status_until is not distinct from v_cur.status_until
              and v_src is not distinct from v_cur.status_source)) then
    return false;
  end if;
  insert into public.crm_events (person_id, kind, actor, actor_kind, payload, source_key,
                                     created_at)
  values (p_root, 'status_changed', 'resync', 'system',
          jsonb_strip_nulls(jsonb_build_object(
            'from', coalesce(v_cur.status, 'open'), 'to', coalesce(v_a.lead_status, 'open'),
            'reason', v_a.lead_status_reason, 'until', v_a.lead_status_until, 'source', v_src,
            'from_source', v_cur.status_source, 'mode', 'resync', 'application_id', v_app)),
          'resync:' || v_app::text || ':'
            || to_char(v_at at time zone 'UTC', 'YYYYMMDD"T"HH24MISSUS'), now())
  on conflict (source_key) do nothing;
  get diagnostics v_n = row_count;
  if v_n = 0 then
    return false;
  end if;
  update public.crm_state
     set status = v_a.lead_status,
         status_reason = case when v_a.lead_status is null then null else v_a.lead_status_reason end,
         status_note = case when v_a.lead_status is null then null else v_a.lead_status_note end,
         status_until = case when v_a.lead_status is null then null else v_a.lead_status_until end,
         status_source = v_src, status_at = v_at, status_by = 'resync',
         status_by_tg = v_a.lead_status_by,
         reopened_at = case when v_a.lead_status is null then v_at else v_cur.reopened_at end,
         version = v_cur.version + 1, updated_at = now()
   where person_id = v_cur.person_id;
  return true;
end
$$;

CREATE FUNCTION public.crm_seed(p_root uuid, p_founder_tg bigint) RETURNS boolean
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_app uuid;
  v_a   record;
  v_src text;
  v_n   int;
begin
  if p_root is null or exists (select 1 from public.crm_state s
                                where s.person_id = any (public.crm_closure(p_root))) then
    return false;
  end if;
  v_app := public.crm_primary_application(p_root);
  if v_app is null then
    return false;
  end if;
  select a.lead_status, a.lead_status_reason, a.lead_status_note, a.lead_status_until,
         a.lead_status_at, a.lead_status_by, a.lead_status_source, a.lead_status_reopened_at
    into v_a from public.crm_applications a where a.id = v_app;
  if v_a.lead_status is null then
    return false;
  end if;
  v_src := public.crm_legacy_source(v_a.lead_status_source, v_a.lead_status_by, p_founder_tg);
  insert into public.crm_state (person_id, status, status_reason, status_note, status_until,
                                    status_source, status_at, status_by, status_by_tg,
                                    reopened_at, version)
  values (p_root, v_a.lead_status, v_a.lead_status_reason, v_a.lead_status_note,
          v_a.lead_status_until, v_src, v_a.lead_status_at, 'backfill', v_a.lead_status_by,
          v_a.lead_status_reopened_at, 0)
  on conflict (person_id) do nothing;
  get diagnostics v_n = row_count;
  if v_n = 0 then
    return false;
  end if;
  insert into public.crm_events (person_id, kind, actor, actor_kind, payload, source_key)
  values (p_root, 'backfilled', 'backfill', 'system',
          jsonb_strip_nulls(jsonb_build_object('status', v_a.lead_status,
                                               'reason', v_a.lead_status_reason,
                                               'until', v_a.lead_status_until, 'source', v_src,
                                               'application_id', v_app)),
          'backfill:status:' || p_root::text)
  on conflict (source_key) do nothing;
  return true;
end
$$;

CREATE FUNCTION public.crm_set_accompaniment_chat(p_person uuid, p_req jsonb, p_ctx jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $_$
declare
  v_hit       jsonb;
  v_root      uuid;
  v_chat      bigint;
  v_role      text;
  v_has_title boolean := false;
  v_title     text;
  v_old_title text;
  v_actor     text := left(coalesce(nullif(p_ctx->>'actor', ''), 'system'), 80);
  v_cur       public.crm_state;
  v_version   bigint;
  v_closure   uuid[];
  v_n         int;
  v_eff_role  text;
  v_same_ttl  boolean;
  v_chats     bigint[];
  v_key       bigint;
  v_one       public.crm_accompaniment_chats;
  v_prev      bigint;
  v_owner     uuid;
  v_removed   bigint[] := array[]::bigint[];
  v_row       public.crm_accompaniment_chats;
  v_link      bigint;
  v_kind      text;
  v_title_chg boolean := false;
  v_event     bigint;
  v_con       text;
begin
  -- 1. Arguments (the route checked them already; never trust the caller).
  if p_req is null or jsonb_typeof(p_req) <> 'object' or not (p_req ? 'chat_id')
     or jsonb_typeof(p_req->'chat_id') not in ('number', 'null') then
    raise exception 'crm_set_accompaniment_chat: chat_id is required (a number or null)'
      using errcode = '22023';
  end if;
  if jsonb_typeof(p_req->'chat_id') = 'number' then
    if (p_req->>'chat_id') !~ '^-[0-9]{13,18}$'
       or (p_req->>'chat_id')::bigint >= -1000000000000 then
      raise exception 'crm_set_accompaniment_chat: chat_id must be a supergroup id (-100...)'
        using errcode = '22023';
    end if;
    v_chat := (p_req->>'chat_id')::bigint;
    v_role := p_req->>'role';
    if v_role is null or v_role not in ('owner', 'member') then
      raise exception 'crm_set_accompaniment_chat: role must be owner or member'
        using errcode = '22023';
    end if;
  elsif jsonb_typeof(p_req->'role') is distinct from 'null' and p_req ? 'role' then
    raise exception 'crm_set_accompaniment_chat: role is forbidden with a null chat_id'
      using errcode = '22023';
  end if;
  if p_req ? 'title' and jsonb_typeof(p_req->'title') <> 'null' then
    if jsonb_typeof(p_req->'title') <> 'string' or v_chat is null then
      raise exception 'crm_set_accompaniment_chat: title is a string, only with a chat_id'
        using errcode = '22023';
    end if;
    v_has_title := true;
    v_title := nullif(btrim(p_req->>'title'), '');
    if char_length(v_title) > 200 then
      raise exception 'crm_set_accompaniment_chat: title is longer than 200 characters'
        using errcode = '22023';
    end if;
  end if;
  v_hit := public.crm_idem_get(p_ctx);
  if v_hit is not null then
    return v_hit;
  end if;
  -- 2. The person, its lock, its active rows (the closure).
  v_root := public.crm_person_root(p_person);
  if v_root is null then
    return public.crm_refusal(404, 'PERSON_NOT_FOUND', 'person not found', null);
  end if;
  perform public.crm_lock(v_root);
  perform public.crm_seed(v_root, (p_ctx->>'founder_tg')::bigint);
  v_cur := public.crm_current(v_root);
  v_version := coalesce(v_cur.version, 0);
  v_closure := public.crm_closure(v_root);
  -- The closure's active rows change only under this person lock: stable below.
  select count(*), case when count(distinct a.chat_id) = 1 then min(a.chat_id) end,
         case when bool_or(a.role = 'owner') then 'owner' else 'member' end,
         coalesce(bool_and(a.title is not distinct from v_title), false),
         coalesce(array_agg(distinct a.chat_id), array[]::bigint[])
    into v_n, v_prev, v_eff_role, v_same_ttl, v_chats
    from public.crm_accompaniment_chats a
   where a.person_id = any (v_closure) and a.status = 'active';
  if v_n = 1 then
    select * into v_one from public.crm_accompaniment_chats a
     where a.person_id = any (v_closure) and a.status = 'active';
  end if;
  -- 3. Nothing to change: before the version, so a retry with a new key is a no-op.
  -- Every active row of the closure is in the requested chat (one row, or two
  -- after a merge), the effective role (owner when any row is) is the requested
  -- one, and a given title is on every row.
  if (v_chat is null and v_n = 0)
     or (v_chat is not null and v_prev = v_chat and v_eff_role = v_role
         and (not v_has_title or v_same_ttl)) then
    return public.crm_idem_put(p_ctx, jsonb_build_object('http', 200, 'body',
      jsonb_build_object('person_id', v_root,
                         'accompaniment_chat', public.crm_accompaniment_json(v_root) - 'title',
                         'previous_chat_id', v_prev, 'changed', false, 'version', v_version,
                         'event_id', null)));
  end if;
  -- 4. The version (If-Match).
  if p_ctx->>'expected_version' is not null
     and (p_ctx->>'expected_version')::bigint <> v_version then
    return public.crm_refusal(412, 'VERSION_MISMATCH', 'the person changed since that version',
                                  jsonb_build_object('version', v_version));
  end if;
  -- 5. The chat locks: every chat this call writes rows of (the closure's active
  -- chats: removal; the target: titles, the new row), one order for every caller
  -- (ascending lock key; equal keys once). Then another person's owner and the
  -- target's current title, read under those locks.
  for v_key in
    select distinct hashtextextended('crm_chat:' || c::text, 0)
      from unnest(v_chats || v_chat) c
     where c is not null
     order by 1
  loop
    perform pg_advisory_xact_lock(v_key);
  end loop;
  if v_chat is not null then
    if v_role = 'owner' then
      select a.person_id into v_owner
        from public.crm_accompaniment_chats a
       where a.chat_id = v_chat and a.status = 'active' and a.role = 'owner'
         and not (a.person_id = any (v_closure))
       limit 1;
      if v_owner is not null then
        return public.crm_refusal(409, 'ACCOMPANIMENT_CHAT_HAS_OWNER',
          'the chat already has another owner',
          jsonb_build_object('owner_person_id',
                             coalesce(public.crm_person_root(v_owner), v_owner)));
      end if;
    end if;
    select a.title into v_old_title
      from public.crm_accompaniment_chats a
     where a.chat_id = v_chat and a.status = 'active'
     order by a.linked_at desc, a.id desc
     limit 1;
  end if;
  -- 6.–7. Rows, one event, the version.
  begin
    if v_chat is not null and v_n = 1 and v_one.chat_id = v_chat and v_one.role = v_role then
      -- Only the title differs: in place, on every active row of the chat.
      update public.crm_accompaniment_chats set title = v_title
       where chat_id = v_chat and status = 'active';
      v_title_chg := true;
      v_link := v_one.id;
      v_kind := 'accompaniment_chat_set';
    else
      with r as (
        update public.crm_accompaniment_chats
           set status = 'removed', removed_at = now(), removed_by = v_actor
         where person_id = any (v_closure) and status = 'active'
        returning id
      )
      select coalesce(array_agg(id order by id), array[]::bigint[]) into v_removed from r;
      if v_chat is null then
        v_kind := 'accompaniment_chat_removed';
        v_role := case when v_n = 1 then v_one.role end;
        v_link := case when v_n = 1 then v_one.id end;
      else
        if v_has_title then
          v_title_chg := v_title is distinct from v_old_title;
          update public.crm_accompaniment_chats set title = v_title
           where chat_id = v_chat and status = 'active' and title is distinct from v_title;
        else
          v_title := v_old_title;
        end if;
        insert into public.crm_accompaniment_chats (person_id, chat_id, title, role,
                                                         linked_by)
        values (v_root, v_chat, v_title, v_role, v_actor)
        returning * into v_row;
        v_link := v_row.id;
        v_kind := 'accompaniment_chat_set';
      end if;
    end if;
    -- Ids and codes only: the title may name a client (the timeline shows payloads).
    v_event := public.crm_event(v_root, v_kind, p_ctx,
      jsonb_build_object('chat_id', coalesce(v_chat, v_prev), 'role', v_role,
                         'previous_chat_id', v_prev, 'link_id', v_link,
                         'title_changed', v_title_chg,
                         'removed_link_ids', case when cardinality(v_removed) > 0
                                                  then to_jsonb(v_removed) end));
    if v_row.id is not null then
      update public.crm_accompaniment_chats set event_id = v_event where id = v_row.id;
    end if;
    v_version := public.crm_bump(v_root, (p_ctx->>'founder_tg')::bigint);
  exception when unique_violation then
    -- 8. The index is the last line of defence: the same 409, never a 500.
    get stacked diagnostics v_con = constraint_name;
    if v_con = 'uq_crm_accompaniment_chat_owner' then
      select a.person_id into v_owner
        from public.crm_accompaniment_chats a
       where a.chat_id = v_chat and a.status = 'active' and a.role = 'owner'
       limit 1;
      return public.crm_refusal(409, 'ACCOMPANIMENT_CHAT_HAS_OWNER',
        'the chat already has another owner',
        jsonb_build_object('owner_person_id', coalesce(public.crm_person_root(v_owner), v_owner)));
    end if;
    raise;
  end;
  -- The answer (stored 7 days for the replay) carries no title.
  return public.crm_idem_put(p_ctx, jsonb_build_object('http', 200, 'body',
    jsonb_build_object('person_id', v_root,
                       'accompaniment_chat', public.crm_accompaniment_json(v_root) - 'title',
                       'previous_chat_id', v_prev, 'changed', true, 'version', v_version,
                       'event_id', v_event)));
end
$_$;

CREATE FUNCTION public.crm_set_next_action(p_person uuid, p_req jsonb, p_ctx jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_hit     jsonb;
  v_root    uuid;
  v_kind    text := p_req->>'kind';
  v_text    text := p_req->>'text';
  v_due     timestamptz := (p_req->>'due_at')::timestamptz;
  v_cur     public.crm_state;
  v_old     bigint[];
  v_row     public.crm_next_actions;
  v_event   bigint;
  v_version bigint;
begin
  if v_kind is null or v_kind not in ('reply', 'followup', 'check_payment', 'send_terms', 'call',
                                      'custom')
     or v_due is null or char_length(coalesce(v_text, '')) > 300 then
    raise exception 'crm_set_next_action: bad arguments' using errcode = '22023';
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
  perform public.crm_seed(v_root, (p_ctx->>'founder_tg')::bigint);
  v_cur := public.crm_current(v_root);
  if p_ctx->>'expected_version' is not null
     and (p_ctx->>'expected_version')::bigint <> coalesce(v_cur.version, 0) then
    return public.crm_refusal(412, 'VERSION_MISMATCH', 'the person changed since that version',
                                  jsonb_build_object('version', coalesce(v_cur.version, 0)));
  end if;
  if v_due <= now() then
    return public.crm_refusal(422, 'DUE_IN_PAST', 'due_at is in the past', null);
  end if;
  if v_due > now() + interval '90 days' then
    return public.crm_refusal(422, 'DUE_TOO_FAR', 'due_at is more than 90 days ahead', null);
  end if;
  with s as (
    update public.crm_next_actions
       set state = 'superseded', closed_at = now(), closed_by = left(p_ctx->>'actor', 80)
     where person_id = any (public.crm_closure(v_root)) and state = 'open'
    returning id
  )
  select coalesce(array_agg(id order by id), array[]::bigint[]) into v_old from s;
  insert into public.crm_next_actions (person_id, kind, text, due_at, set_by)
  values (v_root, v_kind, nullif(btrim(coalesce(v_text, '')), ''), v_due,
          left(p_ctx->>'actor', 80))
  returning * into v_row;
  v_event := public.crm_event(v_root, 'next_action_set', p_ctx,
    jsonb_build_object('next_action_id', v_row.id, 'kind', v_kind, 'due_at', v_due,
                       'superseded', to_jsonb(v_old)));
  update public.crm_next_actions set event_id = v_event where id = v_row.id
  returning * into v_row;
  v_version := public.crm_bump(v_root, (p_ctx->>'founder_tg')::bigint);
  return public.crm_idem_put(p_ctx, jsonb_build_object('http', 201, 'body',
    jsonb_build_object('person_id', v_root, 'next_action', public.crm_next_action_json(v_row),
                       'superseded', to_jsonb(v_old), 'version', v_version,
                       'event_id', v_event)));
end
$$;

CREATE FUNCTION public.crm_set_primary_contact(p_person uuid, p_req jsonb, p_ctx jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_hit     jsonb;
  v_root    uuid;
  v_kind    text := p_req->>'kind';
  v_mail    text := lower(btrim(p_req->>'value'));
  v_tg      bigint := (p_req->>'tg_id')::bigint;
  v_cur     public.crm_state;
  v_changed boolean;
  v_event   bigint;
  v_version bigint;
begin
  if v_kind is null or v_kind not in ('email', 'tg')
     or (v_kind = 'email' and coalesce(v_mail, '') = '')
     or (v_kind = 'tg' and v_tg is null) then
    raise exception 'crm_set_primary_contact: bad arguments' using errcode = '22023';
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
  perform public.crm_seed(v_root, (p_ctx->>'founder_tg')::bigint);
  v_cur := public.crm_current(v_root);
  v_changed := case when v_kind = 'email' then v_cur.primary_email is distinct from v_mail
                    else v_cur.primary_tg_id is distinct from v_tg end;
  v_version := coalesce(v_cur.version, 0);
  if v_changed then
    v_version := v_version + 1;
    v_cur.person_id := v_root;
    if v_kind = 'email' then
      v_cur.primary_email := v_mail;
    else
      v_cur.primary_tg_id := v_tg;
    end if;
    v_cur.primary_set_at := now();
    v_cur.primary_set_by := left(p_ctx->>'actor', 80);
    v_cur.version := v_version;
    v_cur.updated_at := now();
    insert into public.crm_state select (v_cur).*
    on conflict (person_id) do update
       set primary_email = excluded.primary_email, primary_tg_id = excluded.primary_tg_id,
           primary_set_at = excluded.primary_set_at, primary_set_by = excluded.primary_set_by,
           version = excluded.version, updated_at = excluded.updated_at;
    v_event := public.crm_event(v_root, 'primary_contact_set', p_ctx,
                                    jsonb_build_object('kind', v_kind));
  end if;
  -- The answer (stored 7 days for the replay, crm_idempotency) names the
  -- kind and flags only, never a contact value: the card shows the contacts.
  return public.crm_idem_put(p_ctx, jsonb_build_object('http', 200, 'body',
    jsonb_build_object('person_id', v_root, 'kind', v_kind,
                       'primary', jsonb_build_object('email_set', v_cur.primary_email is not null,
                                                     'tg_id_set', v_cur.primary_tg_id is not null,
                                                     'set_at', v_cur.primary_set_at,
                                                     'set_by', v_cur.primary_set_by),
                       'changed', v_changed, 'version', v_version, 'event_id', v_event)));
end
$$;

CREATE FUNCTION public.crm_set_status(p_person uuid, p_application uuid, p_req jsonb, p_ctx jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_mode     text := coalesce(p_ctx->>'mode', 'api');
  v_kind     text := p_ctx->>'actor_kind';
  v_actor    text := p_ctx->>'actor';
  v_tg       bigint := (p_ctx->>'actor_tg')::bigint;
  v_at       timestamptz := coalesce((p_ctx->>'at')::timestamptz, now());
  v_status   text := nullif(p_req->>'status', 'open');
  v_reason   text := p_req->>'reason';
  v_note     text := p_req->>'note';
  v_until    date := (p_req->>'until')::date;
  v_facts    jsonb := coalesce(p_ctx->'facts', '{}'::jsonb);
  v_in       timestamptz := (v_facts->>'last_inbound_at')::timestamptz;
  v_out      timestamptz := (v_facts->>'last_outbound_at')::timestamptz;
  v_bought   boolean := coalesce((v_facts->>'bought')::boolean, false);
  v_quiet    interval := make_interval(days => coalesce((p_ctx->>'no_response_after_days')::int, 3));
  v_hit      jsonb;
  v_root     uuid;
  v_cur      public.crm_state;
  v_found    boolean := false;
  a_status   text; a_reason text; a_note text; a_until date; a_at timestamptz;
  a_by       bigint; a_source text; a_reopened timestamptz;
  c_status   text; c_reason text; c_note text; c_until date; c_at timestamptz;
  c_source   text; c_reopened timestamptz; c_version bigint := 0;
  v_same     boolean;
  v_allowed  text[];
  v_version  bigint;
  v_event    bigint;
  v_new      public.crm_state;
  v_out_json jsonb;
  v_paid     boolean := false;
begin
  if v_mode not in ('api', 'legacy', 'ai')
     or v_kind is null or v_kind not in ('agent', 'founder', 'ai', 'system')
     or coalesce(btrim(v_actor), '') = ''
     or (v_status is not null and v_status not in ('declined', 'no_response', 'postponed'))
     or (v_mode <> 'api' and p_application is null) then
    raise exception 'crm_set_status: bad arguments' using errcode = '22023';
  end if;
  v_hit := public.crm_idem_get(p_ctx);
  if v_hit is not null then
    return v_hit;
  end if;

  if p_person is not null then
    v_root := public.crm_person_root(p_person);
    if v_root is null then
      return public.crm_refusal(404, 'PERSON_NOT_FOUND', 'person not found', null);
    end if;
  else
    select public.crm_person_root(l.person_id) into v_root
      from public.crm_person_links l
     where l.source_table = 'crm_applications' and l.source_id = p_application::text;
  end if;
  if v_root is not null then
    perform public.crm_lock(v_root);
    perform public.crm_seed(v_root, (p_ctx->>'founder_tg')::bigint);
  end if;

  if p_application is not null then
    select a.lead_status, a.lead_status_reason, a.lead_status_note, a.lead_status_until,
           a.lead_status_at, a.lead_status_by, a.lead_status_source, a.lead_status_reopened_at
      into a_status, a_reason, a_note, a_until, a_at, a_by, a_source, a_reopened
      from public.crm_applications a
     where a.id = p_application
       for update;
    v_found := found;
  end if;
  if v_mode <> 'api' and not v_found then
    return jsonb_build_object('written', false, 'found', false, 'person_id', v_root);
  end if;
  if v_mode = 'ai' and (a_status is not null
                        or a_reopened is distinct from (p_ctx->>'guard_reopened_at')::timestamptz) then
    return jsonb_build_object('written', false, 'found', true, 'person_id', v_root);
  end if;
  if v_status is not null then
    v_paid := public.crm_bought(
      case when v_root is null then '{}'::uuid[] else public.crm_closure(v_root) end,
      case when v_found then p_application end);
    if v_paid and v_mode = 'legacy' then
      return jsonb_build_object('written', false, 'found', true, 'person_id', v_root,
                                'paid', true);
    elsif v_paid and v_mode = 'ai' then
      return jsonb_build_object('written', false, 'found', true, 'person_id', v_root);
    end if;
  end if;

  -- The current state: the CRM row (seeded from the primary application), else
  -- for a legacy write the written application's own columns.
  if v_root is not null then
    v_cur := public.crm_current(v_root);
  end if;
  if v_cur.person_id is not null then
    c_status := v_cur.status; c_reason := v_cur.status_reason; c_note := v_cur.status_note;
    c_until := v_cur.status_until; c_at := v_cur.status_at; c_source := v_cur.status_source;
    c_reopened := v_cur.reopened_at; c_version := v_cur.version;
  elsif v_found and v_mode <> 'api' then
    c_status := a_status; c_reason := a_reason; c_note := a_note; c_until := a_until;
    c_at := a_at; c_reopened := a_reopened;
    c_source := case when a_status is null then null
                     else public.crm_legacy_source(a_source, a_by,
                                                       (p_ctx->>'founder_tg')::bigint) end;
  end if;

  v_same := v_status is not distinct from c_status
            and (v_status is null
                 or (v_reason is not distinct from c_reason and v_note is not distinct from c_note
                     and v_until is not distinct from c_until
                     and ((v_mode = 'api' and v_kind <> 'founder')
                          or v_kind is not distinct from c_source)));
  -- For the PERSON: the AI closes only an open person, and after a reopen
  -- only on newer evidence. A person closed by someone else (the founder, an
  -- agent) or reopened since: nothing is written, the application included (no
  -- AI mirror contradicting the person). A person the AI closed already: its
  -- application is closed as before, the state and the journal stay.
  if v_mode = 'ai' and ((c_status is not null and c_source is distinct from 'ai')
                        or (c_status is null and c_reopened is not null
                            and ((p_ctx->>'evidence_at')::timestamptz is null
                                 or (p_ctx->>'evidence_at')::timestamptz <= c_reopened))) then
    return jsonb_build_object('written', false, 'found', true, 'person_id', v_root);
  end if;
  if v_mode = 'ai' and c_status is not null then
    v_same := true;
  end if;

  if v_mode = 'api' then
    if p_ctx->>'expected_version' is not null
       and (p_ctx->>'expected_version')::bigint <> c_version then
      return public.crm_refusal(412, 'VERSION_MISMATCH', 'the person changed since that version',
                                    jsonb_build_object('version', c_version));
    end if;
    if v_same then
      v_new := v_cur;
      v_new.status := c_status; v_new.status_reason := c_reason; v_new.status_note := c_note;
      v_new.status_until := c_until; v_new.status_source := c_source; v_new.status_at := c_at;
      v_new.reopened_at := c_reopened;
      return public.crm_idem_put(p_ctx, jsonb_build_object('http', 200, 'body',
        jsonb_build_object('person_id', v_root, 'status', public.crm_state_json(v_new),
                           'changed', false, 'version', c_version, 'event_id', null)));
    end if;
    if v_kind = 'agent' and c_status is not null and c_source = 'founder' then
      return public.crm_refusal(409, 'FOUNDER_DECISION',
                                    'the founder set this status; only the founder changes it',
                                    jsonb_build_object('allowed', '[]'::jsonb));
    end if;
    if v_status is not null and (v_bought or v_paid) then
      return public.crm_refusal(422, 'PERSON_BOUGHT', 'a buyer cannot be closed', null);
    end if;
    if v_kind = 'agent' then
      v_allowed := array['declined', 'postponed'];
      -- From open: the person wrote, our follow-up came after, then silence. A
      -- closed status (agent / AI) may change to any closed one.
      if c_status is not null
         or (v_in is not null and v_out is not null and v_out > v_in
             and v_out <= now() - v_quiet) then
        v_allowed := array_append(v_allowed, 'no_response');
      end if;
      if c_status is not null and v_in is not null and (c_at is null or v_in > c_at) then
        v_allowed := array_prepend('open', v_allowed);
      end if;
      if not (coalesce(v_status, 'open') = any (v_allowed)) then
        return public.crm_refusal(409, 'TRANSITION_NOT_ALLOWED',
                                      'this status change is not allowed now',
                                      jsonb_build_object('allowed', to_jsonb(v_allowed)));
      end if;
    end if;
  end if;

  -- The application: legacy / ai always (as before); api mirrors a change.
  if v_found and (v_mode <> 'api' or not v_same) then
    if v_status is null then
      update public.crm_applications
         set lead_status = null, lead_status_reason = null, lead_status_note = null,
             lead_status_until = null, lead_status_at = null, lead_status_by = null,
             lead_status_source = null, ai_status_suggest = null, ai_status_reason = null,
             lead_status_reopened_at = v_at
       where id = p_application;
    else
      update public.crm_applications
         set lead_status = v_status, lead_status_reason = v_reason, lead_status_note = v_note,
             lead_status_until = v_until, lead_status_at = v_at,
             -- legacy: the operator's tg as the application row always kept it (founder or not).
             lead_status_by = case when v_kind = 'founder' or v_mode = 'legacy' then v_tg end,
             -- CHECK: founder | ai. An agent is stored as founder; the event
             -- says who it was.
             lead_status_source = case when v_kind = 'ai' then 'ai' else 'founder' end,
             ai_status_suggest = null, ai_status_reason = null,
             followup_kind = null, followup_touch = null, followup_due_at = null,
             followup_reason = null, followup_draft = null, followup_updated_at = null
       where id = p_application;
    end if;
  end if;

  if v_root is null then
    return jsonb_build_object('written', true, 'found', true, 'person_id', null,
                              'changed', false, 'event_id', null);
  end if;

  if not v_same then
    v_version := c_version + 1;
    v_new := v_cur;
    v_new.person_id := v_root;
    v_new.status := v_status;
    v_new.status_reason := case when v_status is null then null else v_reason end;
    v_new.status_note := case when v_status is null then null else v_note end;
    v_new.status_until := case when v_status is null then null else v_until end;
    v_new.status_source := v_kind;
    v_new.status_at := v_at;
    v_new.status_by := left(v_actor, 80);
    v_new.status_by_tg := v_tg;
    v_new.reopened_at := case when v_status is null and c_status is not null then v_at
                              else c_reopened end;
    v_new.version := v_version;
    v_new.updated_at := now();
    insert into public.crm_state select (v_new).*
    on conflict (person_id) do update
       set status = excluded.status, status_reason = excluded.status_reason,
           status_note = excluded.status_note, status_until = excluded.status_until,
           status_source = excluded.status_source, status_at = excluded.status_at,
           status_by = excluded.status_by, status_by_tg = excluded.status_by_tg,
           reopened_at = excluded.reopened_at, version = excluded.version,
           updated_at = excluded.updated_at;
    v_event := public.crm_event(
      v_root, 'status_changed', p_ctx,
      jsonb_build_object('from', coalesce(c_status, 'open'), 'to', coalesce(v_status, 'open'),
                         'reason', v_reason, 'until', v_until, 'source', v_kind,
                         'from_source', c_source, 'mode', v_mode,
                         'application_id', case when v_found then p_application end),
      null, (p_req->'evidence_msg'->>'chat_tg_id')::bigint,
      (p_req->'evidence_msg'->>'msg_id')::bigint);
  else
    v_version := c_version;
    v_new := v_cur;
  end if;

  if v_mode <> 'api' then
    return jsonb_build_object('written', true, 'found', true, 'person_id', v_root,
                              'changed', not v_same, 'event_id', v_event);
  end if;
  v_out_json := jsonb_build_object('http', 200, 'body', jsonb_build_object(
    'person_id', v_root, 'status', public.crm_state_json(v_new), 'changed', true,
    'version', v_version, 'event_id', v_event));
  return public.crm_idem_put(p_ctx, v_out_json);
end
$$;

CREATE FUNCTION public.crm_state_json(p_state public.crm_state) RETURNS jsonb
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select jsonb_build_object(
    'value', coalesce(p_state.status, 'open'), 'reason', p_state.status_reason,
    'note', p_state.status_note, 'until', p_state.status_until,
    'source', p_state.status_source, 'at', p_state.status_at, 'by', p_state.status_by,
    'reopened_at', p_state.reopened_at);
$$;

CREATE FUNCTION public.crm_state_of(p_person uuid) RETURNS jsonb
    LANGUAGE plpgsql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_root uuid := public.crm_person_root(p_person);
  v_cur  public.crm_state;
begin
  if v_root is null then
    return null;
  end if;
  v_cur := public.crm_current(v_root);
  if v_cur.person_id is null then
    return null;
  end if;
  return to_jsonb(v_cur) || jsonb_build_object('person_id', v_root);
end
$$;

CREATE FUNCTION public.crm_status_observe() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_stack text;
  v_rpc   boolean;
begin
  -- A frame «PL/pgSQL function [public.]crm_set_status(…) line …» (or one of
  -- the two inbound RPCs) on a line of the stack with no quoted statement text
  -- before the name: the write runs inside a status RPC.
  get diagnostics v_stack = pg_context;
  v_rpc := v_stack ~ '(^|\n)[^\n"]* (public\.)?crm_(set_status|inbound|inbound_tg)\(';
  if not v_rpc then
    -- Raw: a write that keeps the value changes no status; a new open
    -- application is an accepted creation.
    if tg_op = 'UPDATE' and new.lead_status is not distinct from old.lead_status then
      return null;
    end if;
    if tg_op = 'INSERT' and new.lead_status is null then
      return null;
    end if;
  end if;
  insert into public.crm_application_status_provenance as p
         (application_id, origin)
  values (new.id, case when v_rpc then 'rpc' else 'external' end)
  on conflict (application_id) do update
     set origin = excluded.origin, write_version = p.write_version + 1, updated_at = now();
  return null;
end
$$;

CREATE FUNCTION public.crm_tg_of(p_people uuid[]) RETURNS bigint[]
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $_$
  select coalesce(array_agg(distinct x.tg order by x.tg), '{}')
    from (select o.value::bigint as tg from public.crm_person_owners o
           where o.person_id = any (p_people) and o.kind = 'tg_id'
             and o.value ~ '^[0-9]{1,18}$'
          union
          select l.source_id::bigint from public.crm_person_links l
           where l.person_id = any (p_people) and l.source_table = 'crm_dm_messages'
             and l.source_id ~ '^[0-9]{1,18}$') x;
$_$;

CREATE FUNCTION public.crm_update_tags(p_person uuid, p_tg_ids jsonb, p_req jsonb, p_ctx jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $_$
declare
  v_hit     jsonb;
  v_root    uuid;
  v_closure uuid[];
  v_tgs     bigint[];
  v_item    jsonb;
  v_tg      bigint;
  v_changed boolean;
  v_r       jsonb;
  v_n       int;
  v_action  text;
  v_added   jsonb := '[]'::jsonb;
  v_removed jsonb := '[]'::jsonb;
  v_set_by  text := left('crm:' || coalesce(p_ctx->>'actor', '-'), 64);
begin
  v_hit := public.crm_idem_get(p_ctx);
  if v_hit is not null then
    return v_hit;
  end if;
  -- The people mutex, WAITING, at
  -- most 2s (then 55P03), held to the commit: no merge / unmerge / linker pass
  -- changes the root, the closure or the ownership (so the TG set) between
  -- their capture here and the writes below. Everything is read AFTER the
  -- mutex: anything the caller resolved before it (a TG list) may already be
  -- stale and is never used – a stale closure or TG set would delete the tag
  -- of a person unmerged meanwhile. Order: mutex → CRM lock → per-tg tag locks; nothing
  -- takes them the other way round (merge / unmerge / the linker take no CRM
  -- or tag lock).
  perform public.crm_mutex_wait();
  v_root := public.crm_person_root(p_person);
  if v_root is null then
    return public.crm_refusal(404, 'PERSON_NOT_FOUND', 'person not found', null);
  end if;
  perform public.crm_lock(v_root);
  v_closure := public.crm_closure(v_root);
  -- The complete current TG set, from the ownership of the closure, under the
  -- mutex (the same numeric filter as crm_people_tg_ids). p_tg_ids is
  -- NOT read: the caller's list was resolved before the mutex and may be stale
  -- (a loser unmerged meanwhile is independent again, its tag is not ours).
  select coalesce(array_agg(distinct o.value::bigint order by o.value::bigint),
                  array[]::bigint[]) into v_tgs
    from public.crm_person_owners o
   where o.person_id = any (v_closure)
     and o.kind = 'tg_id'
     and o.value ~ '^[0-9]{1,18}$';
  foreach v_action in array array['add', 'remove']
  loop
    for v_item in select x from jsonb_array_elements(coalesce(p_req->v_action, '[]'::jsonb)) x
    loop
      v_changed := false;
      -- A person with Telegram: the tag rows of every tg id (the screen).
      foreach v_tg in array v_tgs
      loop
        v_r := public.crm_lead_tag_manual(v_tg, v_item->>'kind', v_item->>'tag',
                                              v_action, v_set_by);
        v_changed := v_changed or coalesce((v_r->>'changed')::boolean, false);
      end loop;
      if v_action = 'add' and cardinality(v_tgs) = 0
         and not exists (select 1 from public.crm_person_tag_sources s
                          where s.person_id = any (v_closure)
                            and s.kind = v_item->>'kind' and s.tag = v_item->>'tag') then
        insert into public.crm_person_tag_sources
               (source_key, person_id, kind, tag, origin, set_by)
        values ('person:' || v_root::text, v_root, v_item->>'kind', v_item->>'tag',
                'manual', v_set_by)
        on conflict (source_key, kind, tag) do nothing;
        get diagnostics v_n = row_count;
        v_changed := v_changed or v_n > 0;
      elsif v_action = 'remove' then
        delete from public.crm_person_tag_sources s
         where s.person_id = any (v_closure)
           and s.kind = v_item->>'kind' and s.tag = v_item->>'tag';
        get diagnostics v_n = row_count;
        v_changed := v_changed or v_n > 0;
      end if;
      if v_changed then
        perform public.crm_event(
          v_root, case when v_action = 'add' then 'tag_added' else 'tag_removed' end, p_ctx,
          jsonb_build_object('kind', v_item->>'kind', 'tag', v_item->>'tag'));
        if v_action = 'add' then
          v_added := v_added || jsonb_build_array(v_item);
        else
          v_removed := v_removed || jsonb_build_array(v_item);
        end if;
      end if;
    end loop;
  end loop;
  return public.crm_idem_put(p_ctx, jsonb_build_object('http', 200, 'body',
    jsonb_build_object('person_id', v_root, 'added', v_added, 'removed', v_removed,
                       'tags', coalesce(public.crm_lead_tags_of(v_tgs), '[]'::jsonb)
                               || public.crm_person_tags_direct_json(v_closure))));
end
$_$;
