-- Tables, keys and indexes.
-- Schema dump (pg_dump --schema-only). Plain PostgreSQL 16+.
set client_encoding = 'UTF8';
set standard_conforming_strings = on;
set check_function_bodies = false;
set client_min_messages = warning;

CREATE FUNCTION public.crm_lead_tag_ok(p_tag text) RETURNS boolean
    LANGUAGE plpgsql IMMUTABLE
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $_$
declare
  v_m text[];
  v_y integer;
  v_mo integer;
  v_d integer;
begin
  if p_tag is null or position('@' in p_tag) > 0 then
    return false;
  end if;
  if p_tag !~ '([0-9][^0-9]*){7}' then
    return true;
  end if;
  v_m := regexp_match(p_tag, E'^webinar_([0-9]{4})(-?)([0-9]{2})\\2([0-9]{2})$');
  if v_m is null then
    return false;
  end if;
  v_y := v_m[1]::integer;
  v_mo := v_m[3]::integer;
  v_d := v_m[4]::integer;
  if v_y not between 2024 and 2030 or v_mo not between 1 and 12 or v_d < 1 then
    return false;
  end if;
  return v_d <= extract(day from make_date(v_y, v_mo, 1) + interval '1 month'
                                 - interval '1 day')::integer;
end;
$_$;

CREATE TYPE public.crm_source_row AS (
	source_table text,
	source_id text,
	prio integer,
	tg bigint,
	tg_col text,
	tg_assurance text,
	tg_evidence text,
	email text,
	email_col text,
	email_assurance text,
	email_evidence text,
	application_id uuid,
	anchor_tg bigint,
	activity_at timestamp with time zone
);

CREATE TABLE public.crm_agent_assignments (
    id bigint NOT NULL,
    agent_id bigint NOT NULL,
    skills jsonb DEFAULT '[]'::jsonb NOT NULL,
    rules jsonb DEFAULT '[]'::jsonb NOT NULL,
    overrides jsonb DEFAULT '{}'::jsonb NOT NULL,
    skill_version text,
    set_by text NOT NULL,
    set_at timestamp with time zone DEFAULT now() NOT NULL,
    superseded_at timestamp with time zone,
    CONSTRAINT crm_agent_assignments_overrides_check CHECK ((jsonb_typeof(overrides) = 'object'::text)),
    CONSTRAINT crm_agent_assignments_rules_check CHECK ((jsonb_typeof(rules) = 'array'::text)),
    CONSTRAINT crm_agent_assignments_set_by_check CHECK (((char_length(set_by) >= 1) AND (char_length(set_by) <= 80))),
    CONSTRAINT crm_agent_assignments_skill_version_check CHECK (((skill_version IS NULL) OR (char_length(skill_version) <= 200))),
    CONSTRAINT crm_agent_assignments_skills_check CHECK ((jsonb_typeof(skills) = 'array'::text))
);

CREATE TABLE public.crm_agents (
    id bigint NOT NULL,
    name text NOT NULL,
    owner text,
    host text,
    purpose text,
    status text DEFAULT 'active'::text NOT NULL,
    created_by text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT crm_agents_created_by_check CHECK (((created_by IS NULL) OR (char_length(created_by) <= 80))),
    CONSTRAINT crm_agents_host_check CHECK (((host IS NULL) OR ((char_length(host) >= 1) AND (char_length(host) <= 120)))),
    CONSTRAINT crm_agents_name_check CHECK (((name ~ '^[a-z0-9][a-z0-9_.-]{0,39}$'::text) AND (name <> 'founder'::text))),
    CONSTRAINT crm_agents_owner_check CHECK (((owner IS NULL) OR ((char_length(owner) >= 1) AND (char_length(owner) <= 80)))),
    CONSTRAINT crm_agents_purpose_check CHECK (((purpose IS NULL) OR (char_length(purpose) <= 200))),
    CONSTRAINT crm_agents_status_check CHECK ((status = ANY (ARRAY['active'::text, 'paused'::text, 'retired'::text])))
);

CREATE TABLE public.crm_api_keys (
    id bigint NOT NULL,
    name text NOT NULL,
    key_sha256 text NOT NULL,
    scopes text[] NOT NULL,
    note text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    expires_at timestamp with time zone,
    revoked_at timestamp with time zone,
    agent_id bigint,
    CONSTRAINT crm_api_keys_key_sha256_check CHECK ((key_sha256 ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT crm_api_keys_name_check CHECK ((name ~ '^[a-z0-9][a-z0-9_.-]{0,39}$'::text)),
    CONSTRAINT crm_api_keys_note_check CHECK (((note IS NULL) OR (char_length(note) <= 200))),
    CONSTRAINT crm_api_keys_scopes_check CHECK (((cardinality(scopes) >= 1) AND (scopes <@ ARRAY['crm:read'::text, 'crm:write'::text, 'crm:contact'::text, 'crm:founder'::text, 'crm:lookup'::text, 'agent:dm-archive:write'::text, 'agent:dm-archive:read'::text, 'agent:dm-events:write'::text, 'agent:notes:write'::text])))
);

CREATE TABLE public.crm_agent_log (
    id bigint NOT NULL,
    agent_id bigint NOT NULL,
    kind text NOT NULL,
    actor text NOT NULL,
    actor_sha8 text,
    key_name text,
    key_sha8 text,
    payload jsonb DEFAULT '{}'::jsonb NOT NULL,
    at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT crm_agent_log_actor_check CHECK (((char_length(actor) >= 1) AND (char_length(actor) <= 80))),
    CONSTRAINT crm_agent_log_actor_sha8_check CHECK (((actor_sha8 IS NULL) OR (actor_sha8 ~ '^[0-9a-f]{8}$'::text))),
    CONSTRAINT crm_agent_log_key_name_check CHECK (((key_name IS NULL) OR (char_length(key_name) <= 40))),
    CONSTRAINT crm_agent_log_key_sha8_check CHECK (((key_sha8 IS NULL) OR (key_sha8 ~ '^[0-9a-f]{8}$'::text))),
    CONSTRAINT crm_agent_log_kind_check CHECK ((kind = ANY (ARRAY['agent_created'::text, 'agent_updated'::text, 'key_issued'::text, 'key_revoked'::text, 'assignment_set'::text])))
);

CREATE TABLE public.crm_state (
    person_id uuid NOT NULL,
    status text,
    status_reason text,
    status_note text,
    status_until date,
    status_source text,
    status_at timestamp with time zone,
    status_by text,
    status_by_tg bigint,
    reopened_at timestamp with time zone,
    temperature text,
    temperature_source text,
    temperature_at timestamp with time zone,
    primary_email text,
    primary_tg_id bigint,
    primary_set_at timestamp with time zone,
    primary_set_by text,
    version bigint DEFAULT 0 NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT crm_state_open_clean CHECK (((status IS NOT NULL) OR ((status_reason IS NULL) AND (status_note IS NULL) AND (status_until IS NULL)))),
    CONSTRAINT crm_state_primary_email_check CHECK (((primary_email IS NULL) OR (char_length(primary_email) <= 254))),
    CONSTRAINT crm_state_primary_set_by_check CHECK (((primary_set_by IS NULL) OR (char_length(primary_set_by) <= 80))),
    CONSTRAINT crm_state_primary_tg_id_check CHECK (((primary_tg_id IS NULL) OR (primary_tg_id > 0))),
    CONSTRAINT crm_state_status_by_check CHECK (((status_by IS NULL) OR (char_length(status_by) <= 80))),
    CONSTRAINT crm_state_status_check CHECK (((status IS NULL) OR (status = ANY (ARRAY['declined'::text, 'no_response'::text, 'postponed'::text])))),
    CONSTRAINT crm_state_status_note_check CHECK (((status_note IS NULL) OR (char_length(status_note) <= 300))),
    CONSTRAINT crm_state_status_reason_check CHECK (((status_reason IS NULL) OR (status_reason = ANY (ARRAY['price'::text, 'not_now'::text, 'wrong_product'::text, 'installments'::text, 'no_business'::text, 'other'::text])))),
    CONSTRAINT crm_state_status_source_check CHECK (((status_source IS NULL) OR (status_source = ANY (ARRAY['agent'::text, 'founder'::text, 'ai'::text, 'system'::text, 'unknown'::text])))),
    CONSTRAINT crm_state_temperature_check CHECK (((temperature IS NULL) OR (temperature = ANY (ARRAY['hot'::text, 'warm'::text, 'cold'::text])))),
    CONSTRAINT crm_state_temperature_source_check CHECK (((temperature_source IS NULL) OR (temperature_source = ANY (ARRAY['ai'::text, 'agent'::text, 'founder'::text])))),
    CONSTRAINT crm_state_until_postponed CHECK (((status_until IS NULL) OR (status = 'postponed'::text)))
);

CREATE TABLE public.crm_next_actions (
    id bigint NOT NULL,
    person_id uuid NOT NULL,
    kind text NOT NULL,
    text text,
    due_at timestamp with time zone NOT NULL,
    state text DEFAULT 'open'::text NOT NULL,
    set_by text NOT NULL,
    event_id bigint,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    closed_at timestamp with time zone,
    closed_by text,
    CONSTRAINT crm_next_actions_closed CHECK (((state = 'open'::text) = (closed_at IS NULL))),
    CONSTRAINT crm_next_actions_closed_by_check CHECK (((closed_by IS NULL) OR (char_length(closed_by) <= 80))),
    CONSTRAINT crm_next_actions_kind_check CHECK ((kind = ANY (ARRAY['reply'::text, 'followup'::text, 'check_payment'::text, 'send_terms'::text, 'call'::text, 'custom'::text]))),
    CONSTRAINT crm_next_actions_set_by_check CHECK (((char_length(set_by) >= 1) AND (char_length(set_by) <= 80))),
    CONSTRAINT crm_next_actions_state_check CHECK ((state = ANY (ARRAY['open'::text, 'done'::text, 'cancelled'::text, 'superseded'::text]))),
    CONSTRAINT crm_next_actions_text_check CHECK (((text IS NULL) OR (char_length(text) <= 300)))
);

CREATE TABLE public.crm_contact_permits (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    person_id uuid NOT NULL,
    key_name text NOT NULL,
    purpose text NOT NULL,
    rule text NOT NULL,
    channel text NOT NULL,
    text_sha256 text,
    parts smallint DEFAULT 1 NOT NULL,
    state text DEFAULT 'reserved'::text NOT NULL,
    note text,
    override_reason text,
    evidence_chat_tg_id bigint,
    evidence_msg_id bigint,
    chat_tg_id bigint,
    msg_ids bigint[] DEFAULT '{}'::bigint[] NOT NULL,
    reserved_event_id bigint,
    source_key text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    sent_at timestamp with time zone,
    finished_at timestamp with time zone,
    confirmed_at timestamp with time zone,
    reconciled_at timestamp with time zone,
    evidence_checked_at timestamp with time zone,
    evidence_found boolean,
    inbound_at timestamp with time zone,
    owner_ref_sha256 text,
    media jsonb,
    overridden_rules text[],
    CONSTRAINT crm_contact_permits_channel_check CHECK ((channel = ANY (ARRAY['founder_dm'::text, 'crm_bot'::text, 'email'::text, 'call'::text, 'other'::text]))),
    CONSTRAINT crm_contact_permits_chat_tg_id_check CHECK (((chat_tg_id IS NULL) OR (chat_tg_id > 0))),
    CONSTRAINT crm_contact_permits_key_name_check CHECK (((char_length(key_name) >= 1) AND (char_length(key_name) <= 80))),
    CONSTRAINT crm_contact_permits_media_check CHECK (((media IS NULL) OR ((jsonb_typeof(media) = 'array'::text) AND (parts = 2) AND (channel = 'founder_dm'::text)))),
    CONSTRAINT crm_contact_permits_msg_ids_check CHECK ((cardinality(msg_ids) <= 3)),
    CONSTRAINT crm_contact_permits_note_check CHECK (((note IS NULL) OR (char_length(note) <= 200))),
    CONSTRAINT crm_contact_permits_override_reason_check CHECK (((override_reason IS NULL) OR (char_length(override_reason) <= 300))),
    CONSTRAINT crm_contact_permits_owner_ref CHECK (((rule = 'client_care'::text) = (owner_ref_sha256 IS NOT NULL))),
    CONSTRAINT crm_contact_permits_owner_ref_sha256_check CHECK (((owner_ref_sha256 IS NULL) OR (owner_ref_sha256 ~ '^[0-9a-f]{64}$'::text))),
    CONSTRAINT crm_contact_permits_parts_check CHECK (((parts >= 1) AND (parts <= 3))),
    CONSTRAINT crm_contact_permits_purpose_check CHECK ((purpose = ANY (ARRAY['reply'::text, 'followup'::text, 'first_touch'::text, 'payment_reminder'::text, 'service'::text, 'client_care'::text]))),
    CONSTRAINT crm_contact_permits_rule_check CHECK ((rule = ANY (ARRAY['reply'::text, 'followup'::text, 'override'::text, 'outbox'::text, 'client_care'::text]))),
    CONSTRAINT crm_contact_permits_sent CHECK (((state <> ALL (ARRAY['sent'::text, 'confirmed'::text])) OR (sent_at IS NOT NULL))),
    CONSTRAINT crm_contact_permits_source_key_check CHECK (((source_key IS NULL) OR (char_length(source_key) <= 100))),
    CONSTRAINT crm_contact_permits_state_check CHECK ((state = ANY (ARRAY['reserved'::text, 'sent'::text, 'failed'::text, 'expired'::text, 'confirmed'::text]))),
    CONSTRAINT crm_contact_permits_text_sha256_check CHECK (((text_sha256 IS NULL) OR (text_sha256 ~ '^[0-9a-f]{64}$'::text)))
);

COMMENT ON COLUMN public.crm_contact_permits.overridden_rules IS 'The rules a soft (crm:founder) reservation overrode, in check order; null = strict';

CREATE TABLE public.crm_policy (
    id smallint DEFAULT 1 NOT NULL,
    timezone text DEFAULT 'Europe/Moscow'::text NOT NULL,
    window_start time without time zone DEFAULT '10:00:00'::time without time zone NOT NULL,
    window_end time without time zone DEFAULT '18:00:00'::time without time zone NOT NULL,
    followup_after_hours integer DEFAULT 24 NOT NULL,
    max_turns_per_silence integer DEFAULT 2 NOT NULL,
    key_followups_per_day integer DEFAULT 30 NOT NULL,
    reserve_minutes integer DEFAULT 10 NOT NULL,
    reconcile_minutes integer DEFAULT 20 NOT NULL,
    duplicate_hours integer DEFAULT 24 NOT NULL,
    followup_cooldown_days integer DEFAULT 7 NOT NULL,
    reconcile_since timestamp with time zone DEFAULT now() NOT NULL,
    outbox_touches boolean DEFAULT false NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    client_care_per_day integer DEFAULT 3 NOT NULL,
    soft_key_persons_per_day integer DEFAULT 60 NOT NULL,
    CONSTRAINT crm_policy_client_care_per_day_check CHECK (((client_care_per_day >= 1) AND (client_care_per_day <= 20))),
    CONSTRAINT crm_policy_duplicate_hours_check CHECK (((duplicate_hours >= 1) AND (duplicate_hours <= 720))),
    CONSTRAINT crm_policy_followup_after_hours_check CHECK (((followup_after_hours >= 1) AND (followup_after_hours <= 720))),
    CONSTRAINT crm_policy_followup_cooldown_days_check CHECK (((followup_cooldown_days >= 1) AND (followup_cooldown_days <= 90))),
    CONSTRAINT crm_policy_id_check CHECK ((id = 1)),
    CONSTRAINT crm_policy_key_followups_per_day_check CHECK (((key_followups_per_day >= 1) AND (key_followups_per_day <= 1000))),
    CONSTRAINT crm_policy_max_turns_per_silence_check CHECK (((max_turns_per_silence >= 1) AND (max_turns_per_silence <= 5))),
    CONSTRAINT crm_policy_reconcile_minutes_check CHECK (((reconcile_minutes >= 1) AND (reconcile_minutes <= 120))),
    CONSTRAINT crm_policy_reserve_minutes_check CHECK (((reserve_minutes >= 1) AND (reserve_minutes <= 60))),
    CONSTRAINT crm_policy_soft_key_persons_per_day_check CHECK (((soft_key_persons_per_day >= 1) AND (soft_key_persons_per_day <= 1000))),
    CONSTRAINT crm_policy_window CHECK ((window_start < window_end))
);

CREATE TABLE public.crm_promises (
    id bigint NOT NULL,
    person_id uuid NOT NULL,
    kind text NOT NULL,
    due_date date,
    amount_minor bigint,
    currency text,
    order_id uuid,
    source text NOT NULL,
    evidence_chat_tg_id bigint,
    evidence_msg_id bigint,
    state text DEFAULT 'open'::text NOT NULL,
    set_by text NOT NULL,
    event_id bigint,
    backfill_key text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    resolved_at timestamp with time zone,
    resolved_by text,
    CONSTRAINT crm_promises_amount_currency CHECK (((amount_minor IS NULL) = (currency IS NULL))),
    CONSTRAINT crm_promises_amount_minor_check CHECK (((amount_minor IS NULL) OR (amount_minor > 0))),
    CONSTRAINT crm_promises_backfill_key_check CHECK (((backfill_key IS NULL) OR (char_length(backfill_key) <= 100))),
    CONSTRAINT crm_promises_currency_check CHECK (((currency IS NULL) OR (currency = ANY (ARRAY['RUB'::text, 'USD'::text, 'EUR'::text])))),
    CONSTRAINT crm_promises_kind_check CHECK ((kind = ANY (ARRAY['pay'::text, 'decide'::text, 'reply'::text]))),
    CONSTRAINT crm_promises_resolved CHECK (((state = 'open'::text) = (resolved_at IS NULL))),
    CONSTRAINT crm_promises_resolved_by_check CHECK (((resolved_by IS NULL) OR (char_length(resolved_by) <= 80))),
    CONSTRAINT crm_promises_set_by_check CHECK (((char_length(set_by) >= 1) AND (char_length(set_by) <= 80))),
    CONSTRAINT crm_promises_source_check CHECK ((source = ANY (ARRAY['agent'::text, 'ai'::text, 'founder'::text]))),
    CONSTRAINT crm_promises_state_check CHECK ((state = ANY (ARRAY['open'::text, 'kept'::text, 'broken'::text, 'cancelled'::text])))
);

CREATE TABLE public.crm_application_tg_binds (
    id bigint NOT NULL,
    application_id uuid NOT NULL,
    tg_id bigint NOT NULL,
    tg_username text,
    outcome text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT crm_application_tg_binds_outcome_check CHECK ((outcome = ANY (ARRAY['bound'::text, 'repeat'::text, 'conflict'::text])))
);

CREATE SEQUENCE public.crm_application_tg_binds_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.crm_application_tg_binds_id_seq OWNED BY public.crm_application_tg_binds.id;

CREATE TABLE public.crm_applications (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    name text NOT NULL,
    email text NOT NULL,
    telegram text,
    role text,
    business text,
    task text,
    experience text,
    consent_at timestamp with time zone NOT NULL,
    utm jsonb DEFAULT '{}'::jsonb NOT NULL,
    referrer text,
    source text DEFAULT 'preorder'::text NOT NULL,
    tg_id bigint,
    tg_username text,
    tg_linked_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    dm_contacted_at timestamp with time zone,
    dm_marked_by text,
    terms_sent_at timestamp with time zone,
    last_dm_at timestamp with time zone,
    ai_note text,
    ai_temp text,
    ai_updated_at timestamp with time zone,
    manual_note text,
    manual_note_at timestamp with time zone,
    manual_note_by bigint,
    last_sender text,
    last_founder_msg_at timestamp with time zone,
    last_lead_msg_at timestamp with time zone,
    founder_msg_read boolean,
    ai_declined boolean,
    followup_kind text,
    followup_touch smallint,
    followup_due_at timestamp with time zone,
    followup_reason text,
    followup_draft text,
    followup_updated_at timestamp with time zone,
    ai_needs_reply boolean,
    ai_pay_later boolean,
    ai_pay_by date,
    ai_invoice_sent boolean,
    ai_invoice_sent_at date,
    lead_status text,
    lead_status_reason text,
    lead_status_note text,
    lead_status_until date,
    lead_status_at timestamp with time zone,
    lead_status_by bigint,
    ai_status_suggest text,
    ai_status_reason text,
    lead_status_source text,
    lead_status_reopened_at timestamp with time zone,
    ai_needs_reply_inbound_at timestamp with time zone,
    ai_needs_reply_inbound_msg_id bigint,
    CONSTRAINT crm_applications_ai_note_len_check CHECK (((ai_note IS NULL) OR (char_length(ai_note) <= 600))),
    CONSTRAINT crm_applications_ai_status_reason_check CHECK (((ai_status_reason IS NULL) OR (ai_status_reason = ANY (ARRAY['price'::text, 'not_now'::text, 'wrong_product'::text, 'installments'::text, 'no_business'::text, 'other'::text])))),
    CONSTRAINT crm_applications_ai_status_suggest_check CHECK (((ai_status_suggest IS NULL) OR (ai_status_suggest = ANY (ARRAY['declined'::text, 'no_response'::text, 'postponed'::text])))),
    CONSTRAINT crm_applications_ai_temp_check CHECK (((ai_temp IS NULL) OR (ai_temp = ANY (ARRAY['hot'::text, 'warm'::text, 'cold'::text])))),
    CONSTRAINT crm_applications_email_check CHECK ((email ~* '^[^@\s]+@[^@\s]+\.[^@\s]+$'::text)),
    CONSTRAINT crm_applications_followup_kind_check CHECK (((followup_kind IS NULL) OR (followup_kind = ANY (ARRAY['reply'::text, 'followup'::text, 'not_written'::text])))),
    CONSTRAINT crm_applications_followup_text_len_check CHECK ((((followup_reason IS NULL) OR (char_length(followup_reason) <= 300)) AND ((followup_draft IS NULL) OR (char_length(followup_draft) <= 600)))),
    CONSTRAINT crm_applications_followup_touch_check CHECK (((followup_touch IS NULL) OR ((followup_touch >= 0) AND (followup_touch <= 4)))),
    CONSTRAINT crm_applications_last_sender_check CHECK (((last_sender IS NULL) OR (last_sender = ANY (ARRAY['founder'::text, 'lead'::text])))),
    CONSTRAINT crm_applications_lead_status_check CHECK (((lead_status IS NULL) OR (lead_status = ANY (ARRAY['declined'::text, 'no_response'::text, 'postponed'::text])))),
    CONSTRAINT crm_applications_lead_status_note_len_check CHECK (((lead_status_note IS NULL) OR (char_length(lead_status_note) <= 300))),
    CONSTRAINT crm_applications_lead_status_open_clean_check CHECK (((lead_status IS NOT NULL) OR ((lead_status_reason IS NULL) AND (lead_status_note IS NULL) AND (lead_status_until IS NULL) AND (lead_status_at IS NULL) AND (lead_status_by IS NULL)))),
    CONSTRAINT crm_applications_lead_status_reason_check CHECK (((lead_status_reason IS NULL) OR (lead_status_reason = ANY (ARRAY['price'::text, 'not_now'::text, 'wrong_product'::text, 'installments'::text, 'no_business'::text, 'other'::text])))),
    CONSTRAINT crm_applications_lead_status_source_check CHECK (((lead_status_source IS NULL) OR (lead_status_source = ANY (ARRAY['founder'::text, 'ai'::text])))),
    CONSTRAINT crm_applications_lead_status_source_open_check CHECK (((lead_status IS NOT NULL) OR (lead_status_source IS NULL))),
    CONSTRAINT crm_applications_lead_status_until_check CHECK (((lead_status_until IS NULL) OR (lead_status = 'postponed'::text))),
    CONSTRAINT crm_applications_manual_note_len_check CHECK (((manual_note IS NULL) OR (char_length(manual_note) <= 2000))),
    CONSTRAINT crm_applications_name_check CHECK (((char_length(name) >= 1) AND (char_length(name) <= 200)))
);

CREATE TABLE public.crm_dm_chat_status (
    tg_id bigint NOT NULL,
    status text NOT NULL,
    covered_through timestamp with time zone,
    checked_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT crm_dm_chat_status_check CHECK (((status = 'covered'::text) OR (covered_through IS NULL))),
    CONSTRAINT crm_dm_chat_status_status_check CHECK ((status = ANY (ARRAY['covered'::text, 'no_dialog'::text]))),
    CONSTRAINT crm_dm_chat_status_tg_id_check CHECK ((tg_id > 0))
);

CREATE TABLE public.crm_dm_messages (
    id bigint NOT NULL,
    chat_tg_id bigint NOT NULL,
    msg_id bigint NOT NULL,
    author text NOT NULL,
    text text DEFAULT ''::text NOT NULL,
    media_kind text,
    sent_at timestamp with time zone NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    forwarded boolean,
    CONSTRAINT crm_dm_messages_author_check CHECK ((author = ANY (ARRAY['lead'::text, 'founder'::text]))),
    CONSTRAINT crm_dm_messages_media_kind_check CHECK ((media_kind = 'media'::text)),
    CONSTRAINT crm_dm_messages_text_check CHECK ((char_length(text) <= 4096))
);

CREATE SEQUENCE public.crm_dm_messages_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

ALTER SEQUENCE public.crm_dm_messages_id_seq OWNED BY public.crm_dm_messages.id;

CREATE TABLE public.crm_gifts (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    tg_id bigint,
    email text,
    tg_username text,
    term_months smallint NOT NULL,
    starts_at timestamp with time zone DEFAULT now() NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    granted_by bigint NOT NULL,
    revoked_at timestamp with time zone,
    revoked_by bigint,
    replaced_by uuid,
    note text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT crm_gifts_email_check CHECK (((email IS NULL) OR ((char_length(email) <= 254) AND (email = lower(email)) AND (POSITION(('@'::text) IN (email)) > 1)))),
    CONSTRAINT crm_gifts_note_check CHECK (((note IS NULL) OR (char_length(note) <= 500))),
    CONSTRAINT crm_gifts_recipient_check CHECK (((tg_id IS NOT NULL) OR (email IS NOT NULL))),
    CONSTRAINT crm_gifts_term_check CHECK ((expires_at > starts_at)),
    CONSTRAINT crm_gifts_term_months_check CHECK ((term_months > 0)),
    CONSTRAINT crm_gifts_tg_id_check CHECK (((tg_id IS NULL) OR (tg_id > 0))),
    CONSTRAINT crm_gifts_tg_username_check CHECK (((tg_username IS NULL) OR (char_length(tg_username) <= 65)))
);

CREATE TABLE public.crm_lead_tags (
    tg_id bigint NOT NULL,
    kind text NOT NULL,
    tag text NOT NULL,
    origin text NOT NULL,
    set_by text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT crm_lead_tags_kind_check CHECK ((kind = ANY (ARRAY['pain'::text, 'source'::text, 'stage'::text, 'status'::text, 'temp'::text, 'custom'::text]))),
    CONSTRAINT crm_lead_tags_origin_check CHECK ((origin = ANY (ARRAY['auto'::text, 'manual'::text]))),
    CONSTRAINT crm_lead_tags_set_by_check CHECK (((char_length(set_by) >= 1) AND (char_length(set_by) <= 64))),
    CONSTRAINT crm_lead_tags_tag_check CHECK ((((char_length(tag) >= 1) AND (char_length(tag) <= 48)) AND (tag = btrim(tag)) AND public.crm_lead_tag_ok(tag))),
    CONSTRAINT crm_lead_tags_tg_id_check CHECK ((tg_id > 0))
);

CREATE TABLE public.crm_order_members (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    order_id uuid NOT NULL,
    application_id uuid,
    name text,
    email text,
    tg_id bigint,
    tg_username text,
    added_by bigint NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    removed_at timestamp with time zone,
    removed_by bigint,
    CONSTRAINT crm_order_members_contact_check CHECK (((email IS NOT NULL) OR (tg_id IS NOT NULL) OR (tg_username IS NOT NULL))),
    CONSTRAINT crm_order_members_email_check CHECK (((email IS NULL) OR ((char_length(email) <= 254) AND (email = lower(email))))),
    CONSTRAINT crm_order_members_name_check CHECK (((name IS NULL) OR (char_length(name) <= 120))),
    CONSTRAINT crm_order_members_tg_username_check CHECK (((tg_username IS NULL) OR ((char_length(tg_username) <= 64) AND (POSITION(('@'::text) IN (tg_username)) = 0))))
);

CREATE TABLE public.crm_bot_users (
    tg_id bigint NOT NULL,
    username text,
    first_seen timestamp with time zone DEFAULT now() NOT NULL,
    last_seen timestamp with time zone DEFAULT now() NOT NULL,
    entered_waitlist_at timestamp with time zone,
    quiz_completed_at timestamp with time zone,
    opted_out boolean DEFAULT false NOT NULL,
    source text,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.crm_notify_outbox (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    event_type text NOT NULL,
    recipient_key text DEFAULT 'founder'::text NOT NULL,
    chat_id bigint,
    parse_mode text DEFAULT 'HTML'::text NOT NULL,
    payload jsonb NOT NULL,
    status text DEFAULT 'pending'::text NOT NULL,
    attempts integer DEFAULT 0 NOT NULL,
    next_attempt_at timestamp with time zone DEFAULT now() NOT NULL,
    claimed_by text,
    claimed_at timestamp with time zone,
    sent_at timestamp with time zone,
    last_error text,
    dedupe_key text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT crm_notify_outbox_status_check CHECK ((status = ANY (ARRAY['pending'::text, 'claimed'::text, 'sent'::text, 'retry'::text, 'dead'::text])))
);

CREATE TABLE public.crm_order_payments (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    order_id uuid NOT NULL,
    kind text DEFAULT 'payment'::text NOT NULL,
    amount_minor bigint NOT NULL,
    currency text DEFAULT 'RUB'::text NOT NULL,
    paid_at timestamp with time zone NOT NULL,
    method text DEFAULT 'invoice'::text NOT NULL,
    note text,
    recorded_by bigint NOT NULL,
    idempotency_key text NOT NULL,
    reverses_payment_id uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT crm_order_payments_currency_check CHECK ((currency = 'RUB'::text)),
    CONSTRAINT crm_order_payments_idempotency_key_check CHECK (((char_length(idempotency_key) >= 8) AND (char_length(idempotency_key) <= 128))),
    CONSTRAINT crm_order_payments_kind_check CHECK ((((kind = 'payment'::text) AND (amount_minor > 0) AND (reverses_payment_id IS NULL)) OR ((kind = 'reversal'::text) AND (amount_minor < 0) AND (reverses_payment_id IS NOT NULL) AND (note IS NOT NULL)))),
    CONSTRAINT crm_order_payments_method_check CHECK ((method = 'invoice'::text)),
    CONSTRAINT crm_order_payments_note_check CHECK (((note IS NULL) OR (char_length(note) <= 500)))
);

CREATE TABLE public.crm_orders (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    public_id text,
    tier text NOT NULL,
    wave text DEFAULT 'regular'::text NOT NULL,
    name text NOT NULL,
    email text NOT NULL,
    phone text DEFAULT ''::text NOT NULL,
    telegram text,
    bind_tg bigint,
    amount_minor integer NOT NULL,
    currency text DEFAULT 'RUB'::text NOT NULL,
    status text DEFAULT 'created'::text NOT NULL,
    provider text,
    provider_invoice_id text,
    provider_transaction_id text,
    client_idempotency_key text NOT NULL,
    access_grant_enabled boolean DEFAULT false NOT NULL,
    access_granted_at timestamp with time zone,
    access_grant_error text,
    member_id uuid,
    utm jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    paid_at timestamp with time zone,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    expected_amount_minor integer,
    expected_currency text,
    bind_username text,
    stream text DEFAULT 'main'::text NOT NULL,
    application_id uuid,
    chosen_method text,
    chosen_method_at timestamp with time zone,
    payer_type text DEFAULT 'person'::text NOT NULL,
    amount_paid_minor bigint DEFAULT 0 NOT NULL,
    invoice_sent_at timestamp with time zone,
    installments jsonb DEFAULT '[]'::jsonb NOT NULL,
    created_by_tg bigint,
    cancelled_at timestamp with time zone,
    cancel_reason text,
    cancelled_by_tg bigint,
    CONSTRAINT crm_orders_amount_minor_check CHECK ((amount_minor > 0)),
    CONSTRAINT crm_orders_amount_paid_minor_check CHECK ((amount_paid_minor >= 0)),
    CONSTRAINT crm_orders_cancel_reason_check CHECK (((cancel_reason IS NULL) OR (char_length(cancel_reason) <= 500))),
    CONSTRAINT crm_orders_currency_check CHECK ((currency = ANY (ARRAY['RUB'::text, 'USD'::text, 'EUR'::text]))),
    CONSTRAINT crm_orders_email_check CHECK ((email ~* '^[^@\s]+@[^@\s]+\.[^@\s]+$'::text)),
    CONSTRAINT crm_orders_expected_amount_minor_check CHECK (((expected_amount_minor IS NULL) OR (expected_amount_minor > 0))),
    CONSTRAINT crm_orders_expected_currency_check CHECK (((expected_currency IS NULL) OR (expected_currency = ANY (ARRAY['RUB'::text, 'USD'::text, 'EUR'::text])))),
    CONSTRAINT crm_orders_installments_check CHECK ((jsonb_typeof(installments) = 'array'::text)),
    CONSTRAINT crm_orders_name_check CHECK (((char_length(name) >= 1) AND (char_length(name) <= 200))),
    CONSTRAINT crm_orders_payer_type_check CHECK ((payer_type = ANY (ARRAY['person'::text, 'company'::text]))),
    CONSTRAINT crm_orders_slugs_check CHECK (((stream ~ '^[a-z0-9_-]{1,40}$'::text) AND (tier ~ '^[a-z0-9_-]{1,40}$'::text) AND (wave ~ '^[a-z0-9_-]{1,40}$'::text) AND ((chosen_method IS NULL) OR (chosen_method ~ '^[a-z0-9_-]{1,40}$'::text)))),
    CONSTRAINT crm_orders_status_check CHECK ((status = ANY (ARRAY['cancelled'::text, 'created'::text, 'failed'::text, 'paid'::text, 'partially_paid'::text, 'payment_pending'::text, 'refunded'::text])))
);

CREATE TABLE public.crm_waitlist (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    name text NOT NULL,
    email text NOT NULL,
    telegram text,
    goals text,
    ai_level text,
    ready_offer boolean,
    source text DEFAULT 'waiting'::text NOT NULL,
    utm jsonb DEFAULT '{}'::jsonb NOT NULL,
    referrer text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    email_lower text GENERATED ALWAYS AS (lower(email)) STORED,
    CONSTRAINT crm_waitlist_email_check CHECK ((email ~* '^[^@\s]+@[^@\s]+\.[^@\s]+$'::text)),
    CONSTRAINT crm_waitlist_name_check CHECK (((char_length(name) >= 1) AND (char_length(name) <= 200)))
);

CREATE TABLE public.crm_acq_touches (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    source_ref text NOT NULL,
    kind text NOT NULL,
    source text NOT NULL,
    tg_id bigint,
    email text,
    phone text,
    tg_username text,
    name text,
    occurred_at timestamp with time zone NOT NULL,
    client_created_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT crm_acq_touches_contact_check CHECK (((tg_id IS NOT NULL) OR (email IS NOT NULL))),
    CONSTRAINT crm_acq_touches_email_check CHECK (((email IS NULL) OR ((char_length(email) >= 3) AND (char_length(email) <= 254)))),
    CONSTRAINT crm_acq_touches_kind_check CHECK ((kind = ANY (ARRAY['bot_start'::text, 'gift_claim'::text, 'order_bind'::text, 'form_signup'::text]))),
    CONSTRAINT crm_acq_touches_name_check CHECK (((name IS NULL) OR ((char_length(name) >= 1) AND (char_length(name) <= 128)))),
    CONSTRAINT crm_acq_touches_phone_check CHECK (((phone IS NULL) OR ((char_length(phone) >= 5) AND (char_length(phone) <= 32)))),
    CONSTRAINT crm_acq_touches_source_check CHECK ((source ~ '^[a-z0-9][a-z0-9_.-]{0,47}$'::text)),
    CONSTRAINT crm_acq_touches_source_ref_check CHECK (((char_length(source_ref) >= 1) AND (char_length(source_ref) <= 128))),
    CONSTRAINT crm_acq_touches_tg_id_check CHECK (((tg_id IS NULL) OR (tg_id > 0))),
    CONSTRAINT crm_acq_touches_tg_username_check CHECK (((tg_username IS NULL) OR (tg_username ~ '^[A-Za-z0-9_]{3,32}$'::text)))
);

CREATE TABLE public.crm_accompaniment_chats (
    id bigint NOT NULL,
    person_id uuid NOT NULL,
    chat_id bigint NOT NULL,
    title text,
    role text NOT NULL,
    status text DEFAULT 'active'::text NOT NULL,
    linked_by text NOT NULL,
    linked_at timestamp with time zone DEFAULT now() NOT NULL,
    removed_by text,
    removed_at timestamp with time zone,
    event_id bigint,
    CONSTRAINT crm_accompaniment_chats_linked_by_check CHECK (((char_length(linked_by) >= 1) AND (char_length(linked_by) <= 80))),
    CONSTRAINT crm_accompaniment_chats_removed CHECK (((status = 'active'::text) = (removed_at IS NULL))),
    CONSTRAINT crm_accompaniment_chats_removed_by_check CHECK (((removed_by IS NULL) OR (char_length(removed_by) <= 80))),
    CONSTRAINT crm_accompaniment_chats_role_check CHECK ((role = ANY (ARRAY['owner'::text, 'member'::text]))),
    CONSTRAINT crm_accompaniment_chats_status_check CHECK ((status = ANY (ARRAY['active'::text, 'removed'::text]))),
    CONSTRAINT crm_accompaniment_chats_supergroup CHECK ((chat_id < '-1000000000000'::bigint)),
    CONSTRAINT crm_accompaniment_chats_title_check CHECK (((title IS NULL) OR (char_length(title) <= 200)))
);

ALTER TABLE public.crm_accompaniment_chats ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.crm_accompaniment_chats_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

ALTER TABLE public.crm_agent_assignments ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.crm_agent_assignments_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

ALTER TABLE public.crm_agent_log ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.crm_agent_log_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

ALTER TABLE public.crm_agents ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.crm_agents_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

ALTER TABLE public.crm_api_keys ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.crm_api_keys_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.crm_application_status_provenance (
    application_id uuid NOT NULL,
    origin text NOT NULL,
    write_version bigint DEFAULT 1 NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT crm_application_status_provenance_origin_check CHECK ((origin = ANY (ARRAY['rpc'::text, 'external'::text])))
);

CREATE TABLE public.crm_audit (
    id bigint NOT NULL,
    at timestamp with time zone DEFAULT now() NOT NULL,
    key_name text,
    method text NOT NULL,
    route text NOT NULL,
    person_id uuid,
    status integer NOT NULL,
    error_code text,
    request_id text,
    latency_ms integer,
    agent_id bigint,
    skill_version text,
    CONSTRAINT crm_audit_error_code_check CHECK (((error_code IS NULL) OR (char_length(error_code) <= 64))),
    CONSTRAINT crm_audit_key_name_check CHECK (((key_name IS NULL) OR (char_length(key_name) <= 80))),
    CONSTRAINT crm_audit_method_check CHECK ((char_length(method) <= 10)),
    CONSTRAINT crm_audit_request_id_check CHECK (((request_id IS NULL) OR (char_length(request_id) <= 64))),
    CONSTRAINT crm_audit_route_check CHECK ((char_length(route) <= 120))
);

ALTER TABLE public.crm_audit ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.crm_audit_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.crm_dnc (
    id bigint NOT NULL,
    person_id uuid NOT NULL,
    channel text NOT NULL,
    reason text,
    set_by text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    lifted_at timestamp with time zone,
    lifted_by text,
    CONSTRAINT crm_dnc_channel_check CHECK ((channel = ANY (ARRAY['all'::text, 'founder_dm'::text, 'crm_bot'::text, 'email'::text, 'call'::text, 'other'::text]))),
    CONSTRAINT crm_dnc_lifted_by_check CHECK (((lifted_by IS NULL) OR (char_length(lifted_by) <= 80))),
    CONSTRAINT crm_dnc_reason_check CHECK (((reason IS NULL) OR (char_length(reason) <= 300))),
    CONSTRAINT crm_dnc_set_by_check CHECK (((char_length(set_by) >= 1) AND (char_length(set_by) <= 80)))
);

ALTER TABLE public.crm_dnc ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.crm_dnc_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.crm_events (
    id bigint NOT NULL,
    person_id uuid NOT NULL,
    kind text NOT NULL,
    actor text NOT NULL,
    actor_kind text NOT NULL,
    body text,
    payload jsonb DEFAULT '{}'::jsonb NOT NULL,
    channel text,
    text_sha256 text,
    ref_chat_tg_id bigint,
    ref_msg_id bigint,
    idempotency_key text,
    request_id text,
    source_key text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    agent_id bigint,
    skill_version text,
    CONSTRAINT crm_events_actor_check CHECK (((char_length(actor) >= 1) AND (char_length(actor) <= 80))),
    CONSTRAINT crm_events_actor_kind_check CHECK ((actor_kind = ANY (ARRAY['agent'::text, 'founder'::text, 'ai'::text, 'system'::text]))),
    CONSTRAINT crm_events_body_check CHECK (((body IS NULL) OR (char_length(body) <= 2000))),
    CONSTRAINT crm_events_body_is_note CHECK (((body IS NULL) OR (kind = 'note_added'::text))),
    CONSTRAINT crm_events_channel_check CHECK (((channel IS NULL) OR (char_length(channel) <= 32))),
    CONSTRAINT crm_events_idempotency_key_check CHECK (((idempotency_key IS NULL) OR (char_length(idempotency_key) <= 100))),
    CONSTRAINT crm_events_kind_check CHECK ((kind = ANY (ARRAY['status_changed'::text, 'note_added'::text, 'tag_added'::text, 'tag_removed'::text, 'next_action_set'::text, 'next_action_done'::text, 'promise_added'::text, 'promise_resolved'::text, 'contact_reserved'::text, 'contact_sent'::text, 'contact_failed'::text, 'contact_confirmed'::text, 'contact_inbound'::text, 'temperature_set'::text, 'backfilled'::text, 'primary_contact_set'::text, 'unlogged_outbound'::text, 'evidence_mismatch'::text, 'payment_link_issued'::text, 'payment_received'::text, 'payment_adjusted'::text, 'promise_moved'::text, 'accompaniment_chat_set'::text, 'accompaniment_chat_removed'::text]))),
    CONSTRAINT crm_events_request_id_check CHECK (((request_id IS NULL) OR (char_length(request_id) <= 64))),
    CONSTRAINT crm_events_source_key_check CHECK (((source_key IS NULL) OR (char_length(source_key) <= 200))),
    CONSTRAINT crm_events_text_sha256_check CHECK (((text_sha256 IS NULL) OR (text_sha256 ~ '^[0-9a-f]{64}$'::text)))
);

ALTER TABLE public.crm_events ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.crm_events_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.crm_idempotency (
    key_name text NOT NULL,
    idem_key text NOT NULL,
    route text NOT NULL,
    body_sha256 text NOT NULL,
    response jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT crm_idempotency_body_sha256_check CHECK ((body_sha256 ~ '^[0-9a-f]{64}$'::text)),
    CONSTRAINT crm_idempotency_idem_key_check CHECK (((char_length(idem_key) >= 1) AND (char_length(idem_key) <= 100))),
    CONSTRAINT crm_idempotency_key_name_check CHECK (((char_length(key_name) >= 1) AND (char_length(key_name) <= 80))),
    CONSTRAINT crm_idempotency_route_check CHECK ((char_length(route) <= 80))
);

ALTER TABLE public.crm_next_actions ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.crm_next_actions_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

ALTER TABLE public.crm_promises ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.crm_promises_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.crm_reply_verdicts (
    id bigint NOT NULL,
    tg_id bigint NOT NULL,
    inbound_msg_id bigint,
    inbound_at timestamp with time zone,
    needs_reply boolean NOT NULL,
    noted_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT crm_reply_verdicts_bound CHECK (((inbound_msg_id IS NOT NULL) OR (inbound_at IS NOT NULL))),
    CONSTRAINT crm_reply_verdicts_inbound_msg_id_check CHECK (((inbound_msg_id IS NULL) OR (inbound_msg_id > 0))),
    CONSTRAINT crm_reply_verdicts_tg_id_check CHECK ((tg_id > 0))
);

ALTER TABLE public.crm_reply_verdicts ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.crm_reply_verdicts_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.crm_unlogged (
    id bigint NOT NULL,
    person_id uuid NOT NULL,
    chat_tg_id bigint NOT NULL,
    msg_id bigint NOT NULL,
    sent_at timestamp with time zone NOT NULL,
    text_sha256 text,
    event_id bigint,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    resolved_at timestamp with time zone,
    resolved_by uuid,
    origin text DEFAULT 'unknown'::text NOT NULL,
    origin_set_at timestamp with time zone,
    origin_set_by text,
    CONSTRAINT crm_unlogged_origin_check CHECK (((origin = ANY (ARRAY['unknown'::text, 'owner'::text, 'permit'::text])) AND ((origin_set_by IS NULL) OR (char_length(origin_set_by) <= 80)))),
    CONSTRAINT crm_unlogged_text_sha256_check CHECK (((text_sha256 IS NULL) OR (text_sha256 ~ '^[0-9a-f]{64}$'::text)))
);

ALTER TABLE public.crm_unlogged ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.crm_unlogged_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.crm_identity_conflict_claimants (
    conflict_id bigint NOT NULL,
    person_id uuid NOT NULL,
    first_seen_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.crm_identity_conflicts (
    id bigint NOT NULL,
    kind text NOT NULL,
    value text NOT NULL,
    reason text NOT NULL,
    status text DEFAULT 'open'::text NOT NULL,
    resolved_by text,
    resolved_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT crm_identity_conflicts_kind_check CHECK ((kind = ANY (ARRAY['tg_id'::text, 'email'::text]))),
    CONSTRAINT crm_identity_conflicts_reason_check CHECK ((reason = ANY (ARRAY['shared_email'::text, 'tg_on_two_people'::text, 'email_candidate'::text, 'typo_candidate'::text]))),
    CONSTRAINT crm_identity_conflicts_status_check CHECK ((status = ANY (ARRAY['open'::text, 'merged'::text, 'kept_apart'::text, 'dismissed'::text]))),
    CONSTRAINT crm_identity_conflicts_value_check CHECK (((char_length(value) >= 1) AND (char_length(value) <= 254)))
);

ALTER TABLE public.crm_identity_conflicts ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.crm_identity_conflicts_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.crm_linker_config (
    id boolean DEFAULT true NOT NULL,
    enabled boolean DEFAULT false NOT NULL,
    auto_merge_form_email boolean DEFAULT false NOT NULL,
    CONSTRAINT crm_linker_config_id_check CHECK (id),
    CONSTRAINT crm_linker_config_no_auto_merge CHECK ((NOT auto_merge_form_email))
);

CREATE TABLE public.crm_linker_state (
    id boolean DEFAULT true NOT NULL,
    watermark timestamp with time zone,
    last_full_at timestamp with time zone,
    last_run_at timestamp with time zone,
    last_counts jsonb DEFAULT '{}'::jsonb NOT NULL,
    CONSTRAINT crm_linker_state_id_check CHECK (id)
);

CREATE TABLE public.crm_people (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    merged_into uuid,
    version bigint DEFAULT 1 NOT NULL,
    display_name text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT crm_people_display_name_check CHECK (((display_name IS NULL) OR (char_length(display_name) <= 200))),
    CONSTRAINT crm_people_not_self CHECK (((merged_into IS NULL) OR (merged_into <> id)))
);

CREATE TABLE public.crm_person_identities (
    id bigint NOT NULL,
    source_table text NOT NULL,
    source_id text NOT NULL,
    source_col text NOT NULL,
    kind text NOT NULL,
    value text NOT NULL,
    assurance text NOT NULL,
    evidence text NOT NULL,
    first_seen_at timestamp with time zone DEFAULT now() NOT NULL,
    last_seen_at timestamp with time zone DEFAULT now() NOT NULL,
    retracted_at timestamp with time zone,
    CONSTRAINT crm_person_identities_assurance_check CHECK ((assurance = ANY (ARRAY['verified'::text, 'own'::text, 'founder'::text, 'payer'::text, 'weak'::text]))),
    CONSTRAINT crm_person_identities_evidence_check CHECK ((char_length(evidence) <= 40)),
    CONSTRAINT crm_person_identities_kind_check CHECK ((kind = ANY (ARRAY['tg_id'::text, 'email'::text, 'tg_username'::text, 'phone_last4'::text]))),
    CONSTRAINT crm_person_identities_source_col_check CHECK ((char_length(source_col) <= 40)),
    CONSTRAINT crm_person_identities_source_id_check CHECK (((char_length(source_id) >= 1) AND (char_length(source_id) <= 64))),
    CONSTRAINT crm_person_identities_source_table_check CHECK ((char_length(source_table) <= 64)),
    CONSTRAINT crm_person_identities_value_check CHECK (((char_length(value) >= 1) AND (char_length(value) <= 254)))
);

ALTER TABLE public.crm_person_identities ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.crm_person_identities_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.crm_person_link_events (
    id bigint NOT NULL,
    source_table text NOT NULL,
    source_id text NOT NULL,
    old_person uuid,
    new_person uuid,
    old_fp text,
    new_fp text,
    reason text NOT NULL,
    actor text NOT NULL,
    at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT crm_person_link_events_actor_check CHECK ((char_length(actor) <= 80)),
    CONSTRAINT crm_person_link_events_reason_check CHECK ((reason = ANY (ARRAY['new'::text, 'relinked'::text, 'refreshed'::text, 'source_gone'::text, 'merge'::text, 'unmerge'::text, 'pin'::text, 'unpin'::text])))
);

ALTER TABLE public.crm_person_link_events ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.crm_person_link_events_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.crm_person_links (
    source_table text NOT NULL,
    source_id text NOT NULL,
    person_id uuid NOT NULL,
    rule text NOT NULL,
    evidence jsonb DEFAULT '{}'::jsonb NOT NULL,
    source_fp text NOT NULL,
    pinned boolean DEFAULT false NOT NULL,
    linker_ver smallint NOT NULL,
    linked_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT crm_person_links_rule_check CHECK ((rule = ANY (ARRAY['pinned'::text, 'row_tg'::text, 'via_application'::text, 'email_owner'::text, 'email_person'::text, 'row_only'::text]))),
    CONSTRAINT crm_person_links_source_id_check CHECK (((char_length(source_id) >= 1) AND (char_length(source_id) <= 64))),
    CONSTRAINT crm_person_links_source_table_check CHECK ((char_length(source_table) <= 64))
);

CREATE TABLE public.crm_person_merges (
    id bigint NOT NULL,
    winner_id uuid NOT NULL,
    loser_id uuid NOT NULL,
    status text DEFAULT 'merged'::text NOT NULL,
    before_winner jsonb NOT NULL,
    before_loser jsonb NOT NULL,
    changes jsonb NOT NULL,
    conflict_id bigint,
    reason text,
    actor text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    undone_at timestamp with time zone,
    undone_by text,
    undo_result jsonb,
    CONSTRAINT crm_person_merges_actor_check CHECK (((char_length(actor) >= 1) AND (char_length(actor) <= 80))),
    CONSTRAINT crm_person_merges_reason_check CHECK (((reason IS NULL) OR (char_length(reason) <= 300))),
    CONSTRAINT crm_person_merges_status_check CHECK ((status = ANY (ARRAY['merged'::text, 'undone'::text]))),
    CONSTRAINT crm_person_merges_two_people CHECK ((winner_id <> loser_id)),
    CONSTRAINT crm_person_merges_undone_by_check CHECK (((undone_by IS NULL) OR (char_length(undone_by) <= 80)))
);

ALTER TABLE public.crm_person_merges ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.crm_person_merges_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.crm_person_owners (
    kind text NOT NULL,
    value text NOT NULL,
    person_id uuid NOT NULL,
    basis text NOT NULL,
    since timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT crm_person_owners_basis_check CHECK ((basis = ANY (ARRAY['verified_tg'::text, 'founder_tg'::text, 'verified_email'::text, 'manual'::text]))),
    CONSTRAINT crm_person_owners_basis_kind CHECK ((((kind = 'tg_id'::text) AND (basis = ANY (ARRAY['verified_tg'::text, 'founder_tg'::text, 'manual'::text]))) OR ((kind = 'email'::text) AND (basis = ANY (ARRAY['verified_email'::text, 'manual'::text]))))),
    CONSTRAINT crm_person_owners_kind_check CHECK ((kind = ANY (ARRAY['tg_id'::text, 'email'::text]))),
    CONSTRAINT crm_person_owners_value_check CHECK (((char_length(value) >= 1) AND (char_length(value) <= 254)))
);

CREATE TABLE public.crm_person_pair_decisions (
    person_a uuid NOT NULL,
    person_b uuid NOT NULL,
    decision text NOT NULL,
    conflict_id bigint,
    decided_by text NOT NULL,
    decided_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT crm_person_pair_decisions_decided_by_check CHECK (((char_length(decided_by) >= 1) AND (char_length(decided_by) <= 80))),
    CONSTRAINT crm_person_pair_decisions_decision_check CHECK ((decision = ANY (ARRAY['kept_apart'::text, 'dismissed'::text]))),
    CONSTRAINT crm_person_pair_decisions_ordered CHECK ((person_a < person_b))
);

CREATE TABLE public.crm_person_resolve_errors (
    id bigint NOT NULL,
    source_table text NOT NULL,
    source_id text NOT NULL,
    stage text NOT NULL,
    sqlstate text NOT NULL,
    message text NOT NULL,
    attempts integer DEFAULT 1 NOT NULL,
    first_at timestamp with time zone DEFAULT now() NOT NULL,
    last_at timestamp with time zone DEFAULT now() NOT NULL,
    resolved_at timestamp with time zone,
    CONSTRAINT crm_person_resolve_errors_message_check CHECK ((char_length(message) <= 300)),
    CONSTRAINT crm_person_resolve_errors_stage_check CHECK ((stage = ANY (ARRAY['link'::text, 'conflict'::text, 'gone'::text, 'owner'::text])))
);

ALTER TABLE public.crm_person_resolve_errors ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.crm_person_resolve_errors_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.crm_person_tag_sources (
    source_key text NOT NULL,
    person_id uuid,
    tg_id bigint,
    kind text NOT NULL,
    tag text NOT NULL,
    origin text NOT NULL,
    set_by text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT crm_person_tag_sources_key_check CHECK ((((tg_id IS NOT NULL) AND (person_id IS NULL) AND (source_key = ('tg:'::text || (tg_id)::text))) OR ((person_id IS NOT NULL) AND (tg_id IS NULL) AND (source_key = ('person:'::text || (person_id)::text))))),
    CONSTRAINT crm_person_tag_sources_kind_check CHECK ((kind = ANY (ARRAY['pain'::text, 'source'::text, 'stage'::text, 'status'::text, 'temp'::text, 'custom'::text]))),
    CONSTRAINT crm_person_tag_sources_origin_check CHECK ((origin = ANY (ARRAY['auto'::text, 'manual'::text]))),
    CONSTRAINT crm_person_tag_sources_set_by_check CHECK (((char_length(set_by) >= 1) AND (char_length(set_by) <= 64))),
    CONSTRAINT crm_person_tag_sources_source_key_check CHECK ((char_length(source_key) <= 64)),
    CONSTRAINT crm_person_tag_sources_tag_check CHECK (((tg_id IS NOT NULL) OR (((char_length(tag) >= 1) AND (char_length(tag) <= 48)) AND (tag = btrim(tag)) AND public.crm_lead_tag_ok(tag)))),
    CONSTRAINT crm_person_tag_sources_tg_id_check CHECK (((tg_id IS NULL) OR (tg_id > 0)))
);

CREATE TABLE public.crm_registrations (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    event text NOT NULL,
    source text DEFAULT 'web'::text NOT NULL,
    name text,
    email text,
    phone text,
    telegram text,
    role text,
    business text,
    task text,
    experience text,
    referrer text,
    utm jsonb DEFAULT '{}'::jsonb NOT NULL,
    consent_at timestamp with time zone,
    marketing_consent boolean DEFAULT false NOT NULL,
    marketing_consent_at timestamp with time zone,
    client_key text,
    bot_token text DEFAULT replace((gen_random_uuid())::text, '-'::text, ''::text) NOT NULL,
    tg_id bigint,
    tg_username text,
    tg_linked_at timestamp with time zone,
    answers jsonb DEFAULT '{}'::jsonb NOT NULL,
    answers_completed_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    dm_contacted_at timestamp with time zone,
    CONSTRAINT crm_registrations_answers_check CHECK (((jsonb_typeof(answers) = 'object'::text) AND (pg_column_size(answers) <= 32768))),
    CONSTRAINT crm_registrations_bot_token_check CHECK ((bot_token ~ '^[0-9a-f]{32}$'::text)),
    CONSTRAINT crm_registrations_business_check CHECK (((business IS NULL) OR (char_length(business) <= 250))),
    CONSTRAINT crm_registrations_client_key_check CHECK (((client_key IS NULL) OR (char_length(client_key) <= 128))),
    CONSTRAINT crm_registrations_email_check CHECK (((email IS NULL) OR (email ~* '^[^@\s]+@[^@\s]+\.[^@\s]+$'::text))),
    CONSTRAINT crm_registrations_event_check CHECK ((event ~ '^[a-z0-9-]{1,40}$'::text)),
    CONSTRAINT crm_registrations_experience_check CHECK (((experience IS NULL) OR (char_length(experience) <= 250))),
    CONSTRAINT crm_registrations_name_check CHECK (((name IS NULL) OR ((char_length(name) >= 1) AND (char_length(name) <= 200)))),
    CONSTRAINT crm_registrations_phone_check CHECK (((phone IS NULL) OR ((char_length(phone) >= 5) AND (char_length(phone) <= 32)))),
    CONSTRAINT crm_registrations_referrer_check CHECK (((referrer IS NULL) OR (char_length(referrer) <= 500))),
    CONSTRAINT crm_registrations_role_check CHECK (((role IS NULL) OR (char_length(role) <= 250))),
    CONSTRAINT crm_registrations_source_check CHECK ((source = ANY (ARRAY['web'::text, 'tg'::text]))),
    CONSTRAINT crm_registrations_source_shape CHECK ((((source = 'web'::text) AND (email IS NOT NULL) AND (consent_at IS NOT NULL)) OR ((source = 'tg'::text) AND (email IS NULL) AND (tg_id IS NOT NULL)))),
    CONSTRAINT crm_registrations_task_check CHECK (((task IS NULL) OR (char_length(task) <= 2000))),
    CONSTRAINT crm_registrations_telegram_check CHECK (((telegram IS NULL) OR (char_length(telegram) <= 40))),
    CONSTRAINT crm_registrations_tg_username_check CHECK (((tg_username IS NULL) OR (char_length(tg_username) <= 64)))
);

COMMENT ON COLUMN public.crm_registrations.dm_contacted_at IS 'First message of the registrant to the founder''s DM after created_at (DM watcher, fact only)';

ALTER TABLE ONLY public.crm_application_tg_binds ALTER COLUMN id SET DEFAULT nextval('public.crm_application_tg_binds_id_seq'::regclass);

ALTER TABLE ONLY public.crm_dm_messages ALTER COLUMN id SET DEFAULT nextval('public.crm_dm_messages_id_seq'::regclass);

ALTER TABLE ONLY public.crm_application_tg_binds
    ADD CONSTRAINT crm_application_tg_binds_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.crm_applications
    ADD CONSTRAINT crm_applications_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.crm_dm_chat_status
    ADD CONSTRAINT crm_dm_chat_status_pkey PRIMARY KEY (tg_id);

ALTER TABLE ONLY public.crm_dm_messages
    ADD CONSTRAINT crm_dm_messages_chat_tg_id_msg_id_key UNIQUE (chat_tg_id, msg_id);

ALTER TABLE ONLY public.crm_dm_messages
    ADD CONSTRAINT crm_dm_messages_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.crm_gifts
    ADD CONSTRAINT crm_gifts_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.crm_lead_tags
    ADD CONSTRAINT crm_lead_tags_pkey PRIMARY KEY (tg_id, kind, tag);

ALTER TABLE ONLY public.crm_order_members
    ADD CONSTRAINT crm_order_members_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.crm_bot_users
    ADD CONSTRAINT crm_bot_users_pkey PRIMARY KEY (tg_id);

ALTER TABLE ONLY public.crm_notify_outbox
    ADD CONSTRAINT crm_notify_outbox_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.crm_order_payments
    ADD CONSTRAINT crm_order_payments_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.crm_orders
    ADD CONSTRAINT crm_orders_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.crm_orders
    ADD CONSTRAINT crm_orders_public_id_key UNIQUE (public_id);

ALTER TABLE ONLY public.crm_waitlist
    ADD CONSTRAINT crm_waitlist_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.crm_acq_touches
    ADD CONSTRAINT crm_acq_touches_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.crm_acq_touches
    ADD CONSTRAINT crm_acq_touches_source_ref_key UNIQUE (source_ref);

ALTER TABLE ONLY public.crm_accompaniment_chats
    ADD CONSTRAINT crm_accompaniment_chats_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.crm_agent_assignments
    ADD CONSTRAINT crm_agent_assignments_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.crm_agent_log
    ADD CONSTRAINT crm_agent_log_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.crm_agents
    ADD CONSTRAINT crm_agents_name_key UNIQUE (name);

ALTER TABLE ONLY public.crm_agents
    ADD CONSTRAINT crm_agents_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.crm_api_keys
    ADD CONSTRAINT crm_api_keys_key_sha256_key UNIQUE (key_sha256);

ALTER TABLE ONLY public.crm_api_keys
    ADD CONSTRAINT crm_api_keys_name_key UNIQUE (name);

ALTER TABLE ONLY public.crm_api_keys
    ADD CONSTRAINT crm_api_keys_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.crm_application_status_provenance
    ADD CONSTRAINT crm_application_status_provenance_pkey PRIMARY KEY (application_id);

ALTER TABLE ONLY public.crm_audit
    ADD CONSTRAINT crm_audit_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.crm_contact_permits
    ADD CONSTRAINT crm_contact_permits_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.crm_contact_permits
    ADD CONSTRAINT crm_contact_permits_reserved_event_id_key UNIQUE (reserved_event_id);

ALTER TABLE ONLY public.crm_contact_permits
    ADD CONSTRAINT crm_contact_permits_source_key_key UNIQUE (source_key);

ALTER TABLE ONLY public.crm_dnc
    ADD CONSTRAINT crm_dnc_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.crm_events
    ADD CONSTRAINT crm_events_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.crm_events
    ADD CONSTRAINT crm_events_source_key_key UNIQUE (source_key);

ALTER TABLE ONLY public.crm_idempotency
    ADD CONSTRAINT crm_idempotency_pkey PRIMARY KEY (key_name, idem_key);

ALTER TABLE ONLY public.crm_next_actions
    ADD CONSTRAINT crm_next_actions_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.crm_policy
    ADD CONSTRAINT crm_policy_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.crm_promises
    ADD CONSTRAINT crm_promises_backfill_key_key UNIQUE (backfill_key);

ALTER TABLE ONLY public.crm_promises
    ADD CONSTRAINT crm_promises_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.crm_reply_verdicts
    ADD CONSTRAINT crm_reply_verdicts_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.crm_state
    ADD CONSTRAINT crm_state_pkey PRIMARY KEY (person_id);

ALTER TABLE ONLY public.crm_unlogged
    ADD CONSTRAINT crm_unlogged_chat_tg_id_msg_id_key UNIQUE (chat_tg_id, msg_id);

ALTER TABLE ONLY public.crm_unlogged
    ADD CONSTRAINT crm_unlogged_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.crm_identity_conflict_claimants
    ADD CONSTRAINT crm_identity_conflict_claimants_pkey PRIMARY KEY (conflict_id, person_id);

ALTER TABLE ONLY public.crm_identity_conflicts
    ADD CONSTRAINT crm_identity_conflicts_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.crm_linker_config
    ADD CONSTRAINT crm_linker_config_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.crm_linker_state
    ADD CONSTRAINT crm_linker_state_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.crm_people
    ADD CONSTRAINT crm_people_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.crm_person_identities
    ADD CONSTRAINT crm_person_identities_key UNIQUE (source_table, source_id, source_col, kind, value);

ALTER TABLE ONLY public.crm_person_identities
    ADD CONSTRAINT crm_person_identities_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.crm_person_link_events
    ADD CONSTRAINT crm_person_link_events_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.crm_person_links
    ADD CONSTRAINT crm_person_links_pkey PRIMARY KEY (source_table, source_id);

ALTER TABLE ONLY public.crm_person_merges
    ADD CONSTRAINT crm_person_merges_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.crm_person_owners
    ADD CONSTRAINT crm_person_owners_pkey PRIMARY KEY (kind, value);

ALTER TABLE ONLY public.crm_person_pair_decisions
    ADD CONSTRAINT crm_person_pair_decisions_pkey PRIMARY KEY (person_a, person_b);

ALTER TABLE ONLY public.crm_person_resolve_errors
    ADD CONSTRAINT crm_person_resolve_errors_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.crm_person_tag_sources
    ADD CONSTRAINT crm_person_tag_sources_pkey PRIMARY KEY (source_key, kind, tag);

ALTER TABLE ONLY public.crm_registrations
    ADD CONSTRAINT crm_registrations_pkey PRIMARY KEY (id);

CREATE INDEX idx_crm_application_tg_binds_app_created ON public.crm_application_tg_binds USING btree (application_id, created_at);

CREATE INDEX idx_crm_applications_created_at ON public.crm_applications USING btree (created_at DESC);

CREATE INDEX idx_crm_applications_email_lower ON public.crm_applications USING btree (lower(email));

CREATE INDEX idx_crm_applications_tg_id ON public.crm_applications USING btree (tg_id);

CREATE INDEX idx_crm_dm_messages_chat_sent ON public.crm_dm_messages USING btree (chat_tg_id, sent_at DESC);

CREATE INDEX idx_crm_gifts_email ON public.crm_gifts USING btree (email) WHERE ((revoked_at IS NULL) AND (email IS NOT NULL));

CREATE INDEX idx_crm_gifts_expires ON public.crm_gifts USING btree (expires_at) WHERE (revoked_at IS NULL);

CREATE INDEX idx_crm_gifts_tg ON public.crm_gifts USING btree (tg_id) WHERE ((revoked_at IS NULL) AND (tg_id IS NOT NULL));

CREATE INDEX idx_crm_lead_tags_tag ON public.crm_lead_tags USING btree (tag);

CREATE INDEX idx_crm_order_members_application ON public.crm_order_members USING btree (application_id) WHERE (removed_at IS NULL);

CREATE INDEX idx_crm_order_members_email ON public.crm_order_members USING btree (email) WHERE (removed_at IS NULL);

CREATE INDEX idx_crm_order_members_order ON public.crm_order_members USING btree (order_id) WHERE (removed_at IS NULL);

CREATE INDEX idx_crm_bot_users_active ON public.crm_bot_users USING btree (tg_id) WHERE (opted_out = false);

CREATE INDEX idx_crm_bot_users_quiz ON public.crm_bot_users USING btree (quiz_completed_at) WHERE ((quiz_completed_at IS NOT NULL) AND (opted_out = false));

CREATE INDEX idx_crm_bot_users_waitlist ON public.crm_bot_users USING btree (entered_waitlist_at) WHERE ((entered_waitlist_at IS NOT NULL) AND (opted_out = false));

CREATE INDEX idx_crm_order_payments_order ON public.crm_order_payments USING btree (order_id, paid_at);

CREATE INDEX idx_crm_orders_application ON public.crm_orders USING btree (application_id) WHERE (application_id IS NOT NULL);

CREATE INDEX idx_crm_orders_bind_tg ON public.crm_orders USING btree (bind_tg) WHERE (bind_tg IS NOT NULL);

CREATE INDEX idx_crm_orders_created ON public.crm_orders USING btree (created_at DESC);

CREATE INDEX idx_crm_orders_email ON public.crm_orders USING btree (lower(email));

CREATE INDEX idx_crm_orders_manual_invoice ON public.crm_orders USING btree (status) WHERE (provider = 'invoice_manual'::text);

CREATE INDEX idx_crm_orders_status ON public.crm_orders USING btree (status);

CREATE INDEX idx_crm_orders_stream_tier_status ON public.crm_orders USING btree (stream, tier, status);

CREATE INDEX idx_crm_outbox_drain ON public.crm_notify_outbox USING btree (status, next_attempt_at) WHERE (status = ANY (ARRAY['pending'::text, 'retry'::text]));

CREATE INDEX idx_crm_waitlist_created_at ON public.crm_waitlist USING btree (created_at DESC);

CREATE INDEX idx_crm_acq_touches_occurred ON public.crm_acq_touches USING btree (occurred_at);

CREATE INDEX idx_crm_acq_touches_tg ON public.crm_acq_touches USING btree (tg_id) WHERE (tg_id IS NOT NULL);

CREATE INDEX idx_crm_accompaniment_chat ON public.crm_accompaniment_chats USING btree (chat_id);

CREATE INDEX idx_crm_agent_log_agent ON public.crm_agent_log USING btree (agent_id, id DESC);

CREATE INDEX idx_crm_api_keys_agent ON public.crm_api_keys USING btree (agent_id);

CREATE INDEX idx_crm_audit_at ON public.crm_audit USING btree (at);

CREATE INDEX idx_crm_contact_permits_key ON public.crm_contact_permits USING btree (key_name, created_at DESC);

CREATE INDEX idx_crm_contact_permits_owner_ref ON public.crm_contact_permits USING btree (owner_ref_sha256) WHERE (owner_ref_sha256 IS NOT NULL);

CREATE INDEX idx_crm_contact_permits_person ON public.crm_contact_permits USING btree (person_id, created_at DESC);

CREATE INDEX idx_crm_contact_permits_sha ON public.crm_contact_permits USING btree (text_sha256) WHERE (text_sha256 IS NOT NULL);

CREATE INDEX idx_crm_events_kind_at ON public.crm_events USING btree (kind, created_at);

CREATE INDEX idx_crm_events_person ON public.crm_events USING btree (person_id, id DESC);

CREATE INDEX idx_crm_events_person_kind ON public.crm_events USING btree (person_id, kind, id DESC);

CREATE INDEX idx_crm_idempotency_created ON public.crm_idempotency USING btree (created_at);

CREATE INDEX idx_crm_promises_person ON public.crm_promises USING btree (person_id);

CREATE INDEX idx_crm_unlogged_open ON public.crm_unlogged USING btree (sent_at, id) WHERE (resolved_at IS NULL);

CREATE INDEX idx_crm_identity_conflict_claimants_person ON public.crm_identity_conflict_claimants USING btree (person_id);

CREATE INDEX idx_crm_people_merged_into ON public.crm_people USING btree (merged_into) WHERE (merged_into IS NOT NULL);

CREATE INDEX idx_crm_person_identities_kind_value ON public.crm_person_identities USING btree (kind, value) WHERE (retracted_at IS NULL);

CREATE INDEX idx_crm_person_link_events_new_person ON public.crm_person_link_events USING btree (new_person, at) WHERE (new_person IS NOT NULL);

CREATE INDEX idx_crm_person_link_events_old_person ON public.crm_person_link_events USING btree (old_person, at) WHERE (old_person IS NOT NULL);

CREATE INDEX idx_crm_person_link_events_source ON public.crm_person_link_events USING btree (source_table, source_id);

CREATE INDEX idx_crm_person_links_person ON public.crm_person_links USING btree (person_id);

CREATE INDEX idx_crm_person_merges_loser ON public.crm_person_merges USING btree (loser_id);

CREATE INDEX idx_crm_person_merges_winner ON public.crm_person_merges USING btree (winner_id);

CREATE INDEX idx_crm_person_owners_person ON public.crm_person_owners USING btree (person_id);

CREATE INDEX idx_crm_person_pair_decisions_b ON public.crm_person_pair_decisions USING btree (person_b);

CREATE INDEX idx_crm_person_tag_sources_person ON public.crm_person_tag_sources USING btree (person_id) WHERE (person_id IS NOT NULL);

CREATE INDEX idx_crm_person_tag_sources_tg ON public.crm_person_tag_sources USING btree (tg_id) WHERE (tg_id IS NOT NULL);

CREATE INDEX idx_crm_registrations_event_tg ON public.crm_registrations USING btree (event, tg_id) WHERE (tg_id IS NOT NULL);

CREATE UNIQUE INDEX uq_crm_order_members_email ON public.crm_order_members USING btree (lower(email)) WHERE ((removed_at IS NULL) AND (email IS NOT NULL));

CREATE UNIQUE INDEX uq_crm_order_members_tg ON public.crm_order_members USING btree (tg_id) WHERE ((removed_at IS NULL) AND (tg_id IS NOT NULL));

CREATE UNIQUE INDEX uq_crm_order_members_tg_username ON public.crm_order_members USING btree (lower(tg_username)) WHERE ((removed_at IS NULL) AND (tg_username IS NOT NULL));

CREATE UNIQUE INDEX uq_crm_order_payments_key ON public.crm_order_payments USING btree (idempotency_key);

CREATE UNIQUE INDEX uq_crm_order_payments_reversal ON public.crm_order_payments USING btree (reverses_payment_id) WHERE (reverses_payment_id IS NOT NULL);

CREATE UNIQUE INDEX uq_crm_orders_client_key ON public.crm_orders USING btree (client_idempotency_key);

CREATE UNIQUE INDEX uq_crm_orders_open_manual_per_app ON public.crm_orders USING btree (application_id) WHERE ((provider = 'invoice_manual'::text) AND (status = ANY (ARRAY['created'::text, 'payment_pending'::text, 'partially_paid'::text])));

CREATE UNIQUE INDEX uq_crm_orders_provider_invoice ON public.crm_orders USING btree (provider_invoice_id) WHERE ((provider_invoice_id IS NOT NULL) AND (provider_invoice_id <> ''::text));

CREATE UNIQUE INDEX uq_crm_orders_provider_tx ON public.crm_orders USING btree (provider, provider_transaction_id) WHERE (provider_transaction_id IS NOT NULL);

CREATE UNIQUE INDEX uq_crm_outbox_dedupe ON public.crm_notify_outbox USING btree (dedupe_key);

CREATE UNIQUE INDEX uq_crm_waitlist_email_lower ON public.crm_waitlist USING btree (email_lower);

CREATE UNIQUE INDEX uq_crm_accompaniment_chat_owner ON public.crm_accompaniment_chats USING btree (chat_id) WHERE ((status = 'active'::text) AND (role = 'owner'::text));

CREATE UNIQUE INDEX uq_crm_accompaniment_person_active ON public.crm_accompaniment_chats USING btree (person_id) WHERE (status = 'active'::text);

CREATE UNIQUE INDEX uq_crm_agent_assignments_current ON public.crm_agent_assignments USING btree (agent_id) WHERE (superseded_at IS NULL);

CREATE UNIQUE INDEX uq_crm_dnc_active ON public.crm_dnc USING btree (person_id, channel) WHERE (lifted_at IS NULL);

CREATE UNIQUE INDEX uq_crm_next_actions_open ON public.crm_next_actions USING btree (person_id) WHERE (state = 'open'::text);

CREATE UNIQUE INDEX uq_crm_reply_verdicts_at ON public.crm_reply_verdicts USING btree (tg_id, inbound_at) WHERE (inbound_msg_id IS NULL);

CREATE UNIQUE INDEX uq_crm_reply_verdicts_msg ON public.crm_reply_verdicts USING btree (tg_id, inbound_msg_id) WHERE (inbound_msg_id IS NOT NULL);

CREATE UNIQUE INDEX uq_crm_identity_conflicts_open ON public.crm_identity_conflicts USING btree (kind, value, reason) WHERE (status = 'open'::text);

CREATE UNIQUE INDEX uq_crm_person_resolve_errors_open ON public.crm_person_resolve_errors USING btree (source_table, source_id, stage) WHERE (resolved_at IS NULL);

CREATE UNIQUE INDEX uq_crm_registrations_event_email ON public.crm_registrations USING btree (event, lower(email));

CREATE UNIQUE INDEX uq_crm_registrations_event_tg_only ON public.crm_registrations USING btree (event, tg_id) WHERE (source = 'tg'::text);

CREATE UNIQUE INDEX uq_crm_registrations_token ON public.crm_registrations USING btree (bot_token);

ALTER TABLE ONLY public.crm_application_tg_binds
    ADD CONSTRAINT crm_application_tg_binds_application_id_fkey FOREIGN KEY (application_id) REFERENCES public.crm_applications(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.crm_gifts
    ADD CONSTRAINT crm_gifts_replaced_by_fkey FOREIGN KEY (replaced_by) REFERENCES public.crm_gifts(id);

ALTER TABLE ONLY public.crm_order_members
    ADD CONSTRAINT crm_order_members_application_id_fkey FOREIGN KEY (application_id) REFERENCES public.crm_applications(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.crm_order_members
    ADD CONSTRAINT crm_order_members_order_id_fkey FOREIGN KEY (order_id) REFERENCES public.crm_orders(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.crm_order_payments
    ADD CONSTRAINT crm_order_payments_order_id_fkey FOREIGN KEY (order_id) REFERENCES public.crm_orders(id) ON DELETE RESTRICT;

ALTER TABLE ONLY public.crm_order_payments
    ADD CONSTRAINT crm_order_payments_reverses_payment_id_fkey FOREIGN KEY (reverses_payment_id) REFERENCES public.crm_order_payments(id) ON DELETE RESTRICT;

ALTER TABLE ONLY public.crm_orders
    ADD CONSTRAINT crm_orders_application_id_fkey FOREIGN KEY (application_id) REFERENCES public.crm_applications(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.crm_accompaniment_chats
    ADD CONSTRAINT crm_accompaniment_chats_event_id_fkey FOREIGN KEY (event_id) REFERENCES public.crm_events(id);

ALTER TABLE ONLY public.crm_accompaniment_chats
    ADD CONSTRAINT crm_accompaniment_chats_person_id_fkey FOREIGN KEY (person_id) REFERENCES public.crm_people(id);

ALTER TABLE ONLY public.crm_agent_assignments
    ADD CONSTRAINT crm_agent_assignments_agent_id_fkey FOREIGN KEY (agent_id) REFERENCES public.crm_agents(id);

ALTER TABLE ONLY public.crm_agent_log
    ADD CONSTRAINT crm_agent_log_agent_id_fkey FOREIGN KEY (agent_id) REFERENCES public.crm_agents(id);

ALTER TABLE ONLY public.crm_api_keys
    ADD CONSTRAINT crm_api_keys_agent_id_fkey FOREIGN KEY (agent_id) REFERENCES public.crm_agents(id);

ALTER TABLE ONLY public.crm_application_status_provenance
    ADD CONSTRAINT crm_application_status_provenance_application_id_fkey FOREIGN KEY (application_id) REFERENCES public.crm_applications(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.crm_contact_permits
    ADD CONSTRAINT crm_contact_permits_person_id_fkey FOREIGN KEY (person_id) REFERENCES public.crm_people(id);

ALTER TABLE ONLY public.crm_contact_permits
    ADD CONSTRAINT crm_contact_permits_reserved_event_id_fkey FOREIGN KEY (reserved_event_id) REFERENCES public.crm_events(id);

ALTER TABLE ONLY public.crm_dnc
    ADD CONSTRAINT crm_dnc_person_id_fkey FOREIGN KEY (person_id) REFERENCES public.crm_people(id);

ALTER TABLE ONLY public.crm_events
    ADD CONSTRAINT crm_events_person_id_fkey FOREIGN KEY (person_id) REFERENCES public.crm_people(id);

ALTER TABLE ONLY public.crm_next_actions
    ADD CONSTRAINT crm_next_actions_event_id_fkey FOREIGN KEY (event_id) REFERENCES public.crm_events(id);

ALTER TABLE ONLY public.crm_next_actions
    ADD CONSTRAINT crm_next_actions_person_id_fkey FOREIGN KEY (person_id) REFERENCES public.crm_people(id);

ALTER TABLE ONLY public.crm_promises
    ADD CONSTRAINT crm_promises_event_id_fkey FOREIGN KEY (event_id) REFERENCES public.crm_events(id);

ALTER TABLE ONLY public.crm_promises
    ADD CONSTRAINT crm_promises_person_id_fkey FOREIGN KEY (person_id) REFERENCES public.crm_people(id);

ALTER TABLE ONLY public.crm_state
    ADD CONSTRAINT crm_state_person_id_fkey FOREIGN KEY (person_id) REFERENCES public.crm_people(id);

ALTER TABLE ONLY public.crm_unlogged
    ADD CONSTRAINT crm_unlogged_event_id_fkey FOREIGN KEY (event_id) REFERENCES public.crm_events(id);

ALTER TABLE ONLY public.crm_unlogged
    ADD CONSTRAINT crm_unlogged_person_id_fkey FOREIGN KEY (person_id) REFERENCES public.crm_people(id);

ALTER TABLE ONLY public.crm_unlogged
    ADD CONSTRAINT crm_unlogged_resolved_by_fkey FOREIGN KEY (resolved_by) REFERENCES public.crm_contact_permits(id);

ALTER TABLE ONLY public.crm_identity_conflict_claimants
    ADD CONSTRAINT crm_identity_conflict_claimants_conflict_id_fkey FOREIGN KEY (conflict_id) REFERENCES public.crm_identity_conflicts(id);

ALTER TABLE ONLY public.crm_identity_conflict_claimants
    ADD CONSTRAINT crm_identity_conflict_claimants_person_id_fkey FOREIGN KEY (person_id) REFERENCES public.crm_people(id);

ALTER TABLE ONLY public.crm_people
    ADD CONSTRAINT crm_people_merged_into_fkey FOREIGN KEY (merged_into) REFERENCES public.crm_people(id);

ALTER TABLE ONLY public.crm_person_links
    ADD CONSTRAINT crm_person_links_person_id_fkey FOREIGN KEY (person_id) REFERENCES public.crm_people(id);

ALTER TABLE ONLY public.crm_person_merges
    ADD CONSTRAINT crm_person_merges_conflict_id_fkey FOREIGN KEY (conflict_id) REFERENCES public.crm_identity_conflicts(id);

ALTER TABLE ONLY public.crm_person_merges
    ADD CONSTRAINT crm_person_merges_loser_id_fkey FOREIGN KEY (loser_id) REFERENCES public.crm_people(id);

ALTER TABLE ONLY public.crm_person_merges
    ADD CONSTRAINT crm_person_merges_winner_id_fkey FOREIGN KEY (winner_id) REFERENCES public.crm_people(id);

ALTER TABLE ONLY public.crm_person_owners
    ADD CONSTRAINT crm_person_owners_person_id_fkey FOREIGN KEY (person_id) REFERENCES public.crm_people(id);

ALTER TABLE ONLY public.crm_person_pair_decisions
    ADD CONSTRAINT crm_person_pair_decisions_conflict_id_fkey FOREIGN KEY (conflict_id) REFERENCES public.crm_identity_conflicts(id);

ALTER TABLE ONLY public.crm_person_pair_decisions
    ADD CONSTRAINT crm_person_pair_decisions_person_a_fkey FOREIGN KEY (person_a) REFERENCES public.crm_people(id);

ALTER TABLE ONLY public.crm_person_pair_decisions
    ADD CONSTRAINT crm_person_pair_decisions_person_b_fkey FOREIGN KEY (person_b) REFERENCES public.crm_people(id);

ALTER TABLE ONLY public.crm_person_tag_sources
    ADD CONSTRAINT crm_person_tag_sources_person_id_fkey FOREIGN KEY (person_id) REFERENCES public.crm_people(id);
