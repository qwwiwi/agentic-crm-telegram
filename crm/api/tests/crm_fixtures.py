"""The small fixed cast of the CRM tests (all people are made up).

``seed`` empties every table the CRM touches, loads the cast and links the people with
one full linker pass:

  * Anna – bot + two applications (the newest is the primary) + 3 DMs, wrote last;
  * Boris – an application declined by the founder (lead_status_by = founder tg);
  * Gleb – an application with a paid order (bought);
  * Ira – an application closed by the AI (source 'ai');
  * Vera – a webinar registration by e-mail only (no Telegram).
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timezone
from typing import Any

from tests.pgrest_harness import PgCluster

_SOURCES = ("crm_person_merges, crm_person_pair_decisions, "
            "crm_identity_conflict_claimants, crm_identity_conflicts, crm_person_link_events, "
            "crm_person_links, crm_person_owners, crm_person_identities, "
            "crm_person_resolve_errors, crm_people, crm_bot_users, crm_applications, "
            "crm_orders, crm_waitlist, crm_registrations, crm_dm_messages, "
            "crm_lead_tags")
CRM_TABLES = ("crm_events, crm_state, crm_next_actions, crm_promises, "
              "crm_api_keys, crm_idempotency, crm_audit, crm_dnc")
CONTACT_TABLES = ("crm_unlogged, crm_contact_permits, crm_reply_verdicts, "
                  "crm_notify_outbox")
_LINKER_RESET = ("update crm_linker_state set watermark = null, last_full_at = null, "
                 "last_run_at = null, last_counts = '{}'; "
                 "update crm_linker_config set enabled = true;")

FOUNDER = 900000001
# The background agents' key (DM archive, notes): one scope per intake operation.
_BOT_KEY = "crmkey_test_bot_secret"
BOT = {"Authorization": f"Bearer {_BOT_KEY}"}
BOT_ENTRY = (f"bot:{hashlib.sha256(_BOT_KEY.encode()).hexdigest()}:agent:dm-archive:write|"
             "agent:dm-archive:read|agent:dm-events:write|agent:notes:write")
TG_ANNA, TG_BORIS, TG_GLEB, TG_IRA = 7101, 7102, 7103, 7104
APP_ANNA_OLD = "00000000-0000-4000-8000-0000000aa001"
APP_ANNA = "00000000-0000-4000-8000-0000000aa002"
APP_BORIS = "00000000-0000-4000-8000-0000000bb001"
APP_GLEB = "00000000-0000-4000-8000-0000000cc001"
APP_IRA = "00000000-0000-4000-8000-0000000ee001"
ORDER_GLEB = "00000000-0000-4000-8000-0000000cc101"
REG_VERA = "00000000-0000-4000-8000-0000000ff001"
# The pinned clock of the legacy snapshots.
FROZEN = datetime(2026, 11, 7, 12, 0, 0, 123456, tzinfo=timezone.utc)


def _lit(v: Any) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    return "'" + str(v).replace("'", "''") + "'"


def app_sql(app_id: str, *, name: str, email: str, tg: int | None, created: str,
            **cols: Any) -> str:
    base: dict[str, Any] = {"id": app_id, "name": name, "email": email, "tg_id": tg,
                            "created_at": created}
    if tg is not None:
        base["tg_linked_at"] = created
    base.update(cols)
    return (f"insert into crm_applications ({', '.join(base)}, consent_at) values "
            f"({', '.join(_lit(v) for v in base.values())}, now());")


def dm_sql(chat: int, msg_id: int, author: str, text: str, sent_at: str) -> str:
    return ("insert into crm_dm_messages (chat_tg_id, msg_id, author, text, sent_at) "
            f"values ({chat}, {msg_id}, {_lit(author)}, {_lit(text)}, {_lit(sent_at)});")


def seed(pg: PgCluster) -> dict[str, str]:
    """Reset and load the cast; returns the root person of each one."""
    crm = (f", {CRM_TABLES}, {CONTACT_TABLES}, crm_person_tag_sources, "
           "crm_accompaniment_chats, crm_dm_chat_status")
    # The journals refuse TRUNCATE (trigger): replica role skips triggers.
    pg.sql(f"set session_replication_role = replica; truncate {_SOURCES}{crm} cascade; "
           f"set session_replication_role = origin; {_LINKER_RESET}")
    # The policy as shipped; archived DMs of the cast are «after enabling».
    pg.sql("delete from crm_policy; "
           "insert into crm_policy (id, reconcile_since) values (1, '2026-01-01Z')")
    pg.sql("insert into crm_bot_users (tg_id, username, first_seen, last_seen) values "
           f"({TG_ANNA}, 'anna_w', '2026-09-01T09:00:00+00:00', '2026-09-01T09:00:00+00:00');")
    pg.sql(app_sql(APP_ANNA_OLD, name="Анна", email="anna@old.example", tg=TG_ANNA,
                   created="2026-10-01T10:00:00+00:00", tg_username="anna_w",
                   manual_note="Старая заметка", manual_note_at="2026-10-02T10:00:00+00:00",
                   manual_note_by=FOUNDER)
           + app_sql(APP_ANNA, name="Анна", email="anna@new.example", tg=TG_ANNA,
                     created="2026-11-01T10:00:00+00:00", tg_username="anna_w",
                     manual_note="Позвонить после 18",
                     manual_note_at="2026-11-05T10:00:00+00:00", manual_note_by=FOUNDER,
                     ai_pay_later=True, ai_pay_by="2026-11-20",
                     last_sender="lead", last_lead_msg_at="2026-11-06T10:05:00+00:00",
                     last_founder_msg_at="2026-11-06T09:00:00+00:00")
           + app_sql(APP_BORIS, name="Борис", email="boris@example.com", tg=TG_BORIS,
                     created="2026-10-05T10:00:00+00:00", tg_username="boris_w",
                     lead_status="declined", lead_status_reason="price",
                     lead_status_at="2026-10-06T10:00:00+00:00", lead_status_by=FOUNDER,
                     lead_status_source="founder")
           + app_sql(APP_GLEB, name="Глеб", email="gleb@example.com", tg=TG_GLEB,
                     created="2026-10-07T10:00:00+00:00", tg_username="gleb_w")
           + app_sql(APP_IRA, name="Ира", email="ira@example.com", tg=TG_IRA,
                     created="2026-10-09T10:00:00+00:00", tg_username="ira_w",
                     lead_status="declined", lead_status_reason="other",
                     lead_status_note="ИИ: не интересно",
                     lead_status_at="2026-10-10T10:00:00+00:00",
                     lead_status_source="ai", last_lead_msg_at="2026-10-10T09:00:00+00:00"))
    pg.sql("insert into crm_orders (id, stream, tier, wave, name, email, phone, "
           "amount_minor, client_idempotency_key, bind_tg, application_id, status, "
           f"created_at, paid_at) values ('{ORDER_GLEB}', 'main', 'group', 'early', "
           f"'Глеб', 'gleb@example.com', '', 222200, '{uuid.uuid4()}', {TG_GLEB}, "
           f"'{APP_GLEB}', 'paid', '2026-10-08T10:00:00+00:00', '2026-10-08T11:00:00+00:00');")
    pg.sql("insert into crm_registrations (id, event, source, name, email, "
           f"consent_at, created_at) values ('{REG_VERA}', 'webinar-1', 'web', 'Вера', "
           "'vera@example.com', now(), '2026-11-01T08:00:00+00:00');")
    pg.sql(dm_sql(TG_ANNA, 1, "lead", "Здравствуйте", "2026-11-05T09:00:00+00:00")
           + dm_sql(TG_ANNA, 2, "founder", "Добрый день", "2026-11-05T09:30:00+00:00")
           + dm_sql(TG_ANNA, 3, "lead", "Сколько стоит?", "2026-11-06T10:05:00+00:00"))
    pg.sql("select crm_link_batch(1000, true)")

    def root(table: str, sid: str) -> str:
        return pg.value(f"select crm_person_root(person_id) from crm_person_links "
                        f"where source_table = '{table}' and source_id = '{sid}'")

    ids = {"anna": root("crm_applications", APP_ANNA),
           "boris": root("crm_applications", APP_BORIS),
           "gleb": root("crm_applications", APP_GLEB),
           "ira": root("crm_applications", APP_IRA),
           "vera": root("crm_registrations", REG_VERA)}
    assert all(ids.values()) and len(set(ids.values())) == 5, ids
    assert root("crm_applications", APP_ANNA_OLD) == ids["anna"]
    return ids


class Frozen(datetime):
    """``datetime`` whose ``now()`` is FROZEN (the frozen test clock)."""

    @classmethod
    def now(cls, tz: Any = None) -> "Frozen":  # type: ignore[override]
        return cls.fromtimestamp(FROZEN.timestamp(), tz or timezone.utc)


# ── the parity cast (test_read_api: CRM card ⇄ the lead list, ≥30 people) ──
# Source rows only (no CRM tables): it loads on any cluster with the source
# migrations. Ids and Telegram ids live in their own ranges (no clash with the
# casts above or the test modules' own seeds).

PARITY_TG = 7200


def parity_id(n: int, kind: str) -> str:
    """A fixed uuid of row ``n`` of the parity cast: a(pplication), o(rder),
    r(egistration)."""
    prefix = {"a": "a", "o": "b", "r": "c"}[kind]
    return f"00000000-0000-4000-8000-{prefix}{n:011d}"


def order_sql(order_id: str, *, email: str, tg: int | None, application_id: str | None,
              status: str, created: str, paid_at: str | None = None,
              chosen_method: str | None = None) -> str:
    return ("insert into crm_orders (id, stream, tier, wave, name, email, phone, "
            "amount_minor, client_idempotency_key, bind_tg, application_id, status, "
            "created_at, paid_at, chosen_method) values "
            f"({_lit(order_id)}, 'main', 'group', 'early', 'Плательщик', {_lit(email)}, "
            f"'', 222200, {_lit(str(uuid.uuid4()))}, {_lit(tg)}, {_lit(application_id)}, "
            f"{_lit(status)}, {_lit(created)}, {_lit(paid_at)}, {_lit(chosen_method)});")


def reg_sql(reg_id: str, *, name: str, email: str | None, tg: int | None,
            created: str) -> str:
    return ("insert into crm_registrations (id, event, source, name, email, tg_id, "
            "tg_linked_at, consent_at, created_at) values "
            f"({_lit(reg_id)}, 'webinar-1', {_lit('tg' if tg else 'web')}, {_lit(name)}, "
            f"{_lit(email)}, {_lit(tg)}, {_lit(created if tg else None)}, now(), "
            f"{_lit(created)});")


def parity_cast_sql() -> tuple[str, dict[str, tuple[str, str]]]:
    """27 people across the funnel, the payment states, the statuses and the
    person groupings, as one SQL script; and each one's key row (table, id) –
    the root person is looked up by it after the linker pass."""
    sql: list[str] = []
    keys: dict[str, tuple[str, str]] = {}
    day = "2026-10-{:02d}T10:00:00+00:00"

    def app(n: int, *, tg: bool = True, email: str | None = None, **cols: Any) -> str:
        aid = parity_id(n, "a")
        sql.append(app_sql(aid, name=f"Паритет {n}", email=email or f"p{n}@parity.example",
                           tg=PARITY_TG + n if tg else None, created=day.format(n),
                           **cols))
        keys.setdefault(f"p{n:02d}", ("crm_applications", aid))
        return aid

    def order(n: int, status: str, *, application: str | None, tg: bool = True,
              paid: bool = False, suffix: int = 0, **cols: Any) -> None:
        oid = parity_id(n * 10 + suffix, "o")
        sql.append(order_sql(oid, email=f"p{n}@parity.example",
                             tg=PARITY_TG + n if tg else None, application_id=application,
                             status=status, created=day.format(n).replace("10:00", "11:00"),
                             paid_at=day.format(n).replace("10:00", "12:00") if paid else None,
                             **cols))
        keys.setdefault(f"p{n:02d}", ("crm_orders", oid))

    def reg(n: int, *, tg: bool = True, email: str | None = None) -> None:
        rid = parity_id(n, "r")
        sql.append(reg_sql(rid, name=f"Паритет {n}", email=email,
                           tg=PARITY_TG + n if tg else None, created=day.format(n)))
        keys.setdefault(f"p{n:02d}", ("crm_registrations", rid))

    app(1, tg=False)                                            # new, no Telegram
    app(2)                                                      # tg linked
    app(3, dm_contacted_at=day.format(3).replace("10:00", "15:00"))   # wrote in the DM
    app(4, terms_sent_at=day.format(4).replace("10:00", "16:00"))     # terms sent
    order(5, "created", application=app(5))                     # awaiting
    order(6, "payment_pending", application=app(6), chosen_method="cardpay")
    order(7, "paid", application=app(7), paid=True)             # paid
    order(8, "refunded", application=app(8), paid=True)         # refund
    order(9, "cancelled", application=app(9))                   # cancel
    order(10, "failed", application=app(10))
    app(11, lead_status="declined", lead_status_reason="price",
        lead_status_at=day.format(11), lead_status_by=FOUNDER, lead_status_source="founder")
    app(12, lead_status="postponed", lead_status_reason="not_now",
        lead_status_until="2026-12-01", lead_status_at=day.format(12),
        lead_status_source="founder")
    app(13, lead_status="no_response", lead_status_reason="other",
        lead_status_note="молчит", lead_status_at=day.format(13), lead_status_source="founder")
    app(14, lead_status="declined", lead_status_reason="other", lead_status_note="ИИ",
        lead_status_at=day.format(14), lead_status_source="ai")
    order(15, "paid", application=app(15, lead_status="postponed",
                                      lead_status_reason="not_now",
                                      lead_status_until="2026-12-01",
                                      lead_status_at=day.format(15),
                                      lead_status_source="founder"), paid=True)
    # Two applications on one Telegram: the older one declined (one person, two rows).
    sql.append(app_sql(parity_id(116, "a"), name="Паритет 16", email="p16old@parity.example",
                       tg=PARITY_TG + 16, created="2026-09-16T10:00:00+00:00",
                       lead_status="declined", lead_status_reason="price",
                       lead_status_at="2026-09-17T10:00:00+00:00", lead_status_by=FOUNDER,
                       lead_status_source="founder"))
    app(16)
    # Two applications of one e-mail, no Telegram (one person, two rows).
    sql.append(app_sql(parity_id(117, "a"), name="Паритет 17", email="p17@parity.example",
                       tg=None, created="2026-09-17T10:00:00+00:00"))
    app(17, tg=False)
    reg(18)                                                     # registrant with Telegram
    reg(19, tg=False, email="p19@parity.example")               # registrant by e-mail
    reg(20, tg=False, email="p20@parity.example")               # registrant who applied
    app(20, tg=False)
    reg(21)                                                     # registrant with an order
    order(21, "created", application=None)
    order(22, "created", application=None)                      # an order nobody applied for
    order(23, "paid", application=None, paid=True)              # paid without a form
    app(24, source="site")
    a25 = app(25)                                               # cancelled, then paid
    order(25, "cancelled", application=a25)
    order(25, "paid", application=a25, paid=True, suffix=1)
    order(26, "created", application=None)                      # bound by Telegram only
    app(26)
    app(27, dm_contacted_at=day.format(27), last_lead_msg_at=day.format(27),
        last_founder_msg_at=day.format(27).replace("10:00", "10:30"), last_sender="founder")
    return "".join(sql), keys
