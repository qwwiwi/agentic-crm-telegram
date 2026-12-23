-- Functions: lead tags, touches, chat coverage, the manual payment ledger.
-- Schema dump (pg_dump --schema-only). Plain PostgreSQL 16+.
set client_encoding = 'UTF8';
set standard_conforming_strings = on;
set check_function_bodies = false;
set client_min_messages = warning;

CREATE FUNCTION public.crm_cancel_manual_order(p_order_id uuid, p_reason text, p_cancelled_by bigint) RETURNS jsonb
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
declare
  v_order   crm_orders%rowtype;
  v_net     bigint;
  v_reason  text := nullif(btrim(coalesce(p_reason, '')), '');
begin
  select * into v_order from crm_orders where id = p_order_id for update;
  if not found then
    return jsonb_build_object('status', 'not_found');
  end if;
  if v_order.stream <> 'main' or v_order.provider is distinct from 'invoice_manual' then
    return jsonb_build_object('status', 'not_manual');
  end if;
  if v_order.status = 'cancelled' then
    return jsonb_build_object('status', 'already_cancelled', 'order', to_jsonb(v_order));
  end if;
  if v_order.status not in ('created', 'payment_pending', 'partially_paid') then
    return jsonb_build_object('status', 'not_cancellable', 'order_status', v_order.status);
  end if;
  select coalesce(sum(amount_minor), 0) into v_net
    from crm_order_payments where order_id = p_order_id;
  if v_net <> 0 then
    return jsonb_build_object('status', 'has_payments', 'net_minor', v_net);
  end if;
  if v_reason is null or char_length(v_reason) > 500 or p_cancelled_by is null then
    return jsonb_build_object('status', 'bad_reason');
  end if;

  perform set_config('crm.ledger_write', '1', true);
  update crm_orders
     set status = 'cancelled', amount_paid_minor = 0, cancelled_at = now(),
         cancel_reason = v_reason, cancelled_by_tg = p_cancelled_by, updated_at = now()
   where id = p_order_id
  returning * into v_order;
  perform set_config('crm.ledger_write', '', true);

  return jsonb_build_object('status', 'cancelled', 'order', to_jsonb(v_order));
end;
$$;

CREATE FUNCTION public.crm_dm_chat_status_upsert(p_rows jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_row     jsonb;
  v_tg      bigint;
  v_status  text;
  v_through timestamptz;
  v_checked timestamptz;
  v_hit     bigint;
  v_applied int := 0;
  v_ignored int := 0;
begin
  if p_rows is null or jsonb_typeof(p_rows) <> 'array' then
    raise exception 'crm_dm_chat_status_upsert: an array is required'
      using errcode = '22023';
  end if;
  for v_row in select x from jsonb_array_elements(p_rows) x
  loop
    v_tg := (v_row->>'tg_id')::bigint;
    v_status := v_row->>'status';
    if v_tg is null or v_tg <= 0 or v_status not in ('covered', 'no_dialog') then
      raise exception 'crm_dm_chat_status_upsert: bad row' using errcode = '22023';
    end if;
    v_through := case when v_status = 'covered'
                      then (v_row->>'covered_through')::timestamptz end;
    v_checked := coalesce((v_row->>'checked_at')::timestamptz, now());
    v_hit := null;
    insert into public.crm_dm_chat_status as t
           (tg_id, status, covered_through, checked_at, updated_at)
    values (v_tg, v_status, v_through, v_checked, now())
    on conflict (tg_id) do update
       set status = excluded.status,
           covered_through = case when excluded.status = 'covered'
                                  then greatest(t.covered_through, excluded.covered_through)
                                  end,
           checked_at = excluded.checked_at,
           updated_at = now()
     where excluded.checked_at >= t.checked_at
       and not (t.status = 'covered' and excluded.status = 'no_dialog')
    returning t.tg_id into v_hit;
    if v_hit is null then
      v_ignored := v_ignored + 1;
    else
      v_applied := v_applied + 1;
    end if;
  end loop;
  return jsonb_build_object('applied', v_applied, 'ignored', v_ignored);
end
$$;

CREATE FUNCTION public.crm_lead_tag_manual(p_tg_id bigint, p_kind text, p_tag text, p_action text, p_set_by text) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_n integer;
begin
  if p_tg_id is null or p_kind is null or p_tag is null
     or p_action is null or p_action not in ('add', 'remove')
     or p_set_by is null or btrim(p_set_by) = '' then
    raise exception 'crm_lead_tag_manual: bad arguments' using errcode = '22023';
  end if;
  perform pg_advisory_xact_lock(hashtextextended('crm_lead_tags:' || p_tg_id::text, 0));
  if p_action = 'add' then
    insert into public.crm_lead_tags as l (tg_id, kind, tag, origin, set_by)
    values (p_tg_id, p_kind, p_tag, 'manual', btrim(p_set_by))
    on conflict (tg_id, kind, tag) do update
       set origin = 'manual', set_by = excluded.set_by, updated_at = now()
     where l.origin = 'auto';
  else
    delete from public.crm_lead_tags
     where tg_id = p_tg_id and kind = p_kind and tag = p_tag;
  end if;
  get diagnostics v_n = row_count;
  return jsonb_build_object('changed', v_n > 0,
                            'tags', public.crm_lead_tags_of(array[p_tg_id]));
end;
$$;

CREATE FUNCTION public.crm_lead_tags_facets(p_tg_ids jsonb) RETURNS jsonb
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select jsonb_build_object('facets', coalesce(jsonb_agg(jsonb_build_object(
           'kind', f.kind, 'tag', f.tag, 'count', f.n)
           order by f.n desc, f.kind, f.tag), '[]'::jsonb))
    from (select t.kind, t.tag, count(*) as n
            from jsonb_array_elements_text(
                   case when jsonb_typeof(p_tg_ids) = 'array' then p_tg_ids
                        else '[]'::jsonb end) x (tg)
            join public.crm_lead_tags t on t.tg_id = x.tg::bigint
           group by t.kind, t.tag) f;
$$;

CREATE FUNCTION public.crm_lead_tags_of(p_tg_ids bigint[]) RETURNS jsonb
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
  select coalesce(jsonb_agg(jsonb_build_object(
           'tg_id', t.tg_id, 'kind', t.kind, 'tag', t.tag, 'origin', t.origin,
           'set_by', t.set_by, 'created_at', t.created_at, 'updated_at', t.updated_at)
           order by t.tg_id, t.kind, t.tag), '[]'::jsonb)
    from public.crm_lead_tags t
   where t.tg_id = any (p_tg_ids);
$$;

CREATE FUNCTION public.crm_lead_tags_replace_auto(p_items jsonb, p_set_by text) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_tg bigint;
  v_tg_ids bigint[];
  v_deleted integer;
  v_upserted integer;
begin
  if p_items is null or jsonb_typeof(p_items) <> 'array' then
    raise exception 'crm_lead_tags_replace_auto: items must be an array'
      using errcode = '22023';
  end if;
  if jsonb_array_length(p_items) > 200 then
    raise exception 'crm_lead_tags_replace_auto: at most 200 items'
      using errcode = '22023';
  end if;
  if p_set_by is null or btrim(p_set_by) = '' then
    raise exception 'crm_lead_tags_replace_auto: set_by is required'
      using errcode = '22023';
  end if;
  if exists (select 1 from jsonb_array_elements(p_items) i
              where jsonb_typeof(i -> 'kinds') is distinct from 'array'
                 -- tags is required: clearing is an explicit [], never a missing key
                 or jsonb_typeof(i -> 'tags') is distinct from 'array'
                 or (i ->> 'tg_id') is null) or exists (
       select 1 from jsonb_array_elements(p_items) i,
                     jsonb_array_elements(coalesce(i -> 'tags', '[]'::jsonb)) t
        where (t ->> 'kind') is null or (t ->> 'tag') is null) then
    raise exception 'crm_lead_tags_replace_auto: bad item'
      using errcode = '22023';
  end if;
  select array_agg(x order by x) into v_tg_ids
    from (select distinct (i ->> 'tg_id')::bigint as x
            from jsonb_array_elements(p_items) i) s;
  if coalesce(cardinality(v_tg_ids), 0) <> jsonb_array_length(p_items) then
    raise exception 'crm_lead_tags_replace_auto: duplicate tg_id'
      using errcode = '22023';
  end if;
  if exists (select 1 from jsonb_array_elements(p_items) i,
                           jsonb_array_elements(coalesce(i -> 'tags', '[]'::jsonb)) t
              where not ((i -> 'kinds') ? (t ->> 'kind'))) then
    raise exception 'crm_lead_tags_replace_auto: tag kind not in kinds'
      using errcode = '22023';
  end if;

  foreach v_tg in array coalesce(v_tg_ids, '{}') loop
    perform pg_advisory_xact_lock(hashtextextended('crm_lead_tags:' || v_tg::text, 0));
  end loop;

  with want as (
    select distinct (i ->> 'tg_id')::bigint as tg_id, t ->> 'kind' as kind,
           t ->> 'tag' as tag
      from jsonb_array_elements(p_items) i,
           jsonb_array_elements(coalesce(i -> 'tags', '[]'::jsonb)) t
  ), scope as (
    select (i ->> 'tg_id')::bigint as tg_id, k.kind
      from jsonb_array_elements(p_items) i,
           jsonb_array_elements_text(i -> 'kinds') k (kind)
  ), d as (
    delete from public.crm_lead_tags l
     using scope s
     where l.tg_id = s.tg_id and l.kind = s.kind and l.origin = 'auto'
       and not exists (select 1 from want w
                        where w.tg_id = l.tg_id and w.kind = l.kind and w.tag = l.tag)
    returning 1
  )
  select count(*) into v_deleted from d;

  with want as (
    select distinct (i ->> 'tg_id')::bigint as tg_id, t ->> 'kind' as kind,
           t ->> 'tag' as tag
      from jsonb_array_elements(p_items) i,
           jsonb_array_elements(coalesce(i -> 'tags', '[]'::jsonb)) t
  ), u as (
    insert into public.crm_lead_tags as l (tg_id, kind, tag, origin, set_by)
    select tg_id, kind, tag, 'auto', btrim(p_set_by) from want
    on conflict (tg_id, kind, tag) do update
       set set_by = excluded.set_by, updated_at = now()
     where l.origin = 'auto'
    returning 1
  )
  select count(*) into v_upserted from u;

  return jsonb_build_object('deleted', v_deleted, 'upserted', v_upserted,
                            'tags', public.crm_lead_tags_of(v_tg_ids));
end;
$$;

CREATE FUNCTION public.crm_manual_status(p_net bigint, p_total bigint) RETURNS text
    LANGUAGE sql IMMUTABLE
    AS $$
  select case when p_net >= p_total then 'paid'
              when p_net > 0 then 'partially_paid'
              else 'payment_pending' end;
$$;

CREATE FUNCTION public.crm_record_order_payment(p_order_id uuid, p_amount_minor bigint, p_paid_at timestamp with time zone, p_note text, p_recorded_by bigint, p_idempotency_key text, p_allow_overpay boolean DEFAULT false) RETURNS jsonb
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
declare
  v_order   crm_orders%rowtype;
  v_prev    crm_order_payments%rowtype;
  v_pay     crm_order_payments%rowtype;
  v_paid    bigint;
  v_total   bigint;
  v_full    boolean;
  v_dup     boolean;
begin
  -- Serialise every write to this order (and the idempotency check) on its row.
  select * into v_order from crm_orders where id = p_order_id for update;
  if not found then
    return jsonb_build_object('status', 'not_found');
  end if;

  select * into v_prev from crm_order_payments
   where idempotency_key = p_idempotency_key;
  if found then
    if v_prev.order_id = p_order_id then
      return jsonb_build_object('status', 'duplicate', 'payment', to_jsonb(v_prev),
                                'order', to_jsonb(v_order));
    end if;
    return jsonb_build_object('status', 'key_conflict');
  end if;

  if v_order.stream <> 'main' or v_order.provider is distinct from 'invoice_manual' then
    return jsonb_build_object('status', 'not_manual');
  end if;
  if v_order.status not in ('created', 'payment_pending', 'partially_paid') then
    return jsonb_build_object('status', 'not_payable', 'order_status', v_order.status);
  end if;
  if p_amount_minor is null or p_amount_minor <= 0 or p_paid_at is null
     or p_recorded_by is null then
    return jsonb_build_object('status', 'bad_amount');
  end if;

  select coalesce(sum(amount_minor), 0) into v_paid
    from crm_order_payments where order_id = p_order_id;
  v_total := v_paid + p_amount_minor;
  if v_total > v_order.amount_minor and not coalesce(p_allow_overpay, false) then
    return jsonb_build_object('status', 'overpay',
                              'remaining_minor', greatest(v_order.amount_minor - v_paid, 0));
  end if;
  v_full := v_total >= v_order.amount_minor;

  select exists(
    select 1 from crm_order_payments p
     where p.order_id = p_order_id and p.kind = 'payment'
       and p.amount_minor = p_amount_minor
       and (p.paid_at at time zone 'Europe/Moscow')::date
           = (p_paid_at at time zone 'Europe/Moscow')::date
       and p.created_at > now() - interval '10 minutes'
       and not exists (select 1 from crm_order_payments r
                        where r.reverses_payment_id = p.id))
    into v_dup;

  perform set_config('crm.ledger_write', '1', true);
  begin
    insert into crm_order_payments (order_id, kind, amount_minor, currency, paid_at,
                                        method, note, recorded_by, idempotency_key)
    values (p_order_id, 'payment', p_amount_minor, v_order.currency, p_paid_at, 'invoice',
            nullif(btrim(coalesce(p_note, '')), ''), p_recorded_by, p_idempotency_key)
    returning * into v_pay;
  exception when unique_violation then
    -- The same key raced in for ANOTHER order (this order's row lock serialises
    -- same-order replays, which the lookup above already answered).
    perform set_config('crm.ledger_write', '', true);
    return jsonb_build_object('status', 'key_conflict');
  end;

  update crm_orders
     set amount_paid_minor = v_total,
         status = crm_manual_status(v_total, v_order.amount_minor),
         paid_at = case when v_full then coalesce(paid_at, p_paid_at) else paid_at end,
         updated_at = now()
   where id = p_order_id
  returning * into v_order;
  perform set_config('crm.ledger_write', '', true);

  return jsonb_build_object('status', 'recorded', 'payment', to_jsonb(v_pay),
                            'order', to_jsonb(v_order), 'fully_paid', v_full,
                            'remaining_minor', greatest(v_order.amount_minor - v_total, 0),
                            'possible_duplicate', v_dup);
end;
$$;

CREATE FUNCTION public.crm_reverse_order_payment(p_payment_id uuid, p_reason text, p_recorded_by bigint) RETURNS jsonb
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
declare
  v_pay     crm_order_payments%rowtype;
  v_prev    crm_order_payments%rowtype;
  v_rev     crm_order_payments%rowtype;
  v_order   crm_orders%rowtype;
  v_net     bigint;
  v_constraint text;
  v_reason  text := nullif(btrim(coalesce(p_reason, '')), '');
begin
  select * into v_pay from crm_order_payments
   where id = p_payment_id and kind = 'payment';
  if not found then
    return jsonb_build_object('status', 'not_found');
  end if;
  select * into v_order from crm_orders where id = v_pay.order_id for update;
  if v_order.stream <> 'main' or v_order.provider is distinct from 'invoice_manual' then
    return jsonb_build_object('status', 'not_manual');
  end if;
  select * into v_prev from crm_order_payments where reverses_payment_id = p_payment_id;
  if found then
    return jsonb_build_object('status', 'already_reversed', 'reversal', to_jsonb(v_prev),
                              'order', to_jsonb(v_order));
  end if;
  if v_order.status not in ('payment_pending', 'partially_paid', 'paid') then
    return jsonb_build_object('status', 'not_reversible', 'order_status', v_order.status);
  end if;
  if v_reason is null or char_length(v_reason) > 500 or p_recorded_by is null then
    return jsonb_build_object('status', 'bad_reason');
  end if;

  perform set_config('crm.ledger_write', '1', true);
  begin
    insert into crm_order_payments (order_id, kind, amount_minor, currency, paid_at,
                                        method, note, recorded_by, idempotency_key,
                                        reverses_payment_id)
    values (v_pay.order_id, 'reversal', -v_pay.amount_minor, v_pay.currency, now(),
            'invoice', v_reason, p_recorded_by, 'void:' || p_payment_id::text,
            p_payment_id)
    returning * into v_rev;

    select coalesce(sum(amount_minor), 0) into v_net
      from crm_order_payments where order_id = v_pay.order_id;
    update crm_orders
       set amount_paid_minor = v_net,
           status = crm_manual_status(v_net, v_order.amount_minor),
           paid_at = case when v_net >= v_order.amount_minor then paid_at else null end,
           updated_at = now()
     where id = v_pay.order_id
    returning * into v_order;
  exception when unique_violation then
    -- Re-opening a PAID order while the same application already has another open
    -- invoice (uq_crm_orders_open_manual_per_app): the reversal row and the
    -- status change are both rolled back with this sub-block.
    get stacked diagnostics v_constraint = constraint_name;
    perform set_config('crm.ledger_write', '', true);
    if v_constraint = 'uq_crm_orders_open_manual_per_app' then
      return jsonb_build_object('status', 'open_invoice_exists');
    end if;
    raise;
  end;
  perform set_config('crm.ledger_write', '', true);

  return jsonb_build_object('status', 'reversed', 'reversal', to_jsonb(v_rev),
                            'order', to_jsonb(v_order));
end;
$$;

CREATE FUNCTION public.crm_order_payments_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
begin
  if tg_op = 'INSERT'
     and coalesce(current_setting('crm.ledger_write', true), '') = '1' then
    return new;
  end if;
  raise exception 'crm_order_payments is append-only and written only by the ledger functions'
    using errcode = 'insufficient_privilege';
end;
$$;

CREATE FUNCTION public.crm_orders_manual_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public'
    AS $$
begin
  if coalesce(current_setting('crm.ledger_write', true), '') = '1' then
    return new;
  end if;
  if tg_op = 'INSERT' then
    if new.provider = 'invoice_manual'
       and (new.status not in ('created', 'payment_pending')
            or new.amount_paid_minor <> 0 or new.paid_at is not null) then
      raise exception 'crm_orders: an invoice_manual order is born unpaid'
        using errcode = 'check_violation';
    end if;
    return new;
  end if;
  if (old.provider = 'invoice_manual' or new.provider = 'invoice_manual')
     and (new.provider is distinct from old.provider
          or new.status is distinct from old.status
          or new.amount_paid_minor is distinct from old.amount_paid_minor
          or new.amount_minor is distinct from old.amount_minor
          or new.paid_at is distinct from old.paid_at
          or new.stream is distinct from old.stream) then
    raise exception 'crm_orders: invoice_manual money/status changes only via the ledger functions'
      using errcode = 'check_violation';
  end if;
  return new;
end;
$$;

CREATE FUNCTION public.crm_acq_touch_record(p jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
declare
  v_id uuid;
begin
  insert into public.crm_acq_touches as t
         (source_ref, kind, source, tg_id, email, phone, tg_username, name, occurred_at,
          client_created_at)
  values (p ->> 'source_ref', p ->> 'kind', p ->> 'source', (p ->> 'tg_id')::bigint,
          nullif(lower(btrim(p ->> 'email')), ''), nullif(btrim(p ->> 'phone'), ''),
          nullif(btrim(p ->> 'tg_username'), ''), nullif(btrim(p ->> 'name'), ''),
          (p ->> 'occurred_at')::timestamptz, (p ->> 'client_created_at')::timestamptz)
  on conflict (source_ref) do nothing
  returning t.id into v_id;
  if v_id is not null then
    return jsonb_build_object('recorded', true, 'id', v_id);
  end if;
  select t.id into v_id from public.crm_acq_touches t where t.source_ref = p ->> 'source_ref';
  return jsonb_build_object('recorded', false, 'id', v_id);
end
$$;
