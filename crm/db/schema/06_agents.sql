-- Functions: agent registry, keys, assignments, metrics.
-- Schema dump (pg_dump --schema-only). Plain PostgreSQL 16+.
set client_encoding = 'UTF8';
set standard_conforming_strings = on;
set check_function_bodies = false;
set client_min_messages = warning;

CREATE FUNCTION public.crm_agent_actor_refusal(p_ctx jsonb) RETURNS jsonb
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select case when public.crm_agent_of(nullif(p_ctx->>'actor', '')) is not null
              then public.crm_refusal(403, 'FOUNDER_KEY_REQUIRED',
                                          'an agent key never acts as the founder', null) end;
$$;

CREATE FUNCTION public.crm_agent_assign(p_name text, p_req jsonb, p_ctx jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $_$
declare
  v_agent   public.crm_agents;
  v_pol     public.crm_policy := public.crm_policy_row();
  v_skills  jsonb := coalesce(p_req->'skills', '[]'::jsonb);
  v_rules   jsonb := coalesce(p_req->'rules', '[]'::jsonb);
  v_ovr     jsonb := coalesce(p_req->'overrides', '{}'::jsonb);
  v_version text;
  v_prev    text;
  v_row     public.crm_agent_assignments;
  k         text;
  v_int     int;
  v_start   time;
  v_end     time;
  v_widens  text;
  v_no      jsonb := public.crm_agent_actor_refusal(p_ctx);
begin
  if v_no is not null then
    return v_no;
  end if;
  if jsonb_typeof(v_skills) <> 'array' or jsonb_array_length(v_skills) > 10
     or jsonb_typeof(v_rules) <> 'array' or jsonb_array_length(v_rules) > 20
     or jsonb_typeof(v_ovr) <> 'object'
     or exists (select 1 from jsonb_array_elements(v_skills) s
                 where jsonb_typeof(s) <> 'object'
                    or coalesce(s->>'name', '') !~ '^[a-z0-9][a-z0-9_.-]{0,63}$'
                    or coalesce(s->>'version', '') !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,39}$'
                    or (select count(*) from jsonb_object_keys(s)) <> 2)
     or (select count(distinct s->>'name') from jsonb_array_elements(v_skills) s)
        <> jsonb_array_length(v_skills)
     or exists (select 1 from jsonb_array_elements(v_rules) r
                 where jsonb_typeof(r) <> 'object'
                    or coalesce(r->>'ref', '') !~ '^[A-Za-z0-9_][A-Za-z0-9_./*-]{0,119}$'
                    or r->>'ref' like '%..%'
                    or (r ? 'version' and coalesce(r->>'version', '')
                                          !~ '^[A-Za-z0-9][A-Za-z0-9._+-]{0,39}$')
                    or exists (select 1 from jsonb_object_keys(r) x
                                where x not in ('ref', 'version'))) then
    return public.crm_refusal(422, 'VALIDATION_ERROR', 'invalid skills or rules', null);
  end if;
  for k in select jsonb_object_keys(v_ovr) loop
    begin
      case k
        when 'window_start' then
          v_start := (v_ovr->>k)::time;
          if v_start < v_pol.window_start then v_widens := k; end if;
        when 'window_end' then
          v_end := (v_ovr->>k)::time;
          if v_end > v_pol.window_end then v_widens := k; end if;
        when 'max_turns_per_silence' then
          v_int := (v_ovr->>k)::int;
          if v_int < 1 then raise exception using errcode = '22023'; end if;
          if v_int > v_pol.max_turns_per_silence then v_widens := k; end if;
        when 'key_followups_per_day' then
          v_int := (v_ovr->>k)::int;
          if v_int < 1 then raise exception using errcode = '22023'; end if;
          if v_int > v_pol.key_followups_per_day then v_widens := k; end if;
        when 'followup_after_hours' then
          v_int := (v_ovr->>k)::int;
          if v_int > 720 then raise exception using errcode = '22023'; end if;
          if v_int < v_pol.followup_after_hours then v_widens := k; end if;
        when 'followup_cooldown_days' then
          v_int := (v_ovr->>k)::int;
          if v_int > 90 then raise exception using errcode = '22023'; end if;
          if v_int < v_pol.followup_cooldown_days then v_widens := k; end if;
        when 'reply_within_minutes' then
          v_int := (v_ovr->>k)::int;
          if v_int < 1 then raise exception using errcode = '22023'; end if;
          if v_int > 10 then v_widens := k; end if;
        else
          raise exception using errcode = '22023';
      end case;
    exception when others then
      return public.crm_refusal(422, 'VALIDATION_ERROR', 'invalid override',
                                    jsonb_build_object('field', k));
    end;
    if v_widens is not null then
      return public.crm_refusal(422, 'OVERRIDE_WIDENS',
                                    'an agent override may only tighten the server policy',
                                    jsonb_build_object('field', v_widens));
    end if;
  end loop;
  if coalesce(v_start, v_pol.window_start) >= coalesce(v_end, v_pol.window_end) then
    return public.crm_refusal(422, 'VALIDATION_ERROR', 'window_start must be before window_end',
                                  jsonb_build_object('field', 'window_start'));
  end if;
  select string_agg((s->>'name') || '@' || (s->>'version'), ',' order by s->>'name')
    into v_version from jsonb_array_elements(v_skills) s;
  if char_length(v_version) > 200 then
    return public.crm_refusal(422, 'VALIDATION_ERROR',
                                  'skills: name@version,… is longer than 200',
                                  jsonb_build_object('field', 'skills', 'max_length', 200));
  end if;

  select * into v_agent from public.crm_agents where name = p_name for update;
  if not found then
    return public.crm_refusal(404, 'AGENT_NOT_FOUND', 'no such agent', null);
  end if;
  update public.crm_agent_assignments set superseded_at = now()
   where agent_id = v_agent.id and superseded_at is null
  returning skill_version into v_prev;
  insert into public.crm_agent_assignments (agent_id, skills, rules, overrides,
                                                skill_version, set_by)
  values (v_agent.id, v_skills, v_rules, v_ovr, v_version,
          left(coalesce(nullif(p_ctx->>'actor', ''), 'system'), 80))
  returning * into v_row;
  perform public.crm_agent_log_add(v_agent.id, 'assignment_set', p_ctx, null, null,
    jsonb_build_object('skill_version', v_version, 'previous', v_prev,
                       'skills', jsonb_array_length(v_skills), 'rules', jsonb_array_length(v_rules),
                       'overrides', (select coalesce(jsonb_agg(x order by x), '[]'::jsonb)
                                       from jsonb_object_keys(v_ovr) x)));
  return jsonb_build_object('http', 200, 'body', jsonb_build_object('agent', v_agent.name)
                                                   || public.crm_agent_assignment_json(v_row));
end
$_$;


SET default_tablespace = '';

SET default_table_access_method = heap;

CREATE FUNCTION public.crm_agent_assignment_json(p_row public.crm_agent_assignments) RETURNS jsonb
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select case when p_row.id is null then null else jsonb_build_object(
    'skills', p_row.skills, 'rules', p_row.rules, 'overrides', p_row.overrides,
    'skill_version', p_row.skill_version, 'set_by', p_row.set_by, 'set_at', p_row.set_at,
    'superseded_at', p_row.superseded_at) end;
$$;

CREATE FUNCTION public.crm_agent_bound_verdict(p_apps jsonb, p_inbound timestamp with time zone, p_tail jsonb) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  with t as (
    select (x.m->>'chat_tg_id')::bigint as chat, (x.m->>'msg_id')::bigint as msg,
           (x.m->>'sent_at')::timestamptz as at, x.o
      from jsonb_array_elements(case when jsonb_typeof(p_tail) = 'array' then p_tail
                                     else '[]'::jsonb end) with ordinality as x(m, o)
  ),
  a as (
    select (v->>'ai_needs_reply')::boolean as flag,
           (v->>'ai_needs_reply_inbound_msg_id')::bigint as msg,
           (v->>'ai_needs_reply_inbound_at')::timestamptz as at,
           (v->>'tg_id')::bigint as tg
      from jsonb_array_elements(case when jsonb_typeof(p_apps) = 'array' then p_apps
                                     else '[]'::jsonb end) v
     where jsonb_typeof(v->'ai_needs_reply') = 'boolean'
  )
  select case
    when p_inbound is null then null
    when (select count(*) from t) >= 20
         and coalesce((select t.at from t order by t.o desc limit 1) >= p_inbound, true)
      then null
    else (select bool_or(a.flag) from a
           where case when a.msg is not null then
                   exists (select 1 from t n
                            where n.o = 1 and n.at >= p_inbound and n.msg = a.msg
                              and n.chat = a.tg
                              and not exists (select 1 from t m
                                               where m.o > 1 and m.at = n.at
                                                 and m.chat is distinct from n.chat))
                 else a.at = p_inbound
                      and (select count(*) from t where t.at = p_inbound) = 1 end)
  end;
$$;

CREATE FUNCTION public.crm_agent_create(p_req jsonb, p_ctx jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_row  public.crm_agents;
  v_keys text[] := '{}';
  v_no   jsonb := public.crm_agent_actor_refusal(p_ctx);
begin
  if v_no is not null then
    return v_no;
  end if;
  -- an agent named like an active founder key would make it an agent key
  -- (the table's rows here; the backend checks the env keys, founder_names).
  -- checked under the key lock – a founder key write of this name in
  -- flight is waited for and seen; one started later waits for this commit.
  perform public.crm_agent_name_lock();
  if exists (select 1 from public.crm_api_keys k
              where k.name = p_req->>'name' and k.revoked_at is null
                and 'crm:founder' = any (k.scopes))
     or (jsonb_typeof(p_req->'founder_names') = 'array'
         and p_req->'founder_names' ? (p_req->>'name')) then
    return public.crm_refusal(409, 'FOUNDER_KEY_NAME',
                                  'a crm:founder key has this name: never an agent''s',
                                  jsonb_build_object('name', p_req->>'name'));
  end if;
  begin
    insert into public.crm_agents (name, owner, host, purpose, status, created_by)
    values (public.crm_agent_text(p_req, 'name'), public.crm_agent_text(p_req, 'owner'),
            public.crm_agent_text(p_req, 'host'), public.crm_agent_text(p_req, 'purpose'),
            coalesce(public.crm_agent_text(p_req, 'status'), 'active'),
            left(p_ctx->>'actor', 80))
    on conflict (name) do nothing
    returning * into v_row;
  exception when check_violation or not_null_violation or invalid_parameter_value then
    return public.crm_refusal(422, 'VALIDATION_ERROR', 'invalid agent fields', null);
  end;
  if v_row.id is null then
    return public.crm_refusal(409, 'AGENT_EXISTS', 'an agent of this name exists',
                                  jsonb_build_object('name', p_req->>'name'));
  end if;
  perform public.crm_agent_log_add(v_row.id, 'agent_created', p_ctx, null, null,
    jsonb_build_object('status', v_row.status));
  -- Registered directly as retired: the keys of its name stored before (legacy,
  -- unlinked) are revoked as by a retirement.
  if v_row.status = 'retired' then
    v_keys := public.crm_agent_revoke_owned(v_row.id, v_row.name, null, p_ctx,
      jsonb_build_object('source', 'table', 'reason', 'agent_retired'));
  end if;
  return jsonb_build_object('http', 201, 'body', public.crm_agent_json(v_row)
                                                   || jsonb_build_object('keys_revoked',
                                                                         to_jsonb(v_keys)));
end
$$;

CREATE FUNCTION public.crm_agent_issue_key(p_name text, p_req jsonb, p_ctx jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $_$
declare
  v_agent    public.crm_agents;
  v_sha      text := lower(coalesce(p_req->>'sha256', ''));
  v_scopes   text[];
  v_unknown  text[];
  v_reserved text[];
  v_name     text;
  v_expires  timestamptz;
  v_note     text;
  v_key      public.crm_api_keys;
  n          int;
  v_no       jsonb := public.crm_agent_actor_refusal(p_ctx);
begin
  if v_no is not null then
    return v_no;
  end if;
  if v_sha !~ '^[0-9a-f]{64}$' then
    return public.crm_refusal(422, 'VALIDATION_ERROR', 'sha256 is not a hex digest', null);
  end if;
  if jsonb_typeof(p_req->'scopes') is distinct from 'array'
     or jsonb_array_length(p_req->'scopes') = 0
     or exists (select 1 from jsonb_array_elements(p_req->'scopes') s
                 where jsonb_typeof(s) <> 'string') then
    return public.crm_refusal(422, 'SCOPES_INVALID', 'scopes: a non-empty list is required',
                                  jsonb_build_object('unknown', '[]'::jsonb));
  end if;
  select array_agg(s order by o), array_agg(s order by o) filter (
           where not s = any (public.crm_agent_scopes_allowed()))
    into v_scopes, v_unknown
    from (select s, min(o) as o
            from jsonb_array_elements_text(p_req->'scopes') with ordinality as x(s, o)
           group by s) d;
  if v_unknown is not null then
    return public.crm_refusal(422, 'SCOPES_INVALID', 'scopes: unknown scope',
                                  jsonb_build_object('unknown', to_jsonb(v_unknown)));
  end if;
  -- The delegation ceiling (app.crm_agents.DELEGABLE_SCOPES): every allowed
  -- scope but crm:founder, whatever the calling founder key's own operational
  -- scopes (the backend authorises crm:founder only; the key gets exactly the
  -- requested scopes). crm:founder is never issued through the registry: a
  -- stolen founder key must not mint a founder key that outlives its own
  -- revocation (stored by hand only).
  if 'crm:founder' = any (v_scopes) then
    return public.crm_refusal(422, 'SCOPE_NOT_ISSUABLE',
                                  'crm:founder is not issued through the registry',
                                  jsonb_build_object('scopes', jsonb_build_array('crm:founder')));
  end if;
  begin
    v_expires := (p_req->>'expires_at')::timestamptz;
    v_note := public.crm_agent_text(p_req, 'note');
    v_name := public.crm_agent_text(p_req, 'key_name');
  exception when others then
    return public.crm_refusal(422, 'VALIDATION_ERROR', 'invalid key fields', null);
  end;
  if v_expires is not null and v_expires <= now() then
    return public.crm_refusal(422, 'VALIDATION_ERROR', 'expires_at is in the past', null);
  end if;
  if v_note is not null and char_length(v_note) > 200 then
    return public.crm_refusal(422, 'VALIDATION_ERROR', 'note is longer than 200', null);
  end if;
  if v_name is not null and v_name !~ '^[a-z0-9][a-z0-9_.-]{0,39}$' then
    return public.crm_refusal(422, 'VALIDATION_ERROR', 'key_name is invalid', null);
  end if;
  select coalesce(array_agg(x), '{}') into v_reserved
    from jsonb_array_elements_text(case when jsonb_typeof(p_req->'reserved_names') = 'array'
                                        then p_req->'reserved_names' else '[]'::jsonb end) x;

  select * into v_agent from public.crm_agents where name = p_name for update;
  if not found then
    return public.crm_refusal(404, 'AGENT_NOT_FOUND', 'no such agent', null);
  end if;
  if v_agent.status = 'retired' then
    return public.crm_refusal(409, 'AGENT_RETIRED', 'a retired agent gets no key', null);
  end if;
  -- Key names are global (unique): one issue at a time.
  perform pg_advisory_xact_lock(hashtextextended('crm_crm:agent_keys', 0));
  if v_name is null then
    v_name := v_agent.name;
    n := 1;
    while v_name = any (v_reserved)
          or exists (select 1 from public.crm_api_keys k where k.name = v_name) loop
      n := n + 1;
      if n > 999 then
        return public.crm_refusal(409, 'KEY_NAME_TAKEN', 'no free key name', null);
      end if;
      v_name := left(v_agent.name, 36) || '-' || n::text;
    end loop;
  elsif v_name = any (v_reserved)
        or exists (select 1 from public.crm_api_keys k where k.name = v_name) then
    return public.crm_refusal(409, 'KEY_NAME_TAKEN', 'a key of this name exists',
                                  jsonb_build_object('key_name', v_name));
  end if;
  begin
    insert into public.crm_api_keys (name, key_sha256, scopes, note, expires_at, agent_id)
    values (v_name, v_sha, v_scopes, v_note, v_expires, v_agent.id)
    returning * into v_key;
  exception
    when unique_violation then
      return public.crm_refusal(409, 'KEY_EXISTS', 'this key is stored already', null);
    when check_violation then
      -- The table's scope check is narrower.
      return public.crm_refusal(422, 'SCOPES_INVALID', 'scopes: not allowed by the key table',
                                    jsonb_build_object('unknown', '[]'::jsonb));
  end;
  perform public.crm_agent_log_add(v_agent.id, 'key_issued', p_ctx, v_key.name,
    left(v_key.key_sha256, 8),
    jsonb_build_object('scopes', to_jsonb(v_key.scopes), 'expires_at', v_key.expires_at));
  return jsonb_build_object('http', 201, 'body', jsonb_build_object(
    'agent', v_agent.name, 'key_name', v_key.name, 'sha256_prefix', left(v_key.key_sha256, 8),
    'scopes', to_jsonb(v_key.scopes), 'issued_at', v_key.created_at,
    'expires_at', v_key.expires_at, 'note', v_key.note));
end
$_$;

CREATE FUNCTION public.crm_agent_json(p_agent public.crm_agents) RETURNS jsonb
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select jsonb_build_object(
    'name', p_agent.name, 'owner', p_agent.owner, 'host', p_agent.host,
    'purpose', p_agent.purpose, 'status', p_agent.status, 'created_at', p_agent.created_at,
    'updated_at', p_agent.updated_at,
    'keys', coalesce((select jsonb_agg(public.crm_agent_key_json(k) order by k.created_at, k.id)
                        from public.crm_api_keys k
                       where public.crm_agent_owns_key(k.agent_id, k.name, p_agent.id,
                                                           p_agent.name)), '[]'::jsonb),
    'assignment', (select public.crm_agent_assignment_json(s)
                     from public.crm_agent_assignments s
                    where s.agent_id = p_agent.id and s.superseded_at is null));
$$;

CREATE FUNCTION public.crm_agent_key_json(p_key public.crm_api_keys) RETURNS jsonb
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select jsonb_build_object(
    'name', p_key.name, 'source', 'table', 'sha256_prefix', left(p_key.key_sha256, 8),
    'scopes', to_jsonb(p_key.scopes), 'issued_at', p_key.created_at,
    'expires_at', p_key.expires_at, 'revoked_at', p_key.revoked_at, 'note', p_key.note,
    'state', case when p_key.revoked_at is not null then 'revoked'
                  when p_key.expires_at is not null and p_key.expires_at <= now() then 'expired'
                  else 'active' end);
$$;

CREATE FUNCTION public.crm_agent_key_no_founder() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
begin
  if new.revoked_at is null and 'crm:founder' = any (new.scopes) then
    perform public.crm_agent_name_lock();
    if new.agent_id is not null
       or exists (select 1 from public.crm_agents a where a.name = new.name) then
      raise exception 'crm_api_keys: an agent key never holds crm:founder (key %)', new.name
        using errcode = '23514';
    end if;
  end if;
  return new;
end
$$;

CREATE FUNCTION public.crm_agent_log_add(p_agent bigint, p_kind text, p_ctx jsonb, p_key text, p_key_sha8 text, p_payload jsonb) RETURNS void
    LANGUAGE sql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $_$
  insert into public.crm_agent_log (agent_id, kind, actor, actor_sha8, key_name, key_sha8,
                                        payload)
  values (p_agent, p_kind, left(coalesce(nullif(p_ctx->>'actor', ''), 'system'), 80),
          case when p_ctx->>'actor_sha8' ~ '^[0-9a-f]{8}$' then p_ctx->>'actor_sha8' end,
          p_key, p_key_sha8, jsonb_strip_nulls(coalesce(p_payload, '{}'::jsonb)));
$_$;

CREATE FUNCTION public.crm_agent_log_json(p_row public.crm_agent_log) RETURNS jsonb
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select jsonb_build_object('kind', p_row.kind, 'actor', p_row.actor,
                            'actor_sha8', p_row.actor_sha8, 'key_name', p_row.key_name,
                            'key_sha8', p_row.key_sha8, 'payload', p_row.payload, 'at', p_row.at);
$$;

CREATE FUNCTION public.crm_agent_metrics(p_from timestamp with time zone, p_to timestamp with time zone, p_agent text DEFAULT NULL::text, p_group text DEFAULT NULL::text, p_now timestamp with time zone DEFAULT NULL::timestamp with time zone) RETURNS jsonb
    LANGUAGE plpgsql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_now   timestamptz := coalesce(p_now, now());
  v_lo    timestamptz;
  v_by    boolean := p_group = 'skill_version';
  v_pay   boolean := false;
  v_links boolean := to_regclass('public.crm_payment_links') is not null;
  v_today date := (coalesce(p_now, now()) at time zone 'Europe/Moscow')::date;
  v_pol   public.crm_policy := public.crm_policy_row();
  v_win   interval;
  v_out   jsonb;
  v_status bigint[] := '{}';
begin
  v_win := make_interval(mins => v_pol.reserve_minutes + v_pol.reconcile_minutes);
  if p_from is null or p_to is null or p_from >= p_to or p_to - p_from > interval '90 days' then
    raise exception 'crm_agent_metrics: bad period (from < to, at most 90 days)'
      using errcode = '22023';
  end if;
  if p_group is not null and p_group <> 'skill_version' then
    raise exception 'crm_agent_metrics: bad group_by' using errcode = '22023';
  end if;
  v_lo := least(p_from, v_now) - interval '30 days';
  -- The chats the DM archiver has a verdict on (optional): no
  -- registration's first-message stamp counts there (/debts).
  if to_regclass('public.crm_dm_chat_status') is not null then
    execute 'select coalesce(array_agg(tg_id), ''{}'') from public.crm_dm_chat_status'
      into v_status;
  end if;
  if to_regclass('public.crm_payment_observer') is not null then
    execute 'select exists (select 1 from public.crm_payment_observer '
            'where last_run_at is not null or last_full_at is not null)' into v_pay;
  end if;

  with
  dm as (
    select d.chat_tg_id as chat, d.msg_id, d.author, d.sent_at
      from public.crm_dm_messages d
     where d.sent_at >= v_lo and d.sent_at <= v_now
  ),
  chats as (
    select c.chat, public.crm_person_of_chat(c.chat) as person
      from (select distinct dm.chat from dm) c
  ),
  permits as (
    select p.id, public.crm_person_root(p.person_id) as person,
           coalesce(p.sent_at, p.confirmed_at, p.finished_at, p.created_at) as at,
           p.state, p.channel, p.parts, p.created_at as reserved_at, p.chat_tg_id, p.msg_ids,
           p.inbound_at,
           coalesce(r.actor, p.key_name) as actor,
           coalesce(r.actor_kind, case when p.rule = 'outbox' then 'system' else 'agent' end)
             as actor_kind,
           r.agent_id, r.skill_version
      from public.crm_contact_permits p
      left join public.crm_events r on r.id = p.reserved_event_id
     where p.state in ('sent', 'confirmed', 'failed')
       and coalesce(p.sent_at, p.confirmed_at, p.finished_at, p.created_at) >= v_lo
       and coalesce(p.sent_at, p.confirmed_at, p.finished_at, p.created_at) <= v_now
  ),
  -- The archived founder messages that are a permit's send: by its msg_ids,
  -- or – a DM send reported «sent» without msg_ids (reconcile may never match
  -- it) – the first `parts` founder messages of the permit's chat (its
  -- chat_tg_id; unknown: the person's chats) within the reservation + reconcile
  -- window after the reservation. Never a hand reply in another chat.
  claimed as (
    select pc.chat_tg_id as chat, unnest(pc.msg_ids) as msg_id
      from public.crm_contact_permits pc
     where pc.channel = 'founder_dm' and pc.chat_tg_id is not null
       and cardinality(pc.msg_ids) > 0 and pc.created_at >= v_lo - interval '1 day'
    union
    select x.chat, x.msg_id
      from (select dm.chat, dm.msg_id, l.parts,
                   row_number() over (partition by l.id order by dm.sent_at, dm.msg_id) as rn
              from permits l
              join chats c on c.person = l.person
              join dm on dm.chat = c.chat and dm.author = 'founder'
                     and dm.sent_at >= l.reserved_at and dm.sent_at <= l.reserved_at + v_win
                     and (l.chat_tg_id is null or dm.chat = l.chat_tg_id)
             where l.channel = 'founder_dm' and l.state in ('sent', 'confirmed')
               and cardinality(l.msg_ids) = 0) x
     where x.rn <= x.parts
  ),
  ins as (
    select public.crm_person_root(e.person_id) as person, e.created_at as at,
           null::bigint as chat, null::bigint as msg
      from public.crm_events e
     where e.kind = 'contact_inbound' and e.created_at >= v_lo and e.created_at <= v_now
    union all
    select c.person, dm.sent_at, dm.chat, dm.msg_id from dm join chats c on c.chat = dm.chat
     where dm.author = 'lead' and c.person is not null
  ),
  -- A permit's time is the server's (sent_at: a fraction of a second after the
  -- Telegram date of its message). Its archived message (msg_ids) gives the
  -- turn its place in the chat: that message's date and msg_id. A Telegram send
  -- without one sorts at the start of its second (the rule: ours before the
  -- person's message of that second – fail-safe toward a debt), unless its
  -- reservation saw an inbound of that very second (inbound_at): then at its
  -- own time, after that inbound (crm_turns).
  outs as (
    select p.person,
           case when d.msg_id is not null then d.sent_at
                when p.channel in ('founder_dm', 'crm_bot')
                     and (p.inbound_at is null or p.inbound_at < date_trunc('second', p.at))
                  then date_trunc('second', p.at)
                else p.at end as at,
           p.actor, p.actor_kind, p.agent_id, p.skill_version, d.chat, d.msg_id as msg
      from permits p
      -- Only a founder_dm permit's msg_ids are the founder DM archive's ids:
      -- an crm_bot permit's are the bot's own and never match it.
      left join dm d on p.channel = 'founder_dm' and d.chat = p.chat_tg_id
                    and d.msg_id = p.msg_ids[1]
     where p.state in ('sent', 'confirmed') and p.actor_kind in ('agent', 'founder')
    union all
    -- A founder-account message no permit claims is the founder's only when
    -- the owner marked it «mine» (crm_unlogged.origin owner); else nobody
    -- knows who sent it (an agent past the API, or the owner): «unknown».
    select c.person, dm.sent_at, o.who, o.who, null::bigint, null::text, dm.chat, dm.msg_id
      from dm join chats c on c.chat = dm.chat
      left join public.crm_unlogged u on u.chat_tg_id = dm.chat and u.msg_id = dm.msg_id
      cross join lateral (select case when u.origin = 'owner' then 'founder'
                                      else 'unknown' end as who) o
     where dm.author = 'founder' and c.person is not null
       and not exists (select 1 from claimed x where x.chat = dm.chat and x.msg_id = dm.msg_id)
  ),
  stream0 as (
    select i.person, i.at, 1 as typ, i.chat, i.msg, null::text as actor,
           null::text as actor_kind, null::bigint as agent_id, null::text as skill_version
      from ins i where i.person is not null
    union all
    select o.person, o.at, 0, o.chat, o.msg, o.actor, o.actor_kind, o.agent_id, o.skill_version
      from outs o where o.person is not null
  ),
  -- The order of one person's rows (Telegram dates are whole seconds, the
  -- rule): by time; within one second the messages of a chat keep their msg_id
  -- order, a chat whose second ends with our message first (its inbound was
  -- answered), one that ends with the person's after (owed); a row of no
  -- message (a permit without msg_ids, an e-mail) – ours before, theirs after
  -- everything of its second. Two chats in one second are unordered: never an
  -- answer to each other (fail-safe toward a debt, as /debts).
  stream1 as (
    select s.*,
           row_number() over (partition by s.person
                              order by s.at, s.rk, s.chat, s.msg, s.typ) as seq
      from (select s0.*,
                   case when s0.chat is null or s0.msg is null then
                          case when s0.typ = 0 then -1 else 2 end
                        when first_value(s0.typ) over (partition by s0.person, s0.chat, s0.at
                                                       order by s0.msg desc) = 1 then 1
                        else 0 end as rk
              from stream0 s0) s
  ),
  stream as (
    select s.*,
           max(case when s.typ = 0 then s.seq end)
             over (w rows between unbounded preceding and 1 preceding) as prev_out,
           -- «the next one after this row», read backwards: a frame with a fixed
           -- head is aggregated incrementally (a «… following and unbounded
           -- following» frame would be re-aggregated per row: quadratic).
           min(case when s.typ = 1 then s.at end)
             over (wd rows between unbounded preceding and 1 preceding) as next_in_at,
           -- The turn that answers this row (app.crm_api._after): the first
           -- turn of a LATER time, or of the same second in the same chat with
           -- a higher msg_id. Two chats in one second, or a row of no message in
           -- that second, are unordered: never an answer to each other.
           least(min(case when s.typ = 0 then s.seq end)
                   over (partition by s.person order by s.at desc
                         groups between unbounded preceding and 1 preceding),
                 min(case when s.typ = 0 and s.msg is not null then s.seq end)
                   over (partition by s.person, s.chat, s.at order by s.msg desc
                         rows between unbounded preceding and 1 preceding)) as ans
      from stream1 s
    window w as (partition by s.person order by s.seq),
           wd as (partition by s.person order by s.seq desc)
  ),
  -- A response: a turn and the EARLIEST inbound it is the first answer to (the
  -- earliest one still unanswered when it came).
  answered as (
    select i.person, i.ans, min(i.at) as at
      from stream i where i.typ = 1 and i.ans is not null
     group by i.person, i.ans
  ),
  -- The inbound no turn is after: owed.
  owed as (
    select i.person, i.seq, i.at, i.chat, i.prev_out
      from stream i where i.typ = 1 and i.ans is null
  ),
  -- The person's Telegram evidence of /debts (app.crm_api._snap_person), for
  -- each person owed a Telegram message: the applications linked to the person
  -- whose chat is the person's, the effective latest inbound (the archive and
  -- the watcher's stamps), the newest archived messages of the person (newest
  -- first, the _SAME_SECOND cap) and the watcher's outbound stamp.
  tg_owed as (
    select x.person, x.chats
      from (select o.person,
                   array(select distinct c from unnest(
                           public.crm_tg_of(public.crm_closure(o.person))
                           || array(select c.chat from chats c where c.person = o.person)) c)
                     as chats
              from (select distinct o.person from owed o where o.chat is not null) o) x
  ),
  tg_ev as (
    select t.person,
           public.crm_agent_bound_verdict(
             ap.apps,
             greatest(tl.newest, ap.lead_in, rg.reg_in),
             tl.tail) is false as acked,
           ap.stamp
      from tg_owed t
      cross join lateral (
        select coalesce(jsonb_agg(jsonb_build_object(
                 'tg_id', a.tg_id, 'ai_needs_reply', a.ai_needs_reply,
                 'ai_needs_reply_inbound_msg_id', a.ai_needs_reply_inbound_msg_id,
                 'ai_needs_reply_inbound_at', a.ai_needs_reply_inbound_at)), '[]'::jsonb)
                 as apps,
               greatest(max(a.last_lead_msg_at), max(a.dm_contacted_at)) as lead_in,
               max(a.last_founder_msg_at) as stamp
          from public.crm_applications a
         where a.tg_id = any (t.chats)
           and exists (select 1 from public.crm_person_links l
                        where l.source_table = 'crm_applications'
                          and l.source_id = a.id::text
                          and public.crm_person_root(l.person_id) = t.person)) ap
      cross join lateral (
        -- A registration's first-message stamp, not in a chat the archiver
        -- has a verdict on.
        select max(r.dm_contacted_at) as reg_in
          from public.crm_registrations r
         where r.tg_id = any (t.chats) and not (r.tg_id = any (v_status))
           and exists (select 1 from public.crm_person_links l
                        where l.source_table = 'crm_registrations'
                          and l.source_id = r.id::text
                          and public.crm_person_root(l.person_id) = t.person)) rg
      cross join lateral (
        select max(m.sent_at) as newest,
               coalesce(jsonb_agg(jsonb_build_object('chat_tg_id', m.chat_tg_id,
                                                     'msg_id', m.msg_id, 'sent_at', m.sent_at)
                                  order by m.sent_at desc, m.msg_id desc), '[]'::jsonb) as tail
          from (select d.chat_tg_id, d.msg_id, d.sent_at
                  from public.crm_dm_messages d
                 where d.chat_tg_id = any (t.chats) and d.author = 'lead'
                   and d.sent_at <= v_now
                 order by d.sent_at desc, d.msg_id desc
                 limit 20) m) tl
  ),
  -- The person's debt starts at the earliest owed inbound that is not
  -- suppressed. A Telegram inbound is suppressed by a bound «needs no answer»
  -- (crm_agent_bound_verdict IS FALSE – unknown, stale or ambiguous keeps
  -- it) and, for the debt only, by the watcher's outbound stamp newer than it
  -- (/debts: we wrote after it – no attributed turn nor response time is made
  -- of a stamp). An e-mail / call inbound is never suppressed by Telegram.
  owing as (
    select distinct on (o.person, t.tag) o.person, o.at, o.prev_out, t.tag
      from owed o
      left join tg_ev e on e.person = o.person
      cross join (values ('period'), ('debt')) t(tag)
     where not (o.chat is not null and coalesce(e.acked, false))
       and not (t.tag = 'debt' and o.chat is not null and e.stamp is not null
                and o.at < e.stamp)
     order by o.person, t.tag, o.seq
  ),
  facts as (
    -- response: the turn that answered an inbound of the period
    select 'resp'::text as m, o.actor, o.actor_kind, o.agent_id, o.skill_version,
           b.person, o.at, extract(epoch from o.at - b.at)::bigint as num, null::text as tag
      from answered b join stream o on o.person = b.person and o.seq = b.ans
     where b.at >= p_from and b.at < p_to
    union all
    -- unanswered: in the period, and the debts (>= 10 min, last 30 days) now;
    -- one per person, owed by whoever made the turn before it (none:
    -- unassigned).
    select 'unans', p.actor, coalesce(p.actor_kind, 'none'), p.agent_id, p.skill_version,
           b.person, b.at, null, b.tag
      from owing b
      left join stream p on p.person = b.person and p.seq = b.prev_out
     where (b.tag = 'period' and b.at >= p_from and b.at < p_to)
        or (b.tag = 'debt' and b.at >= v_now - interval '30 days'
            and b.at <= v_now - interval '10 minutes')
    union all
    -- our turns of the period (+ was there an inbound within 48 h)
    select 'send', o.actor, o.actor_kind, o.agent_id, o.skill_version, o.person, o.at, null,
           case when o.next_in_at is not null and o.next_in_at <= o.at + interval '48 hours'
                then 'replied' end
      from stream o
     where o.typ = 0 and o.at >= p_from and o.at < p_to
    union all
    select 'failed', p.actor, p.actor_kind, p.agent_id, p.skill_version, p.person, p.at, null,
           null
      from permits p
     where p.state = 'failed' and p.actor_kind in ('agent', 'founder')
       and p.at >= p_from and p.at < p_to
    union all
    select 'status', e.actor, e.actor_kind, e.agent_id, e.skill_version,
           e.person_id, e.created_at, null,
           case when e.payload->>'to' in ('declined', 'no_response') then 'close'
                when (case coalesce(e.payload->>'to', 'open') when 'open' then 2
                                                              when 'postponed' then 1 else 0 end)
                     > (case coalesce(e.payload->>'from', 'open') when 'open' then 2
                                                                  when 'postponed' then 1
                                                                  else 0 end)
                  then 'forward'
                else 'back' end
      from public.crm_events e
     where e.kind = 'status_changed' and e.actor_kind in ('agent', 'founder')
       and e.created_at >= p_from and e.created_at < p_to
    union all
    select 'promise', e.actor, e.actor_kind, e.agent_id, e.skill_version, pr.person_id,
           e.created_at, null,
           case when pr.due_date is not null and pr.due_date < v_today then 'overdue'
                else 'open' end
      from public.crm_promises pr
      join public.crm_events e on e.id = pr.event_id
     where pr.state = 'open' and e.actor_kind in ('agent', 'founder')
    union all
    select 'refusal', u.key_name, 'agent', u.agent_id, u.skill_version, u.person_id, u.at, null,
           u.error_code
      from public.crm_audit u
     where u.at >= p_from and u.at < p_to and u.method = 'POST'
       and u.route like '%/contact-events' and u.key_name is not null
       and u.error_code in ('OUTSIDE_WINDOW', 'DAILY_CAP', 'TOO_SOON', 'CONTACT_BLOCKED',
                            'FOLLOWUP_LIMIT', 'PERSON_CLOSED', 'PERSON_POSTPONED',
                            'PERSON_BOUGHT_NO_OUTREACH', 'NEVER_WROTE', 'INBOUND_NOT_NEW', 'INBOUND_UNKNOWN',
                            'STALE_VIEW', 'CLIENT_CARE_NOT_BUYER', 'CLIENT_CARE_PENDING',
                            'CLIENT_CARE_OWNER_REF_USED', 'CLIENT_CARE_DUPLICATE_TEXT',
                            'CLIENT_CARE_CAP')
    union all
    -- any journal row of the key in the period: the agent's row exists
    select 'write', e.actor, e.actor_kind, e.agent_id, e.skill_version, e.person_id,
           e.created_at, null, null
      from public.crm_events e
     where e.actor_kind in ('agent', 'founder')
       and e.created_at >= p_from and e.created_at < p_to
  ),
  actors as (
    select a.actor, a.agent_id, public.crm_agent_who(a.agent_id, a.actor) as who
      from (select distinct f.actor, f.agent_id from facts f
             where f.actor_kind in ('agent', 'founder')) a
  ),
  nf as (
    select f.*,
           case when f.actor_kind in ('founder', 'unknown') then f.actor_kind
                when f.actor_kind = 'agent' then 'agent' end as rk,
           case when f.actor_kind in ('founder', 'unknown') then f.actor_kind
                when f.actor_kind = 'agent' then a.who end as who,
           case when v_by and f.actor_kind = 'agent'
                then coalesce(f.skill_version, 'unknown') end as sk
      from facts f
      left join actors a on a.actor is not distinct from f.actor
                        and a.agent_id is not distinct from f.agent_id
  ),
  keys as (
    select distinct nf.rk, nf.who, nf.sk from nf where nf.rk is not null
    union
    select 'founder', 'founder', null::text
    union
    -- a registered agent without a row yet: zeros (a retired one only when asked for)
    select 'agent', ag.name, case when v_by then 'unknown' end from public.crm_agents ag
     where (ag.status <> 'retired' or ag.name = p_agent)
       and not exists (select 1 from nf where nf.rk = 'agent' and nf.who = ag.name)
  ),
  resp as (
    select rk, who, sk, count(*) as n,
           percentile_disc(0.5) within group (order by num) as med,
           percentile_disc(0.9) within group (order by num) as p90,
           count(*) filter (where num <= 600) as sla
      from nf where m = 'resp' group by rk, who, sk
  ),
  unans as (
    select rk, who, sk, count(*) filter (where tag = 'period') as period,
           count(*) filter (where tag = 'debt') as debt
      from nf where m = 'unans' and rk is not null group by rk, who, sk
  ),
  sends as (
    select rk, who, sk, count(*) as sent, count(*) filter (where tag = 'replied') as replied,
           count(distinct person) filter (where tag = 'replied') as people
      from nf where m = 'send' group by rk, who, sk
  ),
  failed as (
    select rk, who, sk, count(*) as n from nf where m = 'failed' group by rk, who, sk
  ),
  st as (
    select rk, who, sk, count(*) as total, count(*) filter (where tag = 'forward') as fwd,
           count(*) filter (where tag = 'back') as back,
           count(*) filter (where tag = 'close') as close
      from nf where m = 'status' group by rk, who, sk
  ),
  prom as (
    select rk, who, sk, count(*) as open, count(*) filter (where tag = 'overdue') as overdue
      from nf where m = 'promise' group by rk, who, sk
  ),
  refc as (
    select rk, who, sk, tag, count(*) as n from nf where m = 'refusal' group by rk, who, sk, tag
  ),
  refs as (
    select rk, who, sk, sum(n) as total,
           jsonb_object_agg(tag, n) as by_code
      from refc group by rk, who, sk
  ),
  refr as (
    select rk, who, sk, jsonb_object_agg(rule, n) as by_rule
      from (select rk, who, sk,
                   case tag when 'OUTSIDE_WINDOW' then 'window'
                            when 'DAILY_CAP' then 'limit' when 'TOO_SOON' then 'limit'
                            when 'CONTACT_BLOCKED' then 'dnc'
                            when 'FOLLOWUP_LIMIT' then 'one_followup'
                            when 'PERSON_CLOSED' then 'state' when 'PERSON_POSTPONED' then 'state'
                            when 'PERSON_BOUGHT_NO_OUTREACH' then 'state'
                            when 'CLIENT_CARE_NOT_BUYER' then 'client_care'
                            when 'CLIENT_CARE_PENDING' then 'client_care'
                            when 'CLIENT_CARE_OWNER_REF_USED' then 'client_care'
                            when 'CLIENT_CARE_DUPLICATE_TEXT' then 'client_care'
                            when 'CLIENT_CARE_CAP' then 'client_care'
                            else 'evidence' end as rule,
                   sum(n) as n
              from refc group by 1, 2, 3, 4) r
     group by rk, who, sk
  ),
  writes as (
    select rk, who, sk, count(*) as n from nf where m = 'write' group by rk, who, sk
  ),
  touch as (
    select rk, who, sk, person, min(at) as first_at
      from nf where m = 'send' group by rk, who, sk, person
  ),
  steps as (
    select t.rk, t.who, t.sk, count(*) as touched,
           count(*) filter (where exists (
             select 1 from public.crm_person_links l
               join public.crm_applications ap on ap.id::text = l.source_id
              where l.source_table = 'crm_applications'
                and l.person_id = any (public.crm_closure(t.person))
                and ap.created_at <= t.first_at + interval '14 days')) as form,
           count(*) filter (where exists (
             select 1 from ins i where i.person = t.person and i.at > t.first_at
                                   and i.at <= t.first_at + interval '14 days')) as dialog,
           count(*) filter (where exists (
             select 1 from public.crm_events e
              where e.kind = 'payment_link_issued'
                and e.created_at >= t.first_at and e.created_at <= t.first_at + interval '14 days'
                and public.crm_person_root(e.person_id) = t.person)) as link,
           count(*) filter (where exists (
             select 1 from public.crm_events e
              where e.kind = 'payment_received'
                and e.created_at > t.first_at and e.created_at <= t.first_at + interval '14 days'
                and public.crm_person_root(e.person_id) = t.person)) as paid
      from touch t group by t.rk, t.who, t.sk
  ),
  rows_ as (
    select k.rk, k.who, k.sk,
           jsonb_build_object(
             'agent', k.who, 'actor_kind', k.rk, 'baseline', k.rk = 'founder',
             'registered', k.rk = 'agent'
                           and exists (select 1 from public.crm_agents ag where ag.name = k.who),
             'writes', coalesce(w.n, 0),
             'response', jsonb_build_object(
               'answered', coalesce(r.n, 0), 'median_s', r.med, 'p90_s', r.p90,
               'within_sla', public.crm_agent_share(r.sla, r.n),
               'unanswered', coalesce(u.period, 0)),
             'statuses', jsonb_build_object('total', coalesce(s.total, 0),
                                            'forward', coalesce(s.fwd, 0),
                                            'back', coalesce(s.back, 0),
                                            'close', coalesce(s.close, 0), 'auto_reopen', 0),
             'funnel', jsonb_build_object(
               'touched', coalesce(sp.touched, 0),
               'form', public.crm_agent_share(sp.form, sp.touched),
               'dialog', public.crm_agent_share(sp.dialog, sp.touched),
               'link', case when v_links then public.crm_agent_share(sp.link, sp.touched) end,
               'payment', case when v_pay then public.crm_agent_share(sp.paid, sp.touched) end),
             'debts', jsonb_build_object('promises_open', coalesce(pm.open, 0),
                                         'promises_overdue', coalesce(pm.overdue, 0),
                                         'unanswered_over_10m', coalesce(u.debt, 0)),
             'sends', jsonb_build_object('sent', coalesce(sd.sent, 0), 'failed', coalesce(fl.n, 0)),
             'replies_after_send', public.crm_agent_share(sd.replied, sd.sent)
                                   || jsonb_build_object('people', coalesce(sd.people, 0)),
             'antispam', jsonb_build_object('total', coalesce(rs.total, 0),
                                            'by_rule', coalesce(rr.by_rule, '{}'::jsonb),
                                            'by_code', coalesce(rs.by_code, '{}'::jsonb)))
           || case when v_by then jsonb_build_object('skill_version', k.sk) else '{}'::jsonb end
             as j
      from keys k
      left join resp r on (r.rk, r.who) = (k.rk, k.who) and r.sk is not distinct from k.sk
      left join unans u on (u.rk, u.who) = (k.rk, k.who) and u.sk is not distinct from k.sk
      left join sends sd on (sd.rk, sd.who) = (k.rk, k.who) and sd.sk is not distinct from k.sk
      left join failed fl on (fl.rk, fl.who) = (k.rk, k.who) and fl.sk is not distinct from k.sk
      left join st s on (s.rk, s.who) = (k.rk, k.who) and s.sk is not distinct from k.sk
      left join prom pm on (pm.rk, pm.who) = (k.rk, k.who) and pm.sk is not distinct from k.sk
      left join refs rs on (rs.rk, rs.who) = (k.rk, k.who) and rs.sk is not distinct from k.sk
      left join refr rr on (rr.rk, rr.who) = (k.rk, k.who) and rr.sk is not distinct from k.sk
      left join writes w on (w.rk, w.who) = (k.rk, k.who) and w.sk is not distinct from k.sk
      left join steps sp on (sp.rk, sp.who) = (k.rk, k.who) and sp.sk is not distinct from k.sk
     where p_agent is null or k.rk in ('founder', 'unknown')
        or (k.rk = 'agent' and k.who = p_agent)
  )
  select jsonb_build_object(
    'rows', coalesce((select jsonb_agg(j order by rk = 'founder', rk = 'unknown', who,
                                       sk nulls first) from rows_),
                     '[]'::jsonb),
    'unassigned', (select jsonb_build_object(
                     'unanswered', count(*) filter (where tag = 'period'),
                     'unanswered_over_10m', count(*) filter (where tag = 'debt'))
                     from nf where m = 'unans' and rk is null))
    into v_out;

  return v_out || jsonb_build_object(
    'period', jsonb_build_object('from', p_from, 'to', p_to,
                                 'days', round(extract(epoch from p_to - p_from) / 86400.0, 2)),
    'as_of', v_now, 'agent', p_agent, 'group_by', p_group,
    'sla_minutes', 10, 'reply_window_hours', 48, 'attribution_window_days', 14,
    'debt_lookback_days', 30, 'payment_data', v_pay, 'link_data', v_links,
    'auto_reopen', (select count(*) from public.crm_events e
                     where e.kind = 'status_changed' and e.created_at >= p_from
                       and e.created_at < p_to and e.payload->>'mode' = 'auto_reopen'),
    'excluded', (select jsonb_build_object(
                   'backfilled', count(*) filter (where e.kind = 'backfilled'),
                   'system', count(*) filter (where e.kind <> 'backfilled'
                                                and e.actor_kind = 'system'),
                   'ai', count(*) filter (where e.kind <> 'backfilled' and e.actor_kind = 'ai'))
                   from public.crm_events e
                  where e.created_at >= p_from and e.created_at < p_to
                    and e.kind not in ('contact_inbound', 'unlogged_outbound',
                                       'contact_confirmed', 'payment_received',
                                       'payment_adjusted', 'payment_link_issued')));
end
$$;

CREATE FUNCTION public.crm_agent_name_guard() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
begin
  perform public.crm_agent_name_lock();
  if exists (select 1 from public.crm_api_keys k
              where k.name = new.name and k.revoked_at is null
                and 'crm:founder' = any (k.scopes)) then
    raise exception 'crm_agents: a crm:founder key has this name: never an agent''s (%)',
      new.name using errcode = '23514';
  end if;
  return new;
end
$$;

CREATE FUNCTION public.crm_agent_name_lock() RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
begin
  if current_setting('transaction_isolation') <> 'read committed' then
    raise exception 'crm_crm: an agent name or a crm:founder key changes under read committed only (isolation %)',
      current_setting('transaction_isolation') using errcode = '0A000';
  end if;
  perform pg_advisory_xact_lock(hashtextextended('crm_crm:agent_keys', 0));
end
$$;

CREATE FUNCTION public.crm_agent_of(p_key text) RETURNS bigint
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select coalesce((select k.agent_id from public.crm_api_keys k where k.name = p_key),
                  (select a.id from public.crm_agents a where a.name = p_key));
$$;

CREATE FUNCTION public.crm_agent_owns_key(p_key_agent bigint, p_key_name text, p_agent bigint, p_agent_name text) RETURNS boolean
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select case when p_key_agent is not null then coalesce(p_key_agent = p_agent, false)
              else coalesce(p_key_name = p_agent_name, false) end;
$$;

CREATE FUNCTION public.crm_agent_permit_no_override() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
begin
  if new.rule = 'override' and public.crm_agent_of(new.key_name) is not null then
    raise exception 'crm_contact_permits: an override needs crm:founder of a non-agent key (key %)',
      new.key_name using errcode = '42501';
  end if;
  return new;
end
$$;

CREATE FUNCTION public.crm_agent_revoke_key(p_name text, p_key text, p_req jsonb, p_ctx jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $_$
declare
  v_agent   public.crm_agents;
  v_key     public.crm_api_keys;
  v_changed boolean := false;
  v_source  text := 'table';
  v_env     jsonb := p_req->'env';
  v_scopes  text[];
  v_no      jsonb := public.crm_agent_actor_refusal(p_ctx);
begin
  if v_no is not null then
    return v_no;
  end if;
  select * into v_agent from public.crm_agents where name = p_name for update;
  if not found then
    return public.crm_refusal(404, 'AGENT_NOT_FOUND', 'no such agent', null);
  end if;
  perform pg_advisory_xact_lock(hashtextextended('crm_crm:agent_keys', 0));
  select * into v_key from public.crm_api_keys k
   where k.name = p_key
     and public.crm_agent_owns_key(k.agent_id, k.name, v_agent.id, v_agent.name)
   for update;
  if found then
    v_changed := cardinality(public.crm_agent_revoke_owned(
                   v_agent.id, v_agent.name, p_key, p_ctx,
                   jsonb_build_object('source', 'table'))) > 0;
    select * into v_key from public.crm_api_keys k where k.id = v_key.id;
  elsif jsonb_typeof(v_env) = 'object' and p_key = v_agent.name
        and v_env->>'sha256' ~ '^[0-9a-f]{64}$'
        and not exists (select 1 from public.crm_api_keys k where k.name = p_key) then
    select coalesce(array_agg(s), array['crm:read'])
      into v_scopes
      from jsonb_array_elements_text(case when jsonb_typeof(v_env->'scopes') = 'array'
                                          then v_env->'scopes' else '[]'::jsonb end) s
     where s = any (public.crm_agent_scopes_allowed());
    begin
      insert into public.crm_api_keys (name, key_sha256, scopes, note, revoked_at, agent_id)
      values (p_key, v_env->>'sha256', v_scopes, 'env key revoked through the registry', now(),
              v_agent.id)
      returning * into v_key;
    exception when unique_violation or check_violation then
      return public.crm_refusal(409, 'KEY_EXISTS', 'the env key digest is stored already',
                                    null);
    end;
    v_changed := true;
    v_source := 'env';
    perform public.crm_agent_log_add(v_agent.id, 'key_revoked', p_ctx, v_key.name,
      left(v_key.key_sha256, 8), jsonb_build_object('source', v_source));
  else
    return public.crm_refusal(404, 'KEY_NOT_FOUND', 'no such key of this agent', null);
  end if;
  return jsonb_build_object('http', 200, 'body', jsonb_build_object(
    'agent', v_agent.name, 'key_name', v_key.name, 'sha256_prefix', left(v_key.key_sha256, 8),
    'revoked_at', v_key.revoked_at, 'changed', v_changed, 'source', v_source));
end
$_$;

CREATE FUNCTION public.crm_agent_revoke_owned(p_agent bigint, p_agent_name text, p_key text, p_ctx jsonb, p_payload jsonb) RETURNS text[]
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_keys text[] := '{}';
  v_key  public.crm_api_keys;
begin
  perform pg_advisory_xact_lock(hashtextextended('crm_crm:agent_keys', 0));
  for v_key in
    with r as (update public.crm_api_keys k set revoked_at = now(), agent_id = p_agent
                where public.crm_agent_owns_key(k.agent_id, k.name, p_agent, p_agent_name)
                  and k.revoked_at is null and (p_key is null or k.name = p_key)
               returning k.*)
    select * from r order by r.name
  loop
    v_keys := v_keys || v_key.name;
    perform public.crm_agent_log_add(p_agent, 'key_revoked', p_ctx, v_key.name,
                                         left(v_key.key_sha256, 8), p_payload);
  end loop;
  return v_keys;
end
$$;

CREATE FUNCTION public.crm_agent_scopes_allowed() RETURNS text[]
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select array['crm:read', 'crm:write', 'crm:contact', 'crm:founder', 'crm:lookup',
               'agent:dm-archive:write', 'agent:dm-archive:read',
               'agent:dm-events:write', 'agent:notes:write']::text[];
$$;

CREATE FUNCTION public.crm_agent_share(p_n bigint, p_of bigint) RETURNS jsonb
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select jsonb_build_object('n', coalesce(p_n, 0), 'of', coalesce(p_of, 0),
                            'share', case when coalesce(p_of, 0) > 0
                                          then round(coalesce(p_n, 0)::numeric / p_of, 4) end,
                            'low_data', coalesce(p_of, 0) < 10);
$$;

CREATE FUNCTION public.crm_agent_stamp() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_key     text;
  v_founder boolean := false;
begin
  -- Always the key's own agent: a caller-supplied stamp is never trusted, also
  -- not on a system / AI row (cleared before any early return).
  new.agent_id := null;
  new.skill_version := null;
  if tg_table_name = 'crm_events' then
    if new.actor_kind not in ('agent', 'founder') then
      return new;
    end if;
    v_key := new.actor;
    v_founder := new.actor_kind = 'founder';
  else
    v_key := new.key_name;
  end if;
  if v_key is null then
    return new;
  end if;
  new.agent_id := public.crm_agent_of(v_key);
  -- a founder row (a founder decision, an override reservation) is never
  -- an agent key's – the backend never sends one; refused here again.
  if v_founder and new.agent_id is not null then
    raise exception 'crm_events: an agent key never acts as the founder (key %)', v_key
      using errcode = '42501';
  end if;
  if new.agent_id is not null then
    select left(s.skill_version, 200) into new.skill_version
      from public.crm_agent_assignments s
     where s.agent_id = new.agent_id and s.superseded_at is null;
  end if;
  return new;
end
$$;

CREATE FUNCTION public.crm_agent_text(p_req jsonb, p_field text) RETURNS text
    LANGUAGE plpgsql IMMUTABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
begin
  if not (p_req ? p_field) or jsonb_typeof(p_req->p_field) = 'null' then
    return null;
  end if;
  if jsonb_typeof(p_req->p_field) <> 'string' then
    raise exception 'crm_agent: % is not a string', p_field using errcode = '22023';
  end if;
  return nullif(btrim(p_req->>p_field), '');
end
$$;

CREATE FUNCTION public.crm_agent_update(p_name text, p_req jsonb, p_ctx jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_old  public.crm_agents;
  v_row  public.crm_agents;
  v_diff text[] := '{}';
  v_keys text[] := '{}';
  f      text;
  v_no   jsonb := public.crm_agent_actor_refusal(p_ctx);
begin
  if v_no is not null then
    return v_no;
  end if;
  select * into v_old from public.crm_agents where name = p_name for update;
  if not found then
    return public.crm_refusal(404, 'AGENT_NOT_FOUND', 'no such agent', null);
  end if;
  if p_req ? 'status' and jsonb_typeof(p_req->'status') = 'null' then
    return public.crm_refusal(422, 'VALIDATION_ERROR', 'status cannot be null', null);
  end if;
  begin
    update public.crm_agents a
       set owner = case when p_req ? 'owner' then public.crm_agent_text(p_req, 'owner')
                        else a.owner end,
           host = case when p_req ? 'host' then public.crm_agent_text(p_req, 'host')
                       else a.host end,
           purpose = case when p_req ? 'purpose' then public.crm_agent_text(p_req, 'purpose')
                          else a.purpose end,
           status = case when p_req ? 'status' then public.crm_agent_text(p_req, 'status')
                         else a.status end,
           updated_at = now()
     where a.id = v_old.id
    returning * into v_row;
  exception when check_violation or not_null_violation or invalid_parameter_value then
    return public.crm_refusal(422, 'VALIDATION_ERROR', 'invalid agent fields', null);
  end;
  foreach f in array array['owner', 'host', 'purpose', 'status'] loop
    if to_jsonb(v_old)->f is distinct from to_jsonb(v_row)->f then
      v_diff := v_diff || f;
    end if;
  end loop;
  if cardinality(v_diff) > 0 then
    perform public.crm_agent_log_add(v_row.id, 'agent_updated', p_ctx, null, null,
      jsonb_build_object('fields', to_jsonb(v_diff),
                         'status', case when v_old.status <> v_row.status then
                           jsonb_build_object('from', v_old.status, 'to', v_row.status) end));
  end if;
  -- Retired: every table key the agent owns (crm_agent_owns_key: linked, or
  -- unlinked of its name) that is still active is revoked, one journal row
  -- each. A repeated retirement revokes what is left (a legacy row found later)
  -- and journals nothing else. Paused keeps its keys (a pause is the agent's own
  -- switch). An env key of the agent's name is not a row: revoke it through the
  -- registry and remove it from CRM_KEYS.
  if v_row.status = 'retired' then
    v_keys := public.crm_agent_revoke_owned(v_row.id, v_row.name, null, p_ctx,
      jsonb_build_object('source', 'table', 'reason', 'agent_retired'));
  end if;
  return jsonb_build_object('http', 200, 'body', public.crm_agent_json(v_row)
                                                   || jsonb_build_object('changed', to_jsonb(v_diff),
                                                                         'keys_revoked', to_jsonb(v_keys)));
end
$$;

CREATE FUNCTION public.crm_agent_who(p_agent_id bigint, p_actor text) RETURNS text
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select coalesce((select a.name from public.crm_agents a
                    where a.id = coalesce(p_agent_id, public.crm_agent_of(p_actor))),
                  p_actor);
$$;

CREATE FUNCTION public.crm_agents_read(p_name text DEFAULT NULL::text) RETURNS jsonb
    LANGUAGE plpgsql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_agent public.crm_agents;
begin
  if p_name is null then
    return jsonb_build_object(
      'agents', coalesce((select jsonb_agg(public.crm_agent_json(a) order by a.name)
                            from public.crm_agents a), '[]'::jsonb),
      'unlinked_keys', coalesce((select jsonb_agg(public.crm_agent_key_json(k) order by k.name)
                                   from public.crm_api_keys k
                                  where not exists (
                                    select 1 from public.crm_agents a
                                     where public.crm_agent_owns_key(k.agent_id, k.name,
                                                                         a.id, a.name))),
                                '[]'::jsonb));
  end if;
  select * into v_agent from public.crm_agents a where a.name = p_name;
  if not found then
    return null;
  end if;
  return jsonb_build_object(
    'agent', public.crm_agent_json(v_agent),
    'assignments', coalesce((select jsonb_agg(public.crm_agent_assignment_json(s)
                                              order by s.id desc)
                               from (select * from public.crm_agent_assignments s
                                      where s.agent_id = v_agent.id
                                      order by s.id desc limit 10) s), '[]'::jsonb),
    'log', coalesce((select jsonb_agg(public.crm_agent_log_json(l) order by l.id desc)
                       from (select * from public.crm_agent_log l
                              where l.agent_id = v_agent.id
                              order by l.id desc limit 50) l), '[]'::jsonb));
end
$$;

CREATE FUNCTION public.crm_key_lookup(p_sha256 text, p_env_name text DEFAULT NULL::text) RETURNS jsonb
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select jsonb_build_object(
    'env_name_in_table', p_env_name is not null
                         and exists (select 1 from public.crm_api_keys k
                                      where k.name = p_env_name),
    'env_agent', p_env_name is not null and public.crm_agent_of(p_env_name) is not null,
    'key', (select jsonb_build_object('name', k.name,
                                      'scopes', to_jsonb(case when x.agent
                                                              then array_remove(k.scopes, 'crm:founder')
                                                              else k.scopes end),
                                      'agent', x.agent,
                                      'expires_at', k.expires_at, 'revoked_at', k.revoked_at,
                                      'expired', k.expires_at is not null and k.expires_at <= now(),
                                      'revoked', k.revoked_at is not null)
              from public.crm_api_keys k
              cross join lateral (select k.agent_id is not null
                                         or exists (select 1 from public.crm_agents a
                                                     where a.name = k.name) as agent) x
             where k.key_sha256 = lower(p_sha256)));
$$;
