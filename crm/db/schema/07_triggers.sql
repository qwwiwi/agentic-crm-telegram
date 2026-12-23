-- Triggers: append-only journals, agent stamps, tag mirror.
-- Schema dump (pg_dump --schema-only). Plain PostgreSQL 16+.
set client_encoding = 'UTF8';
set standard_conforming_strings = on;
set check_function_bodies = false;
set client_min_messages = warning;

CREATE TRIGGER crm_order_payments_guard BEFORE INSERT OR DELETE OR UPDATE ON public.crm_order_payments FOR EACH ROW EXECUTE FUNCTION public.crm_order_payments_guard();

CREATE TRIGGER crm_orders_manual_guard BEFORE INSERT OR UPDATE ON public.crm_orders FOR EACH ROW EXECUTE FUNCTION public.crm_orders_manual_guard();

CREATE TRIGGER crm_agent_log_append_only BEFORE DELETE OR UPDATE ON public.crm_agent_log FOR EACH ROW EXECUTE FUNCTION public.crm_append_only();

CREATE TRIGGER crm_agent_log_no_truncate BEFORE TRUNCATE ON public.crm_agent_log FOR EACH STATEMENT EXECUTE FUNCTION public.crm_append_only();

CREATE TRIGGER crm_agents_name_guard BEFORE INSERT OR UPDATE OF name ON public.crm_agents FOR EACH ROW EXECUTE FUNCTION public.crm_agent_name_guard();

CREATE TRIGGER crm_api_keys_agent_no_founder BEFORE INSERT OR UPDATE ON public.crm_api_keys FOR EACH ROW EXECUTE FUNCTION public.crm_agent_key_no_founder();

CREATE TRIGGER crm_audit_agent_stamp BEFORE INSERT ON public.crm_audit FOR EACH ROW EXECUTE FUNCTION public.crm_agent_stamp();

CREATE TRIGGER crm_audit_append_only BEFORE DELETE OR UPDATE ON public.crm_audit FOR EACH ROW EXECUTE FUNCTION public.crm_append_only();

CREATE TRIGGER crm_audit_no_truncate BEFORE TRUNCATE ON public.crm_audit FOR EACH STATEMENT EXECUTE FUNCTION public.crm_append_only();

CREATE TRIGGER crm_contact_permits_agent_no_override BEFORE INSERT OR UPDATE OF rule, key_name ON public.crm_contact_permits FOR EACH ROW EXECUTE FUNCTION public.crm_agent_permit_no_override();

CREATE TRIGGER crm_contact_permits_unlogged_claim AFTER INSERT OR UPDATE OF msg_ids, chat_tg_id ON public.crm_contact_permits FOR EACH ROW EXECUTE FUNCTION public.crm_unlogged_permit_claim();

CREATE TRIGGER crm_events_agent_stamp BEFORE INSERT ON public.crm_events FOR EACH ROW EXECUTE FUNCTION public.crm_agent_stamp();

CREATE TRIGGER crm_events_append_only BEFORE DELETE OR UPDATE ON public.crm_events FOR EACH ROW EXECUTE FUNCTION public.crm_append_only();

CREATE TRIGGER crm_events_no_truncate BEFORE TRUNCATE ON public.crm_events FOR EACH STATEMENT EXECUTE FUNCTION public.crm_append_only();

CREATE TRIGGER crm_outbox_touch AFTER UPDATE OF status ON public.crm_notify_outbox FOR EACH ROW WHEN (((new.status = 'sent'::text) AND (old.status IS DISTINCT FROM 'sent'::text) AND (new.chat_id IS NOT NULL) AND (new.recipient_key IS DISTINCT FROM 'founder'::text))) EXECUTE FUNCTION public.crm_outbox_touch();

CREATE TRIGGER crm_status_observe AFTER INSERT OR UPDATE OF lead_status ON public.crm_applications FOR EACH ROW EXECUTE FUNCTION public.crm_status_observe();

CREATE TRIGGER crm_unlogged_origin_stamp BEFORE UPDATE ON public.crm_unlogged FOR EACH ROW EXECUTE FUNCTION public.crm_unlogged_origin_stamp();

CREATE TRIGGER crm_person_tags_mirror AFTER INSERT OR DELETE OR UPDATE ON public.crm_lead_tags FOR EACH ROW EXECUTE FUNCTION public.crm_person_tags_mirror();

CREATE TRIGGER crm_person_tags_mirror_truncate AFTER TRUNCATE ON public.crm_lead_tags FOR EACH STATEMENT EXECUTE FUNCTION public.crm_person_tags_mirror();
