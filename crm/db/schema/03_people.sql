-- Functions: one person from many source rows (linker, merge, card).
-- Schema dump (pg_dump --schema-only). Plain PostgreSQL 16+.
set client_encoding = 'UTF8';
set standard_conforming_strings = on;
set check_function_bodies = false;
set client_min_messages = warning;

CREATE FUNCTION public.crm_conflict_resolve(p_conflict_id bigint, p_decision text, p_winner uuid, p_actor text) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_c      public.crm_identity_conflicts%rowtype;
  v_people uuid[];
  v_winner uuid;
  v_p      uuid;
  v_res    jsonb;
  v_merges jsonb := '[]';
  v_pairs  int := 0;
begin
  if p_actor is null or char_length(p_actor) not between 1 and 80 then
    raise exception 'crm_conflict_resolve: actor is required (1..80 chars)' using errcode = '22023';
  end if;
  if p_decision is null or p_decision not in ('merged', 'kept_apart', 'dismissed') then
    raise exception 'crm_conflict_resolve: decision must be merged | kept_apart | dismissed'
      using errcode = '22023';
  end if;
  perform public.crm_mutex_wait();

  select * into v_c from public.crm_identity_conflicts c where c.id = p_conflict_id;
  if not found then
    return jsonb_build_object('status', 'refused', 'reasons',
                              jsonb_build_array(jsonb_build_object('code', 'not_found')));
  end if;
  if v_c.status <> 'open' then
    return jsonb_build_object('status', 'refused', 'reasons',
                              jsonb_build_array(jsonb_build_object('code', 'not_open',
                                                                   'conflict_status', v_c.status)));
  end if;
  select coalesce(array_agg(distinct public.crm_person_root(k.person_id)), '{}') into v_people
    from public.crm_identity_conflict_claimants k where k.conflict_id = p_conflict_id;

  if p_decision = 'merged' then
    v_winner := public.crm_person_root(p_winner);
    if v_winner is null or not (v_winner = any (v_people)) then
      return jsonb_build_object('status', 'refused', 'reasons',
                                jsonb_build_array(jsonb_build_object('code', 'winner_not_claimant')));
    end if;
    foreach v_p in array v_people loop
      continue when v_p = v_winner;
      v_res := public.crm_merge_apply(v_winner, v_p, p_actor,
                                      'conflict ' || p_conflict_id, p_conflict_id);
      if v_res ->> 'status' <> 'merged' then
        -- All or nothing: undo the merges of this call.
        raise exception 'crm_conflict_resolve: merge refused: %', v_res -> 'reasons'
          using errcode = 'P0001';
      end if;
      v_merges := v_merges || to_jsonb((v_res ->> 'merge_id')::bigint);
    end loop;
  else
    insert into public.crm_person_pair_decisions
           (person_a, person_b, decision, conflict_id, decided_by)
    select x, y, p_decision, p_conflict_id, p_actor
      from unnest(v_people) x, unnest(v_people) y
     where x < y
    on conflict (person_a, person_b) do update
       set decision = excluded.decision, conflict_id = excluded.conflict_id,
           decided_by = excluded.decided_by, decided_at = now();
    get diagnostics v_pairs = row_count;
  end if;

  update public.crm_identity_conflicts c
     set status = p_decision, resolved_by = p_actor, resolved_at = now(), updated_at = now()
   where c.id = p_conflict_id;
  return jsonb_build_object('status', p_decision, 'conflict_id', p_conflict_id,
                            'merge_ids', v_merges, 'pairs', v_pairs);
end
$$;

CREATE FUNCTION public.crm_conflicting_emails() RETURNS text[]
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select coalesce(array_agg(x.email order by x.email), '{}')
    from (
      select s.email
        from public.crm_source_rows() s
        join public.crm_person_owners o on o.kind = 'tg_id' and o.value = s.anchor_tg::text
       where s.email is not null and s.email_assurance in ('own', 'founder')
       group by s.email
      having count(distinct public.crm_person_root(o.person_id)) >= 2
    ) x
$$;

CREATE FUNCTION public.crm_conflicting_emails(p_src public.crm_source_row[]) RETURNS text[]
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select coalesce(array_agg(x.email order by x.email), '{}')
    from (
      select s.email
        from unnest(p_src) s
        join public.crm_person_owners o on o.kind = 'tg_id' and o.value = s.anchor_tg::text
       where s.email is not null and s.email_assurance in ('own', 'founder')
       group by s.email
      having count(distinct public.crm_person_root(o.person_id)) >= 2
    ) x
$$;

CREATE FUNCTION public.crm_gc(p_older_than interval DEFAULT '1 day'::interval) RETURNS integer
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $_$
declare
  v_cand uuid[];
  fk     record;
  v_n    int;
begin
  perform public.crm_mutex_wait();
  select coalesce(array_agg(p.id), '{}') into v_cand
    from public.crm_people p
   where p.merged_into is null
     and p.created_at < now() - greatest(coalesce(p_older_than, interval '1 day'), interval '0');

  for fk in
    select c.conrelid::regclass as tbl, a.attname as col, array_length(c.conkey, 1) as ncols
      from pg_constraint c
      join pg_attribute a on a.attrelid = c.conrelid and a.attnum = c.conkey[1]
     where c.contype = 'f' and c.confrelid = 'public.crm_people'::regclass
  loop
    if fk.ncols <> 1 then
      raise exception 'crm_gc: multi-column key % on % – extend crm_gc first', fk.col, fk.tbl
        using errcode = 'P0001';
    end if;
    execute format('select coalesce(array_agg(x), ''{}'') from unnest($1) x '
                   'where not exists (select 1 from %s t where t.%I = x)', fk.tbl, fk.col)
      into v_cand using v_cand;
  end loop;

  select coalesce(array_agg(x), '{}') into v_cand
    from unnest(v_cand) x
   where not exists (select 1 from public.crm_person_link_events e
                      where e.old_person = x and e.at > now() - interval '90 days')
     and not exists (select 1 from public.crm_person_link_events e
                      where e.new_person = x and e.at > now() - interval '90 days');
  if to_regclass('public.crm_send_log') is not null then
    execute 'select coalesce(array_agg(x), ''{}'') from unnest($1) x '
            'where not exists (select 1 from public.crm_send_log s where s.person_id = x)'
      into v_cand using v_cand;
  end if;

  delete from public.crm_people p where p.id = any (v_cand);
  get diagnostics v_n = row_count;
  return v_n;
end
$_$;

CREATE FUNCTION public.crm_link_batch(p_limit integer, p_full boolean) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_started  timestamptz := now();
  v_deadline timestamptz := clock_timestamp() + interval '20 seconds';
  v_since    timestamptz;
  v_limit    int := greatest(1, least(coalesce(p_limit, 200), 10000));
  v_full     boolean := coalesce(p_full, false);
  v_src      public.crm_source_row[];
  v_sel      text[] := '{}';
  r          record;
  v_res      record;
  v_seen     text[];
  v_emails   text[] := '{}';
  v_conflicting text[] := '{}';
  v_complete boolean := true;
  v_phase    int;
  v_state    text;
  v_msg      text;
  v_n        int;
  c_scanned int := 0; c_linked int := 0; c_relinked int := 0; c_refreshed int := 0;
  c_unchanged int := 0; c_pinned int := 0; c_errors int := 0; c_gone int := 0;
  c_obs int := 0; c_owners_created int := 0; c_owners_gone int := 0;
  c_owners_changed int := 0; c_opened int := 0; c_added int := 0;
  v_out      jsonb;
begin
  if not coalesce((select c.enabled from public.crm_linker_config c where c.id), false) then
    return jsonb_build_object('skipped', true, 'reason', 'disabled');
  end if;
  -- ONE mutex for every mutation of crm_*.
  if not pg_try_advisory_xact_lock(hashtextextended('crm_people:mutex', 0)) then
    return jsonb_build_object('skipped', true, 'reason', 'busy');
  end if;
  perform set_config('lock_timeout', '2s', true);
  perform set_config('statement_timeout', '20s', true);

  select s.watermark - interval '10 minutes' into v_since
    from public.crm_linker_state s where s.id;
  v_since := coalesce(v_since, '-infinity'::timestamptz);

  -- The sources, read ONCE for this pass.
  select coalesce(array_agg(s::public.crm_source_row), '{}') into v_src
    from public.crm_source_rows() s;

  if v_full then
    select coalesce(array_agg(s.source_table || ':' || s.source_id), '{}') into v_seen
      from unnest(v_src) s;
    with gone as (
      delete from public.crm_person_links l
       where (l.source_table || ':' || l.source_id) not in (select unnest(v_seen))
      returning l.source_table, l.source_id, l.person_id, l.source_fp
    ), ev as (
      insert into public.crm_person_link_events
             (source_table, source_id, old_person, old_fp, reason, actor)
      select g.source_table, g.source_id, g.person_id, g.source_fp, 'source_gone', 'linker'
        from gone g
      returning 1
    )
    select count(*) into c_gone from ev;
    update public.crm_person_identities i
       set retracted_at = now()
     where i.retracted_at is null
       and (i.source_table || ':' || i.source_id) not in (select unnest(v_seen));
    get diagnostics v_n = row_count;
    c_obs := c_obs + v_n;
  else
    -- Incremental selection, BEFORE the e-mail retraction below (staleness is
    -- «the live observations differ from the source»).
    with src as (select * from unnest(v_src)),
    base as (
      select s.source_table, s.source_id, s.email
        from src s
        left join public.crm_person_links l
          on l.source_table = s.source_table and l.source_id = s.source_id
       where l.source_id is null
          or s.activity_at > v_since
          or (not l.pinned and (l.rule = 'pinned' or l.linker_ver < 2
                                or (l.rule = 'row_tg') <> (s.tg is not null)
                                or (l.rule in ('email_owner', 'email_person') and s.email is null)
                                or (l.rule = 'via_application' and s.application_id is null)))
          or (s.tg is not null and not exists (
                select 1 from public.crm_person_identities i
                 where i.source_table = s.source_table and i.source_id = s.source_id
                   and i.source_col = s.tg_col and i.kind = 'tg_id'
                   and i.value = s.tg::text and i.assurance = s.tg_assurance
                   and i.retracted_at is null))
          or (s.email is not null and not exists (
                select 1 from public.crm_person_identities i
                 where i.source_table = s.source_table and i.source_id = s.source_id
                   and i.source_col = s.email_col and i.kind = 'email'
                   and i.value = s.email and i.assurance = s.email_assurance
                   and i.retracted_at is null))
          or exists (
                select 1 from public.crm_person_identities i
                 where i.source_table = s.source_table and i.source_id = s.source_id
                   and i.retracted_at is null
                   and not (s.tg is not null and i.kind = 'tg_id' and i.source_col = s.tg_col
                            and i.value = s.tg::text)
                   and not (s.email is not null and i.kind = 'email'
                            and i.source_col = s.email_col and i.value = s.email))
    ),
    addr as (
      select b.email as value from base b where b.email is not null
      union
      select i.value from base b
        join public.crm_person_identities i
          on i.source_table = b.source_table and i.source_id = b.source_id
         and i.kind = 'email' and i.retracted_at is null
    )
    select coalesce(array_agg(s.source_table || ':' || s.source_id), '{}') into v_sel
      from src s
     where exists (select 1 from base b
                    where b.source_table = s.source_table and b.source_id = s.source_id)
        or s.application_id::text in (select b.source_id from base b
                                       where b.source_table = 'crm_applications')
        or s.email in (select a.value from addr a);
  end if;

  -- Every pass: an e-mail observation its source row no longer carries
  -- (address or assurance changed) is retracted BEFORE any decision, so an
  -- email_person candidate always carries the address in the sources now.
  update public.crm_person_identities i
     set retracted_at = now()
   where i.kind = 'email' and i.retracted_at is null
     and not exists (select 1 from unnest(v_src) c
                      where c.email is not null
                        and c.source_table = i.source_table and c.source_id = i.source_id
                        and c.email_col = i.source_col and c.email = i.value
                        and c.email_assurance = i.assurance);
  get diagnostics v_n = row_count;
  c_obs := c_obs + v_n;
  -- The same for tg observations (tg cleared or changed): invariant J looks at
  -- live tg ownership, so a row decided before the edited one already sees
  -- the tg gone – one full pass is a fixpoint.
  update public.crm_person_identities i
     set retracted_at = now()
   where i.kind = 'tg_id' and i.retracted_at is null
     and not exists (select 1 from unnest(v_src) c
                      where c.tg is not null
                        and c.source_table = i.source_table and c.source_id = i.source_id
                        and c.tg_col = i.source_col and c.tg::text = i.value);
  get diagnostics v_n = row_count;
  c_obs := c_obs + v_n;

  <<phases>>
  for v_phase in 1..2 loop
    if v_phase = 2 then
      v_conflicting := public.crm_conflicting_emails(v_src);
    end if;
    for r in
      select s.* from unnest(v_src) s
       where (s.tg is not null) = (v_phase = 1)
         and (v_full or (s.source_table || ':' || s.source_id) in (select unnest(v_sel)))
       order by s.prio, s.source_id
    loop
      if c_linked + c_relinked + c_refreshed >= v_limit or clock_timestamp() > v_deadline then
        v_complete := false;
        exit phases;
      end if;
      c_scanned := c_scanned + 1;
      if r.email is not null then
        v_emails := v_emails || r.email;
      end if;
      begin
        select * into v_res from public.crm_link_row(
          r.source_table, r.source_id, r.tg, r.tg_col, r.tg_assurance, r.tg_evidence,
          r.email, r.email_col, r.email_assurance, r.email_evidence, r.application_id,
          r.email = any (v_conflicting));
        c_obs := c_obs + v_res.observations;
        c_owners_created := c_owners_created + v_res.owners_created;
        case v_res.status
          when 'linked' then c_linked := c_linked + 1;
          when 'relinked' then c_relinked := c_relinked + 1;
          when 'refreshed' then c_refreshed := c_refreshed + 1;
          when 'pinned' then c_pinned := c_pinned + 1;
          else c_unchanged := c_unchanged + 1;
        end case;
        update public.crm_person_resolve_errors e
           set resolved_at = now()
         where e.source_table = r.source_table and e.source_id = r.source_id
           and e.stage = 'link' and e.resolved_at is null;
      exception when others then
        -- query_canceled is not «others»: a timeout rolls the whole batch back.
        get stacked diagnostics v_state = returned_sqlstate, v_msg = message_text;
        c_errors := c_errors + 1;
        insert into public.crm_person_resolve_errors as e
               (source_table, source_id, stage, sqlstate, message)
        values (r.source_table, r.source_id, 'link', v_state, left(v_msg, 300))
        on conflict (source_table, source_id, stage) where resolved_at is null
        do update set attempts = e.attempts + 1, last_at = now(),
                      sqlstate = excluded.sqlstate, message = excluded.message;
      end;
    end loop;
  end loop;

  -- Complete full pass only: tg ownership lives while some live row carries
  -- the tg, and its basis follows the live observations (manual: never auto).
  if v_full and v_complete then
    with dropped as (
      delete from public.crm_person_owners o
       where o.kind = 'tg_id' and o.basis <> 'manual'
         and not exists (select 1 from public.crm_person_identities i
                          where i.kind = 'tg_id' and i.value = o.value
                            and i.retracted_at is null)
      returning o.value, o.person_id
    ), ev as (
      insert into public.crm_person_link_events
             (source_table, source_id, old_person, reason, actor)
      select 'crm_person_owners', 'tg_id:' || d.value, d.person_id, 'source_gone', 'linker'
        from dropped d
      returning 1
    )
    select count(*) into c_owners_gone from ev;

    update public.crm_person_owners o
       set basis = case when exists (
                          select 1 from public.crm_person_identities i
                           where i.kind = 'tg_id' and i.value = o.value
                             and i.retracted_at is null and i.assurance = 'verified')
                        then 'verified_tg' else 'founder_tg' end
     where o.kind = 'tg_id' and o.basis <> 'manual'
       and o.basis <> case when exists (
                          select 1 from public.crm_person_identities i
                           where i.kind = 'tg_id' and i.value = o.value
                             and i.retracted_at is null and i.assurance = 'verified')
                        then 'verified_tg' else 'founder_tg' end;
    get diagnostics c_owners_changed = row_count;
  end if;

  -- Recomputed from the same snapshot: the pass may have stopped before
  -- phase 2. Phase 2 creates no tg owners, so this is the set it used.
  v_conflicting := public.crm_conflicting_emails(v_src);
  begin
    select * into v_res from public.crm_refresh_email_conflicts(
      case when v_full then null else v_emails end, v_conflicting);
    c_opened := v_res.opened;
    c_added := v_res.added;
  exception when others then
    get stacked diagnostics v_state = returned_sqlstate, v_msg = message_text;
    c_errors := c_errors + 1;
    insert into public.crm_person_resolve_errors as e
           (source_table, source_id, stage, sqlstate, message)
    values ('crm_identity_conflicts', 'email', 'conflict', v_state, left(v_msg, 300))
    on conflict (source_table, source_id, stage) where resolved_at is null
    do update set attempts = e.attempts + 1, last_at = now(),
                  sqlstate = excluded.sqlstate, message = excluded.message;
  end;

  v_out := jsonb_build_object(
    'skipped', false, 'full', v_full, 'more', not v_complete,
    'scanned', c_scanned, 'linked', c_linked, 'relinked', c_relinked,
    'refreshed', c_refreshed, 'unchanged', c_unchanged, 'pinned', c_pinned,
    'gone', c_gone, 'observations', c_obs, 'owners_created', c_owners_created,
    'owners_gone', c_owners_gone, 'owners_changed', c_owners_changed,
    'conflicts_opened', c_opened, 'claimants_added', c_added, 'errors', c_errors);

  update public.crm_linker_state s
     set last_run_at = v_started,
         watermark = case when v_complete then v_started else s.watermark end,
         last_full_at = case when v_full and v_complete then v_started else s.last_full_at end,
         last_counts = v_out
   where s.id;
  return v_out;
end
$$;

CREATE FUNCTION public.crm_link_pin(p_source_table text, p_source_id text, p_person uuid, p_actor text) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_link   public.crm_person_links%rowtype;
  v_target uuid;
begin
  if p_actor is null or char_length(p_actor) not between 1 and 80 then
    raise exception 'crm_link_pin: actor is required (1..80 chars)' using errcode = '22023';
  end if;
  perform public.crm_mutex_wait();
  select * into v_link from public.crm_person_links l
   where l.source_table = p_source_table and l.source_id = p_source_id;
  if not found then
    return jsonb_build_object('status', 'refused', 'reasons',
                              jsonb_build_array(jsonb_build_object('code', 'no_link')));
  end if;
  v_target := public.crm_person_root(p_person);
  if v_target is null then
    return jsonb_build_object('status', 'refused', 'reasons',
                              jsonb_build_array(jsonb_build_object('code', 'person_not_found')));
  end if;
  if v_link.pinned and v_link.person_id = v_target then
    return jsonb_build_object('status', 'unchanged', 'person_id', v_target);
  end if;
  update public.crm_person_links l
     set person_id = v_target, pinned = true, rule = 'pinned', updated_at = now()
   where l.source_table = p_source_table and l.source_id = p_source_id;
  insert into public.crm_person_link_events
         (source_table, source_id, old_person, new_person, old_fp, new_fp, reason, actor)
  values (p_source_table, p_source_id, v_link.person_id, v_target, v_link.source_fp,
          v_link.source_fp, 'pin', p_actor);
  return jsonb_build_object('status', 'pinned', 'person_id', v_target,
                            'old_person', v_link.person_id);
end
$$;

CREATE FUNCTION public.crm_link_roots(p_rows jsonb) RETURNS jsonb
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  with recursive l as (
    select l.source_table, l.source_id, l.person_id
      from (select distinct t.key as source_table, e.source_id
              from jsonb_each(case when jsonb_typeof(p_rows) = 'object' then p_rows
                                   else '{}'::jsonb end) t
             cross join lateral jsonb_array_elements_text(
               case when jsonb_typeof(t.value) = 'array' then t.value
                    else '[]'::jsonb end) e(source_id)) r
      join public.crm_person_links l
        on l.source_table = r.source_table and l.source_id = r.source_id
  ),
  -- Each linked person up its merged_into chain, at most 32 steps.
  up(person_id, cur, step) as (
    select distinct l.person_id, l.person_id, 0 from l
    union all
    select u.person_id, p.merged_into, u.step + 1
      from up u
      join public.crm_people p on p.id = u.cur
     where p.merged_into is not null and u.step < 32
  ),
  -- The step that reached an unmerged person; none on a cycle / longer chain.
  roots as (
    select u.person_id, u.cur as root
      from up u
      join public.crm_people p on p.id = u.cur
     where p.merged_into is null
  )
  select coalesce(jsonb_object_agg(x.source_table, x.roots), '{}'::jsonb)
    from (
      select l.source_table, jsonb_object_agg(l.source_id, roots.root) as roots
        from l
        left join roots on roots.person_id = l.person_id
       group by l.source_table
    ) x
$$;

CREATE FUNCTION public.crm_link_row(p_source text, p_id text, p_tg bigint, p_tg_col text, p_tg_assurance text, p_tg_evidence text, p_email text, p_email_col text, p_email_assurance text, p_email_evidence text, p_application uuid, p_conflicting boolean, OUT status text, OUT observations integer, OUT owners_created integer) RETURNS record
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  c_ver    constant smallint := 2;
  v_link   public.crm_person_links%rowtype;
  v_has    boolean;
  v_same_email boolean;
  v_owner  public.crm_person_owners%rowtype;
  v_basis  text;
  v_rule   text;
  v_target uuid;
  v_keep   uuid;
  v_merged boolean := false;
  v_fp     text;
  v_n      int;
begin
  observations := 0;
  owners_created := 0;
  -- The row's address is the one it already carried (before step 1 updates it).
  v_same_email := p_email is not null and exists (
    select 1 from public.crm_person_identities i
     where i.source_table = p_source and i.source_id = p_id and i.source_col = p_email_col
       and i.kind = 'email' and i.value = p_email and i.retracted_at is null);

  -- 1. observations of this row
  if p_tg is not null then
    observations := observations + public.crm_observe(
      p_source, p_id, p_tg_col, 'tg_id', p_tg::text, p_tg_assurance, p_tg_evidence);
  end if;
  if p_email is not null then
    observations := observations + public.crm_observe(
      p_source, p_id, p_email_col, 'email', p_email, p_email_assurance, p_email_evidence);
  end if;
  update public.crm_person_identities i
     set retracted_at = now()
   where i.source_table = p_source and i.source_id = p_id and i.retracted_at is null
     and not (p_tg is not null and i.kind = 'tg_id' and i.value = p_tg::text
              and i.source_col = p_tg_col)
     and not (p_email is not null and i.kind = 'email' and i.value = p_email
              and i.source_col = p_email_col);
  get diagnostics v_n = row_count;
  observations := observations + v_n;

  select * into v_link from public.crm_person_links l
   where l.source_table = p_source and l.source_id = p_id;
  v_has := found;
  if v_has and v_link.pinned then
    status := 'pinned';
    return;
  end if;

  -- 2. decision; the first matching rule wins
  if p_tg is not null then
    v_rule := 'row_tg';
    v_basis := case when p_tg_assurance = 'verified' then 'verified_tg' else 'founder_tg' end;
    select * into v_owner from public.crm_person_owners o
     where o.kind = 'tg_id' and o.value = p_tg::text;
    if found then
      v_target := public.crm_person_root(v_owner.person_id);
      if v_owner.basis = 'founder_tg' and v_basis = 'verified_tg' then
        update public.crm_person_owners o set basis = 'verified_tg'
         where o.kind = 'tg_id' and o.value = p_tg::text;
        observations := observations + 1;
      end if;
    else
      -- A tg whose ownership a merge still in force moved, retracted since
      -- (merge keeps the basis: source_gone still applies) and now back: the
      -- owner's merge holds, so the merged root, not a new person.
      select public.crm_person_root(m.winner_id) into v_target
        from public.crm_person_merges m
       where m.status = 'merged'
         and m.changes -> 'owners' @> jsonb_build_array(
               jsonb_build_object('kind', 'tg_id', 'value', p_tg::text))
       order by m.id desc
       limit 1;
      -- Else a new Telegram id is always a NEW person: the row's previous
      -- person may carry other rows linked by a typed e-mail.
      if v_target is null then
        insert into public.crm_people default values returning id into v_target;
      end if;
      insert into public.crm_person_owners (kind, value, person_id, basis)
      values ('tg_id', p_tg::text, v_target, v_basis);
      owners_created := 1;
    end if;
  end if;

  -- The keep-target of the row's own link (rules 5 and 6 below): its root,
  -- never a person owning a tg (invariant J) – unless a merge still in force
  -- put the link there (moved, or the winner's own before it, v_merged): such
  -- a row stays through the owner's merge, by the journal, not by email_person.
  if v_rule is null and v_has and v_link.rule in ('email_person', 'row_only', 'pinned') then
    v_keep := public.crm_person_root(v_link.person_id);
    v_merged := exists (
      select 1 from public.crm_person_merges m
       where m.status = 'merged' and m.winner_id = v_link.person_id
         and (m.changes -> 'links' @> jsonb_build_array(jsonb_build_object(
                'source_table', p_source, 'source_id', p_id))
              or m.before_winner -> 'links' @> jsonb_build_array(jsonb_build_object(
                'source_table', p_source, 'source_id', p_id))));
    -- «Owns a tg» = a manual owner or one with a live observation: the owners
    -- the full pass keeps (after both phases), so a pass decides as the next
    -- one will.
    if not v_merged and exists (
         select 1 from public.crm_person_owners o
          where o.kind = 'tg_id' and o.person_id = v_keep
            and (o.basis = 'manual' or exists (
                   select 1 from public.crm_person_identities i
                    where i.kind = 'tg_id' and i.value = o.value
                      and i.retracted_at is null))) then
      v_keep := null;
    end if;
  end if;

  if v_rule is null and p_application is not null then
    select public.crm_person_root(l.person_id) into v_target
      from public.crm_person_links l
     where l.source_table = 'crm_applications' and l.source_id = p_application::text;
    if v_target is not null then
      v_rule := 'via_application';
    end if;
  end if;

  if v_rule is null and p_email is not null and p_email_assurance in ('own', 'founder')
     and not coalesce(p_conflicting, true) then
    select public.crm_person_root(o.person_id) into v_target
      from public.crm_person_owners o
     where o.kind = 'email' and o.value = p_email
       and o.basis in ('verified_email', 'manual');
    if v_target is not null then
      v_rule := 'email_owner';
    elsif v_merged and v_same_email and v_link.rule in ('email_person', 'pinned') then
      -- Placed by a merge in force, same address: the merge holds (before any
      -- candidate – a new row with the address must not pull it away).
      v_rule := 'email_person';
      v_target := v_keep;
    else
      v_rule := 'email_person';
      -- The e-mail-only person of this address: the earliest email_person link
      -- of ANOTHER row carrying it now (the batch retracts stale e-mail
      -- observations before any decision). Never through the row's own old
      -- link: a corrected address leaves the old person.
      select public.crm_person_root(l.person_id) into v_target
        from public.crm_person_links l
        join public.crm_person_identities e
          on e.source_table = l.source_table and e.source_id = l.source_id
         and e.kind = 'email' and e.value = p_email and e.retracted_at is null
         and e.assurance in ('own', 'founder')
       where l.rule = 'email_person'
         and not (l.source_table = p_source and l.source_id = p_id)
         -- Invariant J: a person owning a tg is nobody's email_person (rows a
         -- merge moved onto it keep their rule, but attract no other row).
         and not exists (select 1 from public.crm_person_owners o
                          where o.kind = 'tg_id'
                            and o.person_id = public.crm_person_root(l.person_id)
                            and (o.basis = 'manual' or exists (
                                   select 1 from public.crm_person_identities i
                                    where i.kind = 'tg_id' and i.value = o.value
                                      and i.retracted_at is null)))
       order by l.linked_at, l.source_table, l.source_id
       limit 1;
      -- Nobody else: the row keeps its own person only for the same address.
      -- (An unpinned row – rule still 'pinned' – keeps its current person too.)
      if v_target is null and v_same_email and v_link.rule in ('email_person', 'pinned') then
        v_target := v_keep;
      end if;
    end if;
  end if;

  if v_rule is null then
    v_rule := 'row_only';
    if v_link.rule in ('row_only', 'pinned') then
      v_target := v_keep;
    end if;
  end if;

  if v_target is null then
    insert into public.crm_people default values returning id into v_target;
  end if;

  v_fp := md5(concat_ws('|', c_ver, v_rule, coalesce(p_tg::text, ''),
                        coalesce(p_tg_assurance, ''), coalesce(p_email, ''),
                        coalesce(p_email_assurance, ''), coalesce(p_application::text, '')));

  -- 3. write only what differs
  if not v_has then
    insert into public.crm_person_links
           (source_table, source_id, person_id, rule, source_fp, linker_ver)
    values (p_source, p_id, v_target, v_rule, v_fp, c_ver);
    insert into public.crm_person_link_events
           (source_table, source_id, new_person, new_fp, reason, actor)
    values (p_source, p_id, v_target, v_fp, 'new', 'linker');
    status := 'linked';
  elsif v_link.person_id <> v_target then
    update public.crm_person_links l
       set person_id = v_target, rule = v_rule, source_fp = v_fp, linker_ver = c_ver,
           updated_at = now()
     where l.source_table = p_source and l.source_id = p_id;
    insert into public.crm_person_link_events
           (source_table, source_id, old_person, new_person, old_fp, new_fp, reason, actor)
    values (p_source, p_id, v_link.person_id, v_target, v_link.source_fp, v_fp,
            'relinked', 'linker');
    status := 'relinked';
  elsif v_link.rule <> v_rule or v_link.source_fp <> v_fp or v_link.linker_ver <> c_ver then
    update public.crm_person_links l
       set rule = v_rule, source_fp = v_fp, linker_ver = c_ver, updated_at = now()
     where l.source_table = p_source and l.source_id = p_id;
    insert into public.crm_person_link_events
           (source_table, source_id, old_person, new_person, old_fp, new_fp, reason, actor)
    values (p_source, p_id, v_link.person_id, v_target, v_link.source_fp, v_fp,
            'refreshed', 'linker');
    status := 'refreshed';
  else
    status := 'unchanged';
  end if;
end
$$;

CREATE FUNCTION public.crm_link_unpin(p_source_table text, p_source_id text, p_actor text) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_link public.crm_person_links%rowtype;
begin
  if p_actor is null or char_length(p_actor) not between 1 and 80 then
    raise exception 'crm_link_unpin: actor is required (1..80 chars)' using errcode = '22023';
  end if;
  perform public.crm_mutex_wait();
  select * into v_link from public.crm_person_links l
   where l.source_table = p_source_table and l.source_id = p_source_id;
  if not found then
    return jsonb_build_object('status', 'refused', 'reasons',
                              jsonb_build_array(jsonb_build_object('code', 'no_link')));
  end if;
  if not v_link.pinned then
    return jsonb_build_object('status', 'unchanged', 'person_id', v_link.person_id);
  end if;
  update public.crm_person_links l
     set pinned = false, updated_at = now()
   where l.source_table = p_source_table and l.source_id = p_source_id;
  insert into public.crm_person_link_events
         (source_table, source_id, old_person, new_person, old_fp, new_fp, reason, actor)
  values (p_source_table, p_source_id, v_link.person_id, v_link.person_id, v_link.source_fp,
          v_link.source_fp, 'unpin', p_actor);
  return jsonb_build_object('status', 'unpinned', 'person_id', v_link.person_id);
end
$$;

CREATE FUNCTION public.crm_linker_health() RETURNS jsonb
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select jsonb_build_object(
    'enabled', (select c.enabled from public.crm_linker_config c where c.id),
    'last_run_at', s.last_run_at, 'last_full_at', s.last_full_at,
    'watermark', s.watermark, 'last_counts', s.last_counts,
    'open_errors', (select count(*) from public.crm_person_resolve_errors e
                     where e.resolved_at is null),
    'oldest_open_error_at', (select min(e.first_at) from public.crm_person_resolve_errors e
                              where e.resolved_at is null),
    'open_conflicts', (select count(*) from public.crm_identity_conflicts c
                        where c.status = 'open'),
    'people', (select count(*) from public.crm_people p where p.merged_into is null),
    'links', (select count(*) from public.crm_person_links),
    'merges', (select count(*) from public.crm_person_merges m where m.status = 'merged'))
    from public.crm_linker_state s where s.id
$$;

CREATE FUNCTION public.crm_merge_apply(p_winner uuid, p_loser uuid, p_actor text, p_reason text, p_conflict bigint) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_w       public.crm_people%rowtype;
  v_l       public.crm_people%rowtype;
  v_reasons jsonb := '[]';
  v_bw      jsonb;
  v_bl      jsonb;
  v_links   jsonb;
  v_owners  jsonb;
  v_prior   jsonb;
  v_id      bigint;
begin
  if p_winner is null or p_loser is null then
    return jsonb_build_object('status', 'refused',
                              'reasons', jsonb_build_array(jsonb_build_object('code', 'missing_person')));
  end if;
  if p_winner = p_loser then
    return jsonb_build_object('status', 'refused',
                              'reasons', jsonb_build_array(jsonb_build_object('code', 'same_person')));
  end if;
  select * into v_w from public.crm_people p where p.id = p_winner;
  if not found then
    v_reasons := v_reasons || jsonb_build_object('code', 'winner_not_found');
  elsif v_w.merged_into is not null then
    v_reasons := v_reasons || jsonb_build_object('code', 'winner_not_root',
                                                 'root', public.crm_person_root(p_winner));
  end if;
  select * into v_l from public.crm_people p where p.id = p_loser;
  if not found then
    v_reasons := v_reasons || jsonb_build_object('code', 'loser_not_found');
  elsif v_l.merged_into is not null then
    v_reasons := v_reasons || jsonb_build_object('code', 'loser_not_root',
                                                 'root', public.crm_person_root(p_loser));
  end if;
  if jsonb_array_length(v_reasons) > 0 then
    return jsonb_build_object('status', 'refused', 'reasons', v_reasons);
  end if;

  v_bw := public.crm_person_snapshot(p_winner);
  v_bl := public.crm_person_snapshot(p_loser);
  -- An explicit merge is stronger than an earlier kept-apart / dismissed on
  -- the pair (compared by root); it goes ahead and the answer names it.
  select jsonb_build_object('decision', d.decision, 'conflict_id', d.conflict_id,
                            'decided_by', d.decided_by, 'decided_at', d.decided_at)
    into v_prior
    from public.crm_person_pair_decisions d
   where least(public.crm_person_root(d.person_a), public.crm_person_root(d.person_b))
           = least(p_winner, p_loser)
     and greatest(public.crm_person_root(d.person_a), public.crm_person_root(d.person_b))
           = greatest(p_winner, p_loser)
   order by d.decided_at desc
   limit 1;

  with moved as (
    update public.crm_person_links l
       set person_id = p_winner, updated_at = now()
     where l.person_id = p_loser
    returning l.source_table, l.source_id, l.rule, l.source_fp, l.pinned
  ), ev as (
    insert into public.crm_person_link_events
           (source_table, source_id, old_person, new_person, old_fp, new_fp, reason, actor)
    select m.source_table, m.source_id, p_loser, p_winner, m.source_fp, m.source_fp,
           'merge', p_actor
      from moved m
    returning 1
  )
  select coalesce(jsonb_agg(jsonb_build_object(
           'source_table', m.source_table, 'source_id', m.source_id, 'rule', m.rule,
           'source_fp', m.source_fp, 'pinned', m.pinned,
           'old_person', p_loser, 'new_person', p_winner)
         order by m.source_table, m.source_id), '[]')
    into v_links
    from moved m;

  with moved as (
    update public.crm_person_owners o
       set person_id = p_winner
     where o.person_id = p_loser
    returning o.kind, o.value, o.basis
  ), ev as (
    insert into public.crm_person_link_events
           (source_table, source_id, old_person, new_person, reason, actor)
    select 'crm_person_owners', m.kind || ':' || m.value, p_loser, p_winner, 'merge', p_actor
      from moved m
    returning 1
  )
  select coalesce(jsonb_agg(jsonb_build_object(
           'kind', m.kind, 'value', m.value, 'basis', m.basis,
           'old_person', p_loser, 'new_person', p_winner)
         order by m.kind, m.value), '[]')
    into v_owners
    from moved m;

  update public.crm_people p
     set merged_into = p_winner, version = p.version + 1, updated_at = now()
   where p.id = p_loser;
  update public.crm_people p
     set version = p.version + 1, updated_at = now()
   where p.id = p_winner;

  insert into public.crm_person_merges
         (winner_id, loser_id, before_winner, before_loser, changes, conflict_id, reason, actor)
  values (p_winner, p_loser, v_bw, v_bl,
          jsonb_build_object('links', v_links, 'owners', v_owners),
          p_conflict, left(p_reason, 300), p_actor)
  returning id into v_id;

  return jsonb_build_object('status', 'merged', 'merge_id', v_id,
                            'winner', p_winner, 'loser', p_loser,
                            'links_moved', jsonb_array_length(v_links),
                            'owners_moved', jsonb_array_length(v_owners),
                            'prior_decision', v_prior);
end
$$;

CREATE FUNCTION public.crm_mutex_wait() RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
begin
  perform set_config('lock_timeout', '2s', true);
  perform pg_advisory_xact_lock(hashtextextended('crm_people:mutex', 0));
end
$$;

CREATE FUNCTION public.crm_norm_email(p_email text) RETURNS text
    LANGUAGE sql IMMUTABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select case
           when m is null or m = '' or char_length(m) > 254 or position('@' in m) <= 1
                or m ~ '[,()\\"*[:space:]]' then null
           else m
         end
    from (select lower(btrim(p_email)) as m) x
$$;

CREATE FUNCTION public.crm_observe(p_source text, p_id text, p_col text, p_kind text, p_value text, p_assurance text, p_evidence text) RETURNS integer
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_row public.crm_person_identities%rowtype;
begin
  select * into v_row from public.crm_person_identities i
   where i.source_table = p_source and i.source_id = p_id and i.source_col = p_col
     and i.kind = p_kind and i.value = p_value;
  if not found then
    insert into public.crm_person_identities
           (source_table, source_id, source_col, kind, value, assurance, evidence)
    values (p_source, p_id, p_col, p_kind, p_value, p_assurance, p_evidence);
    return 1;
  end if;
  if (v_row.assurance, v_row.evidence) is distinct from (p_assurance, p_evidence)
     or v_row.retracted_at is not null then
    update public.crm_person_identities i
       set assurance = p_assurance, evidence = p_evidence, retracted_at = null,
           last_seen_at = now()
     where i.id = v_row.id;
    return 1;
  end if;
  return 0;
end
$$;

CREATE FUNCTION public.crm_pairs_decided(p_people uuid[]) RETURNS boolean
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select not exists (
    select 1
      from unnest(p_people) x, unnest(p_people) y
     where x < y
       and not exists (
         select 1 from public.crm_person_pair_decisions d
          where least(public.crm_person_root(d.person_a), public.crm_person_root(d.person_b)) = x
            and greatest(public.crm_person_root(d.person_a), public.crm_person_root(d.person_b)) = y))
$$;

CREATE FUNCTION public.crm_people_tg_ids(p_people jsonb) RETURNS jsonb
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $_$
  with recursive q as (
    select distinct e.requested::uuid as person_id, e.requested
      from jsonb_array_elements_text(
        case when jsonb_typeof(p_people) = 'array' then p_people
             else '[]'::jsonb end) e(requested)
  ),
  -- Each requested person up its merged_into chain, at most 32 steps.
  up(person_id, cur, step) as (
    select p.id, p.id, 0
      from q
      join public.crm_people p on p.id = q.person_id
    union all
    select u.person_id, p.merged_into, u.step + 1
      from up u
      join public.crm_people p on p.id = u.cur
     where p.merged_into is not null and u.step < 32
  ),
  r as (
    select q.requested, x.root,
           -- a known person that reaches no root: a broken merge chain
           (x.root is null and exists (select 1 from public.crm_people p
                                        where p.id = q.person_id)) as unresolved
      from q
      left join (select u.person_id, u.cur as root
                   from up u
                   join public.crm_people p on p.id = u.cur
                  where p.merged_into is null) x on x.person_id = q.person_id
  ),
  -- The root and everyone merged into it, at any depth (UNION: a cycle ends).
  tree(root, person_id) as (
    select distinct r.root, r.root from r where r.root is not null
    union
    select t.root, p.id
      from tree t
      join public.crm_people p on p.merged_into = t.person_id
  ),
  tg as (
    select t.root, jsonb_agg(o.value::bigint order by o.value::bigint) as tg_ids
      from tree t
      join public.crm_person_owners o on o.person_id = t.person_id
     where o.kind = 'tg_id'
       -- a hand-made owner with a non-numeric value never breaks the call
       and o.value ~ '^[0-9]{1,18}$'
     group by t.root
  )
  select coalesce(jsonb_object_agg(r.requested, jsonb_build_object(
           'person_id', r.root,
           'tg_ids', coalesce(tg.tg_ids, '[]'::jsonb))
           || case when r.unresolved then '{"unresolved": true}'::jsonb
                   else '{}'::jsonb end), '{}'::jsonb)
    from r
    left join tg on tg.root = r.root
$_$;

CREATE FUNCTION public.crm_person_card(p_person uuid) RETURNS jsonb
    LANGUAGE plpgsql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_root uuid := public.crm_person_root(p_person);
  v_p    public.crm_people%rowtype;
begin
  if v_root is null then
    return null;
  end if;
  select * into v_p from public.crm_people p where p.id = v_root;
  return jsonb_build_object(
    'person_id', v_root,
    'requested', p_person,
    'merged', v_root <> p_person,
    'version', v_p.version,
    'display_name', v_p.display_name,
    'created_at', v_p.created_at,
    'links', (select coalesce(jsonb_agg(jsonb_build_object(
                       'source_table', l.source_table, 'source_id', l.source_id,
                       'rule', l.rule, 'pinned', l.pinned, 'linked_at', l.linked_at,
                       'updated_at', l.updated_at)
                     order by l.source_table, l.linked_at), '[]')
                from public.crm_person_links l where l.person_id = v_root),
    'identities', (select coalesce(jsonb_agg(jsonb_build_object(
                            'kind', i.kind, 'value', i.value, 'assurance', i.assurance,
                            'evidence', i.evidence, 'source_table', i.source_table,
                            'source_id', i.source_id)
                          order by i.kind, i.value, i.source_table), '[]')
                     from public.crm_person_identities i
                     join public.crm_person_links l
                       on l.source_table = i.source_table and l.source_id = i.source_id
                    where l.person_id = v_root and i.retracted_at is null),
    'owners', (select coalesce(jsonb_agg(jsonb_build_object(
                        'kind', o.kind, 'value', o.value, 'basis', o.basis, 'since', o.since)
                      order by o.kind, o.value), '[]')
                 from public.crm_person_owners o where o.person_id = v_root),
    'conflicts', (select coalesce(jsonb_agg(jsonb_build_object(
                           'conflict_id', c.id, 'kind', c.kind, 'value', c.value,
                           'reason', c.reason,
                           'others', (select coalesce(jsonb_agg(distinct
                                                public.crm_person_root(k2.person_id)), '[]')
                                        from public.crm_identity_conflict_claimants k2
                                       where k2.conflict_id = c.id
                                         and public.crm_person_root(k2.person_id) <> v_root))
                         order by c.id), '[]')
                    from public.crm_identity_conflicts c
                   where c.status = 'open'
                     and exists (select 1 from public.crm_identity_conflict_claimants k
                                  where k.conflict_id = c.id
                                    and public.crm_person_root(k.person_id) = v_root)),
    'merges', (select coalesce(jsonb_agg(jsonb_build_object(
                        'merge_id', m.id, 'winner', m.winner_id, 'loser', m.loser_id,
                        'status', m.status, 'actor', m.actor, 'created_at', m.created_at,
                        'undone_at', m.undone_at)
                      order by m.id), '[]')
                 from public.crm_person_merges m
                where m.winner_id = v_root or m.loser_id = v_root
                   or m.winner_id = p_person or m.loser_id = p_person));
end
$$;

CREATE FUNCTION public.crm_person_merge(p_winner uuid, p_loser uuid, p_actor text, p_reason text DEFAULT NULL::text) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
begin
  if p_actor is null or char_length(p_actor) not between 1 and 80 then
    raise exception 'crm_person_merge: actor is required (1..80 chars)' using errcode = '22023';
  end if;
  perform public.crm_mutex_wait();
  return public.crm_merge_apply(p_winner, p_loser, p_actor, p_reason, null);
end
$$;

CREATE FUNCTION public.crm_person_resolve(p_kind text, p_value text) RETURNS jsonb
    LANGUAGE plpgsql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_table  text;
  v_person uuid;
  v_rule   text;
  v_mail   text;
begin
  if p_kind = 'tg_id' then
    select public.crm_person_root(o.person_id), 'tg_owner:' || o.basis into v_person, v_rule
      from public.crm_person_owners o where o.kind = 'tg_id' and o.value = p_value;
    return jsonb_build_object('person_id', v_person, 'rule', v_rule);
  elsif p_kind = 'email' then
    v_mail := public.crm_norm_email(p_value);
    if v_mail is null then
      return jsonb_build_object('person_id', null, 'rule', null, 'candidates', '[]'::jsonb);
    end if;
    select public.crm_person_root(o.person_id), 'email_owner:' || o.basis into v_person, v_rule
      from public.crm_person_owners o where o.kind = 'email' and o.value = v_mail;
    return jsonb_build_object(
      'person_id', v_person, 'rule', v_rule,
      'candidates', (select coalesce(jsonb_agg(distinct public.crm_person_root(l.person_id)), '[]')
                       from public.crm_person_identities i
                       join public.crm_person_links l
                         on l.source_table = i.source_table and l.source_id = i.source_id
                      where i.kind = 'email' and i.value = v_mail and i.retracted_at is null
                        and i.assurance in ('own', 'founder')));
  end if;
  v_table := case p_kind when 'application_id' then 'crm_applications'
                         when 'order_id' then 'crm_orders'
                         when 'registration_id' then 'crm_registrations'
                         when 'gift_id' then 'crm_gifts'
                         when 'member_id' then 'crm_order_members'
                         when 'waitlist_id' then 'crm_waitlist' end;
  if v_table is null then
    raise exception 'crm_person_resolve: unknown kind' using errcode = '22023';
  end if;
  select public.crm_person_root(l.person_id), l.rule into v_person, v_rule
    from public.crm_person_links l where l.source_table = v_table and l.source_id = p_value;
  return jsonb_build_object('person_id', v_person, 'rule', v_rule);
end
$$;

CREATE FUNCTION public.crm_person_root(p_person uuid) RETURNS uuid
    LANGUAGE plpgsql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_cur  uuid := p_person;
  v_next uuid;
  v_step int := 0;
begin
  if p_person is null then
    return null;
  end if;
  loop
    select p.merged_into into v_next from public.crm_people p where p.id = v_cur;
    if not found then
      return null;
    end if;
    if v_next is null then
      return v_cur;
    end if;
    v_step := v_step + 1;
    if v_step > 32 then
      raise exception 'crm_person_root: merged_into chain is cyclic or longer than 32 steps'
        using errcode = 'P0001';
    end if;
    v_cur := v_next;
  end loop;
end
$$;

CREATE FUNCTION public.crm_person_snapshot(p_person uuid) RETURNS jsonb
    LANGUAGE sql STABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  with recursive closure (id) as (
    select p_person
    union
    select p.id from public.crm_people p join closure c on p.merged_into = c.id
  )
  select jsonb_build_object(
    'person', (select jsonb_build_object('id', p.id, 'version', p.version,
                                         'merged_into', p.merged_into,
                                         'display_name', p.display_name)
                 from public.crm_people p where p.id = p_person),
    'links', (select coalesce(jsonb_agg(jsonb_build_object(
                       'source_table', l.source_table, 'source_id', l.source_id,
                       'rule', l.rule, 'source_fp', l.source_fp, 'pinned', l.pinned)
                     order by l.source_table, l.source_id), '[]')
                from public.crm_person_links l where l.person_id = p_person),
    'owners', (select coalesce(jsonb_agg(jsonb_build_object(
                        'kind', o.kind, 'value', o.value, 'basis', o.basis)
                      order by o.kind, o.value), '[]')
                 from public.crm_person_owners o where o.person_id = p_person),
    'tags', (select coalesce(jsonb_agg(jsonb_build_object(
                      'source_key', s.source_key, 'kind', s.kind, 'tag', s.tag,
                      'origin', s.origin, 'set_by', s.set_by,
                      'created_at', s.created_at, 'updated_at', s.updated_at)
                    order by s.source_key, s.kind, s.tag), '[]')
               from public.crm_person_tag_sources s
              where s.person_id in (select c.id from closure c)
                 or s.source_key in (select 'tg:' || o.value
                                       from public.crm_person_owners o
                                      where o.kind = 'tg_id'
                                        and o.person_id in (select c.id from closure c))),
    'prefs', '[]'::jsonb)
$$;

CREATE FUNCTION public.crm_person_tags_backfill() RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_ins int;
  v_upd int;
  v_del int;
begin
  lock table public.crm_lead_tags in share row exclusive mode;
  delete from public.crm_person_tag_sources s
   where s.tg_id is not null
     and not exists (select 1 from public.crm_lead_tags l
                      where l.tg_id = s.tg_id and l.kind = s.kind and l.tag = s.tag);
  get diagnostics v_del = row_count;
  update public.crm_person_tag_sources s
     set origin = l.origin, set_by = l.set_by, created_at = l.created_at,
         updated_at = l.updated_at
    from public.crm_lead_tags l
   where s.source_key = 'tg:' || l.tg_id::text and s.kind = l.kind and s.tag = l.tag
     and (s.origin, s.set_by, s.created_at, s.updated_at)
         is distinct from (l.origin, l.set_by, l.created_at, l.updated_at);
  get diagnostics v_upd = row_count;
  insert into public.crm_person_tag_sources
         (source_key, tg_id, kind, tag, origin, set_by, created_at, updated_at)
  select 'tg:' || l.tg_id::text, l.tg_id, l.kind, l.tag, l.origin, l.set_by, l.created_at,
         l.updated_at
    from public.crm_lead_tags l
   where not exists (select 1 from public.crm_person_tag_sources s
                      where s.source_key = 'tg:' || l.tg_id::text
                        and s.kind = l.kind and s.tag = l.tag);
  get diagnostics v_ins = row_count;
  return jsonb_build_object('inserted', v_ins, 'updated', v_upd, 'deleted', v_del);
end
$$;

CREATE FUNCTION public.crm_person_tags_check() RETURNS jsonb
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  with l as (select 'tg:' || tg_id::text as k, kind, tag, origin, set_by, created_at,
                    updated_at from public.crm_lead_tags),
       m as (select source_key as k, kind, tag, origin, set_by, created_at, updated_at
               from public.crm_person_tag_sources where tg_id is not null)
  select jsonb_build_object(
    'legacy', (select count(*) from l),
    'mirror', (select count(*) from m),
    'missing', (select count(*) from l where not exists (
                  select 1 from m where m.k = l.k and m.kind = l.kind and m.tag = l.tag)),
    'extra', (select count(*) from m where not exists (
                select 1 from l where l.k = m.k and l.kind = m.kind and l.tag = m.tag)),
    'mismatch', (select count(*) from l join m using (k, kind, tag)
                  where (l.origin, l.set_by, l.created_at, l.updated_at)
                        is distinct from (m.origin, m.set_by, m.created_at, m.updated_at)));
$$;

CREATE FUNCTION public.crm_person_tags_direct_json(p_closure uuid[]) RETURNS jsonb
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select coalesce(jsonb_agg(jsonb_build_object(
           'tg_id', null, 'kind', s.kind, 'tag', s.tag, 'origin', s.origin,
           'set_by', s.set_by, 'created_at', s.created_at, 'updated_at', s.updated_at)
           order by s.kind, s.tag, s.source_key), '[]'::jsonb)
    from public.crm_person_tag_sources s
   where s.person_id = any (p_closure);
$$;

CREATE FUNCTION public.crm_person_tags_mirror() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
begin
  if tg_op = 'TRUNCATE' then
    delete from public.crm_person_tag_sources where tg_id is not null;
    return null;
  end if;
  if tg_op in ('UPDATE', 'DELETE') then
    delete from public.crm_person_tag_sources s
     where s.source_key = 'tg:' || old.tg_id::text and s.kind = old.kind and s.tag = old.tag;
  end if;
  if tg_op in ('INSERT', 'UPDATE') then
    insert into public.crm_person_tag_sources as s
           (source_key, tg_id, kind, tag, origin, set_by, created_at, updated_at)
    values ('tg:' || new.tg_id::text, new.tg_id, new.kind, new.tag, new.origin, new.set_by,
            new.created_at, new.updated_at)
    on conflict (source_key, kind, tag) do update
       set origin = excluded.origin, set_by = excluded.set_by,
           created_at = excluded.created_at, updated_at = excluded.updated_at;
  end if;
  return null;
end
$$;

CREATE FUNCTION public.crm_person_tags_of(p_tg_ids jsonb, p_people jsonb) RETURNS jsonb
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $_$
  with tgs as (
    select distinct e::bigint as tg
      from jsonb_array_elements_text(case when jsonb_typeof(p_tg_ids) = 'array'
                                          then p_tg_ids else '[]'::jsonb end) e
     where e ~ '^[0-9]{1,18}$'
  ), roots as (
    select distinct e as root
      from jsonb_array_elements_text(case when jsonb_typeof(p_people) = 'array'
                                          then p_people else '[]'::jsonb end) e
  ), rows as (
    select s.source_key, s.tg_id, null::uuid as person_id, s.kind, s.tag, s.origin,
           s.set_by, s.created_at, s.updated_at
      from public.crm_person_tag_sources s
      join tgs on tgs.tg = s.tg_id
    union all
    select s.source_key, null, r.root, s.kind, s.tag, s.origin, s.set_by, s.created_at,
           s.updated_at
      from public.crm_person_tag_sources s
      cross join lateral (select public.crm_person_root(s.person_id) as root) r
     where s.person_id is not null
       and r.root::text in (select root from roots)
  )
  select coalesce(jsonb_agg(jsonb_build_object(
           'source_key', source_key, 'tg_id', tg_id, 'person_id', person_id, 'kind', kind,
           'tag', tag, 'origin', origin, 'set_by', set_by, 'created_at', created_at,
           'updated_at', updated_at) order by source_key, kind, tag), '[]'::jsonb)
    from rows;
$_$;

CREATE FUNCTION public.crm_person_unmerge(p_merge_id bigint, p_actor text) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_m       public.crm_person_merges%rowtype;
  v_reasons jsonb := '[]';
  v_kept    jsonb;
  v_n_links int;
  v_n_own   int;
  v_out     jsonb;
begin
  if p_actor is null or char_length(p_actor) not between 1 and 80 then
    raise exception 'crm_person_unmerge: actor is required (1..80 chars)' using errcode = '22023';
  end if;
  perform public.crm_mutex_wait();

  select * into v_m from public.crm_person_merges m where m.id = p_merge_id;
  if not found then
    return jsonb_build_object('status', 'refused', 'merge_id', p_merge_id,
                              'reasons', jsonb_build_array(jsonb_build_object('code', 'not_found')));
  end if;
  if v_m.status <> 'merged' then
    return jsonb_build_object('status', 'refused', 'merge_id', p_merge_id,
                              'reasons', jsonb_build_array(jsonb_build_object('code', 'already_undone')));
  end if;

  select v_reasons || coalesce(jsonb_agg(jsonb_build_object('code', 'later_merge',
                                                            'merge_id', m.id) order by m.id), '[]')
    into v_reasons
    from public.crm_person_merges m
   where m.id > v_m.id and m.status = 'merged'
     and (m.winner_id in (v_m.winner_id, v_m.loser_id)
          or m.loser_id in (v_m.winner_id, v_m.loser_id));

  if not exists (select 1 from public.crm_people p
                  where p.id = v_m.loser_id and p.merged_into = v_m.winner_id) then
    v_reasons := v_reasons || jsonb_build_object('code', 'loser_not_merged_into_winner');
  end if;

  select v_reasons || coalesce(jsonb_agg(jsonb_build_object(
           'code', 'link_changed', 'source_table', c.source_table, 'source_id', c.source_id)
           order by c.source_table, c.source_id), '[]')
    into v_reasons
    from jsonb_to_recordset(v_m.changes -> 'links')
         as c(source_table text, source_id text, source_fp text, pinned boolean)
   where not exists (select 1 from public.crm_person_links l
                      where l.source_table = c.source_table and l.source_id = c.source_id
                        and l.person_id = v_m.winner_id and l.source_fp = c.source_fp
                        and l.pinned = c.pinned);

  select v_reasons || coalesce(jsonb_agg(jsonb_build_object(
           'code', 'owner_changed', 'kind', c.kind, 'value', c.value)
           order by c.kind, c.value), '[]')
    into v_reasons
    from jsonb_to_recordset(v_m.changes -> 'owners') as c(kind text, value text, basis text)
   where not exists (select 1 from public.crm_person_owners o
                      where o.kind = c.kind and o.value = c.value
                        and o.person_id = v_m.winner_id);

  -- (4) every tag contribution the loser had at
  -- the merge (before_loser.tags) is still there and unedited: same key,
  -- origin and created_at. An auto row the enricher re-asserted (set_by /
  -- updated_at refreshed, still auto) is not an edit; auto → manual, a remove
  -- or a remove + re-add is.
  select v_reasons || coalesce(jsonb_agg(jsonb_build_object(
           'code', 'tag_changed', 'source_key', c.source_key, 'kind', c.kind, 'tag', c.tag)
           order by c.source_key, c.kind, c.tag), '[]')
    into v_reasons
    from jsonb_to_recordset(coalesce(v_m.before_loser -> 'tags', '[]'))
         as c(source_key text, kind text, tag text, origin text, created_at timestamptz)
   where not exists (select 1 from public.crm_person_tag_sources s
                      where s.source_key = c.source_key and s.kind = c.kind
                        and s.tag = c.tag and s.origin = c.origin
                        and s.created_at = c.created_at);

  if jsonb_array_length(v_reasons) > 0 then
    return jsonb_build_object('status', 'refused', 'merge_id', p_merge_id, 'reasons', v_reasons);
  end if;

  -- The journaled rule comes back too: the fingerprint (checked above) was
  -- computed with it; a pin + unpin since the merge left rule 'pinned' on it.
  with back as (
    update public.crm_person_links l
       set person_id = v_m.loser_id, rule = coalesce(c.rule, l.rule), updated_at = now()
      from jsonb_to_recordset(v_m.changes -> 'links')
           as c(source_table text, source_id text, rule text)
     where l.source_table = c.source_table and l.source_id = c.source_id
    returning l.source_table, l.source_id, l.source_fp
  ), ev as (
    insert into public.crm_person_link_events
           (source_table, source_id, old_person, new_person, old_fp, new_fp, reason, actor)
    select b.source_table, b.source_id, v_m.winner_id, v_m.loser_id, b.source_fp, b.source_fp,
           'unmerge', p_actor
      from back b
    returning 1
  )
  select count(*) into v_n_links from ev;

  with back as (
    update public.crm_person_owners o
       set person_id = v_m.loser_id
      from jsonb_to_recordset(v_m.changes -> 'owners') as c(kind text, value text)
     where o.kind = c.kind and o.value = c.value
    returning o.kind, o.value
  ), ev as (
    insert into public.crm_person_link_events
           (source_table, source_id, old_person, new_person, reason, actor)
    select 'crm_person_owners', b.kind || ':' || b.value, v_m.winner_id, v_m.loser_id,
           'unmerge', p_actor
      from back b
    returning 1
  )
  select count(*) into v_n_own from ev;

  -- Links that came to the winner after the merge (not its own before, not
  -- moved by it): they stay with the winner.
  select coalesce(jsonb_agg(jsonb_build_object('source_table', l.source_table,
                                               'source_id', l.source_id)
                            order by l.source_table, l.source_id), '[]')
    into v_kept
    from public.crm_person_links l
   where l.person_id = v_m.winner_id
     and not exists (select 1 from jsonb_to_recordset(v_m.before_winner -> 'links')
                                    as b(source_table text, source_id text)
                      where b.source_table = l.source_table and b.source_id = l.source_id);

  -- They were decided while the loser was merged (a child of a returned
  -- application, a carrier of a returned address): the next pass, even
  -- incremental, decides them again (linker_ver 0 = stale).
  update public.crm_person_links l
     set linker_ver = 0
   where l.person_id = v_m.winner_id and not l.pinned
     and exists (select 1 from jsonb_to_recordset(v_kept) as k(source_table text, source_id text)
                  where k.source_table = l.source_table and k.source_id = l.source_id);

  update public.crm_people p
     set merged_into = null, version = p.version + 1, updated_at = now()
   where p.id = v_m.loser_id;
  update public.crm_people p
     set version = p.version + 1, updated_at = now()
   where p.id = v_m.winner_id;

  v_out := jsonb_build_object('status', 'undone', 'merge_id', p_merge_id,
                              'winner', v_m.winner_id, 'loser', v_m.loser_id,
                              'links_returned', v_n_links, 'owners_returned', v_n_own,
                              'kept_on_winner', v_kept);
  update public.crm_person_merges m
     set status = 'undone', undone_at = now(), undone_by = p_actor, undo_result = v_out
   where m.id = p_merge_id;
  return v_out;
end
$$;

CREATE FUNCTION public.crm_refresh_email_conflicts(p_emails text[], p_conflicting text[], OUT opened integer, OUT added integer) RETURNS record
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  r        record;
  v_id     bigint;
  v_reason text;
  v_n      int;
begin
  opened := 0;
  added := 0;
  for r in
    select e.value,
           array_agg(distinct public.crm_person_root(l.person_id)) as persons
      from public.crm_person_identities e
      join public.crm_person_links l
        on l.source_table = e.source_table and l.source_id = e.source_id
       and l.rule <> 'row_only'
     where e.kind = 'email' and e.retracted_at is null
       and e.assurance in ('own', 'founder')
       and (p_emails is null or e.value = any (p_emails))
     group by e.value
    having count(distinct public.crm_person_root(l.person_id)) >= 2
     order by e.value
  loop
    v_reason := case when r.value = any (p_conflicting) then 'shared_email'
                     else 'email_candidate' end;
    select c.id into v_id from public.crm_identity_conflicts c
     where c.kind = 'email' and c.value = r.value and c.status = 'open'
       and c.reason = v_reason;
    if v_id is null then
      if public.crm_pairs_decided(r.persons) then
        continue;
      end if;
      insert into public.crm_identity_conflicts (kind, value, reason)
      values ('email', r.value, v_reason)
      returning id into v_id;
      opened := opened + 1;
    end if;
    insert into public.crm_identity_conflict_claimants (conflict_id, person_id)
    select v_id, p from unnest(r.persons) p
    on conflict do nothing;
    get diagnostics v_n = row_count;
    added := added + v_n;
    if v_n > 0 then
      update public.crm_identity_conflicts c set updated_at = now() where c.id = v_id;
    end if;
  end loop;
end
$$;

CREATE FUNCTION public.crm_review_list(p_limit integer DEFAULT 50) RETURNS jsonb
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select coalesce(jsonb_agg(x.item order by x.created_at, x.id), '[]')
    from (
      select c.id, c.created_at, jsonb_build_object(
               'conflict_id', c.id, 'kind', c.kind, 'value', c.value, 'reason', c.reason,
               'created_at', c.created_at, 'updated_at', c.updated_at,
               'claimants', (
                 select coalesce(jsonb_agg(jsonb_build_object(
                          'person_id', r.root,
                          'tg_ids', (select coalesce(jsonb_agg(o.value order by o.value), '[]')
                                       from public.crm_person_owners o
                                      where o.person_id = r.root and o.kind = 'tg_id'),
                          'links', (select coalesce(jsonb_object_agg(z.source_table, z.n), '{}')
                                      from (select l.source_table, count(*) as n
                                              from public.crm_person_links l
                                             where l.person_id = r.root
                                             group by l.source_table) z))
                          order by r.root), '[]')
                   from (select distinct public.crm_person_root(k.person_id) as root
                           from public.crm_identity_conflict_claimants k
                          where k.conflict_id = c.id) r),
               'earlier', (
                 select coalesce(jsonb_agg(jsonb_build_object(
                          'conflict_id', e.id, 'status', e.status, 'resolved_at', e.resolved_at)
                          order by e.id), '[]')
                   from public.crm_identity_conflicts e
                  where e.kind = c.kind and e.value = c.value and e.status <> 'open')) as item
        from public.crm_identity_conflicts c
       where c.status = 'open'
       order by c.created_at, c.id
       limit greatest(1, least(coalesce(p_limit, 50), 500))
    ) x
$$;

CREATE FUNCTION public.crm_source_rows() RETURNS TABLE(source_table text, source_id text, prio integer, tg bigint, tg_col text, tg_assurance text, tg_evidence text, email text, email_col text, email_assurance text, email_evidence text, application_id uuid, anchor_tg bigint, activity_at timestamp with time zone)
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
  --   e-mail: never joins people. A form e-mail is unverified ('weak'), a bind
  --     e-mail is the order's ('payer'): observed for the card, and a typed
  --     address of somebody else never puts the touch on that person's card.
  select 'crm_acq_touches', t.id::text, 10,
         g.tg, 'tg_id',
         case when g.tg is null then null
              when t.kind = 'form_signup' then 'weak' else 'verified' end,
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
                             where b.tg_id = t.tg_id and b.kind <> 'form_signup'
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
