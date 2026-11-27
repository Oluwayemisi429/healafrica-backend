"""Registration intake and the internal jobs. All writes for one registration happen in one transaction,
before any AI or n8n work starts."""
import json, re, secrets
from datetime import datetime
from . import forms, ai, matching, n8n

REF = re.compile(r"^HA-\d{6}-[A-Z2-9]{5}$")
IDENTITY = {"full_name", "email", "phone", "whatsapp"}
NOT_FOR_AI = IDENTITY | {"gender", "age_range", "guardian", "city", "country"}   # the AI never sees identity, gender or age


class ApiError(Exception):
    def __init__(self, status, detail):
        self.status, self.detail = status, detail


def band(v):
    m = re.match(r"^(\d+)_(\d+|plus)$", v or "")
    if not m:
        return None
    return int(m.group(1)), (None if m.group(2) == "plus" else int(m.group(2)))


def load_campaign(conn, slug, must_be_open=True):
    c = conn.execute("""select c.*, p.id as programme_id, p.name as programme_name from campaigns c join programmes p on p.id=c.programme_id
                        where c.slug=%s""", (slug,)).fetchone()
    if not c:
        raise ApiError(404, "campaign_not_found")
    if must_be_open:
        now = datetime.now(c["created_at"].tzinfo)
        if c["status"] != "open" or (c["opens_at"] and now < c["opens_at"]) or (c["closes_at"] and now > c["closes_at"]):
            raise ApiError(409, "registration_closed")
    qs = conn.execute("""select q.key,q.type,q.label,q.help,q.example,q.required,q.group_key,q.validation,q.show_if,q.options,s.key as section
                         from form_questions q join form_sections s on s.id=q.section_id where s.campaign_id=%s order by s.position,q.position""",
                      (c["id"],)).fetchall()
    c["questions"] = qs
    return c


def public_form(conn, slug):
    c = load_campaign(conn, slug)
    secs = conn.execute("select key,title,short_title,intro,position from form_sections where campaign_id=%s order by position", (c["id"],)).fetchall()
    for s in secs:
        s["questions"] = [{k: q[k] for k in ("key", "type", "label", "help", "example", "required", "group_key", "validation", "show_if", "options")}
                          for q in c["questions"] if q["section"] == s["key"]]
    countries = [r["country_code"] for r in conn.execute("select country_code from campaign_countries where campaign_id=%s", (c["id"],)).fetchall()]
    return {"slug": c["slug"], "name": c["name"], "languages": c["languages"], "config": c["config"], "countries": countries or "africa", "sections": secs}


def _norm_phone(p):
    p = re.sub(r"[^\d+]", "", p or "")
    return p or None


def _profile_values(q, v):
    if isinstance(v, list):
        label = {o["v"]: o.get("en", o["v"]) for o in (q.get("options") or [])}
        return [label.get(x, x) for x in v if x != "none"]
    return [str(v)[:300]]


def intake(conn, slug, body):
    c = load_campaign(conn, slug)
    answers = body.get("answers")
    if not isinstance(answers, dict):
        raise ApiError(422, {"answers": "required"})
    restricted = {r["country_code"] for r in conn.execute("select country_code from campaign_countries where campaign_id=%s", (c["id"],)).fetchall()}
    allowed = restricted or ({r["code"] for r in conn.execute("select code from countries").fetchall()} | {"OUTSIDE"})
    clean, errors = forms.clean_and_validate(c["questions"], answers, allowed)
    consents = body.get("consents") or {}
    if not (consents.get("processing") or {}).get("given"):
        errors["consent_processing"] = "required"
    b = band(clean.get("age_range"))
    if b:
        if c["min_age"] and b[1] is not None and b[1] < c["min_age"]:
            errors["age_range"] = "age_not_eligible"
        if c["max_age"] and b[0] > c["max_age"]:
            errors["age_range"] = "age_not_eligible"
        if c["guardian_consent_below_age"] and b[1] is not None and b[1] < c["guardian_consent_below_age"] and clean.get("guardian") != "yes":
            errors["guardian"] = "guardian_agreement_required"
    if not clean.get("full_name"):
        errors.setdefault("full_name", "required")
    if errors:
        raise ApiError(422, errors)
    try:
        sid = str(__import__("uuid").UUID(str(body.get("client_submission_id"))))
    except (ValueError, TypeError):
        raise ApiError(422, {"client_submission_id": "invalid"})

    # idempotency: the same submission id returns the same reference and writes nothing
    prior = conn.execute("select r.reference, r.campaign_id from registrations r where client_submission_id=%s", (sid,)).fetchone()
    if prior:
        if prior["campaign_id"] != c["id"]:
            raise ApiError(409, "submission_id_reused")
        return {"reference": prior["reference"], "status": "received", "run_id": None}

    email, phone = (clean.get("email") or "").lower() or None, _norm_phone(clean.get("phone"))
    p = None
    if email:
        p = conn.execute("select id from participants where email_norm=%s", (email,)).fetchone()
    if not p and phone:
        p = conn.execute("select id from participants where phone=%s", (phone,)).fetchone()
    lang = clean.get("contact_language") if clean.get("contact_language") in ("en", "fr") else (body.get("meta") or {}).get("language", "en")
    if p:
        pid = p["id"]
        conn.execute("""update participants set country_code=coalesce(%s,country_code), city=coalesce(%s,city), preferred_language=coalesce(%s,preferred_language),
                        email=coalesce(email,%s), phone=case when phone is null and not exists (select 1 from participants x where x.phone=%s) then %s else phone end
                        where id=%s""", (clean.get("country"), clean.get("city"), lang, email, phone, phone, pid))
    else:
        pid = conn.execute("""insert into participants(full_name,email,phone,country_code,city,preferred_language) values (%s,%s,%s,%s,%s,%s) returning id""",
                           (clean["full_name"], email, phone, clean.get("country"), clean.get("city"), lang)).fetchone()["id"]

    tz = ((body.get("meta") or {}).get("timezone") or "")[:64]
    existing = conn.execute("select id, reference from registrations where participant_id=%s and campaign_id=%s", (pid, c["id"])).fetchone()
    if existing:   # the same person submitting again: update, do not duplicate
        rid, ref = existing["id"], existing["reference"]
        conn.execute("update registrations set answers=%s, language=%s, timezone=%s, client_submission_id=%s, status='received', submitted_at=now() where id=%s",
                     (json.dumps(clean), lang, tz, sid, rid))
        conn.execute("update profile_entries set valid_to=now() where registration_id=%s and valid_to is null", (rid,))
        action = "registration.resubmitted"
    else:
        ref = body.get("reference") if isinstance(body.get("reference"), str) and REF.match(body["reference"]) else None
        if ref and conn.execute("select 1 from registrations where reference=%s", (ref,)).fetchone():
            ref = None
        ref = ref or f"HA-{datetime.now():%y%m%d}-" + "".join(secrets.choice("ABCDEFGHJKMNPQRSTUVWXYZ23456789") for _ in range(5))
        rid = conn.execute("""insert into registrations(participant_id,campaign_id,client_submission_id,reference,answers,language,timezone)
                              values (%s,%s,%s,%s,%s,%s,%s) returning id""", (pid, c["id"], sid, ref, json.dumps(clean), lang, tz)).fetchone()["id"]
        action = "registration.received"

    cv = (consents.get("processing") or {}).get("version") or "unknown"
    conn.execute("insert into consents(participant_id,registration_id,purpose,given,text_version) values (%s,%s,'processing',true,%s)", (pid, rid, cv))
    conn.execute("insert into consents(participant_id,registration_id,purpose,given,text_version) values (%s,%s,'contact',%s,%s)",
                 (pid, rid, bool((consents.get("contact") or {}).get("given")), cv))
    if clean.get("guardian") == "yes":
        conn.execute("insert into consents(participant_id,registration_id,purpose,given,text_version) values (%s,%s,'guardian',true,%s)", (pid, rid, cv))
    for q in c["questions"]:
        kind = (q.get("validation") or {}).get("profile_kind")
        if kind and q["key"] in clean:
            for val in _profile_values(q, clean[q["key"]]):
                conn.execute("insert into profile_entries(participant_id,kind,value,source,registration_id) values (%s,%s,%s,'registration',%s)", (pid, kind, val, rid))
    run = conn.execute("insert into automation_runs(registration_id,workflow,idempotency_key) values (%s,'process_registration',%s) returning id",
                       (rid, f"assess:{sid}")).fetchone()["id"]
    conn.execute("insert into activity_logs(action,entity,entity_id,detail) values (%s,'registration',%s,%s)", (action, str(rid), json.dumps({"campaign": slug})))
    conn.commit()    # saved before any processing starts
    return {"reference": ref, "status": "received", "run_id": str(run)}


# ---------- n8n trigger and retry ----------
def trigger_run(settings, connect, post, run_id):
    with connect() as conn:
        r = conn.execute("""select a.id, a.attempts, a.registration_id, r.reference, c.slug, c.programme_id from automation_runs a
                            join registrations r on r.id=a.registration_id join campaigns c on c.id=r.campaign_id where a.id=%s""", (run_id,)).fetchone()
        if not r:
            return False
        ok, err = n8n.trigger(settings, post, {"run_id": str(r["id"]), "registration_id": str(r["registration_id"]), "programme_id": str(r["programme_id"]),
                                               "campaign": r["slug"], "reference": r["reference"]})
        attempts = r["attempts"] + 1
        if ok:
            conn.execute("update automation_runs set status='running', attempts=%s, started_at=now(), last_error=null where id=%s", (attempts, run_id))
        else:
            conn.execute("update automation_runs set status=%s, attempts=%s, last_error=%s where id=%s",
                         ("dead" if attempts >= settings.max_attempts else "failed", attempts, err, run_id))
        conn.commit()
        return ok


def retry_failed(settings, connect, post):
    with connect() as conn:
        conn.execute("update automation_runs set status='failed', last_error='stuck_running' where status='running' and started_at < now() - interval '30 minutes'")
        ids = [r["id"] for r in conn.execute("""select id from automation_runs where status in ('failed','queued') and attempts < %s
                                                and created_at < now() - interval '1 minute' order by created_at limit 50""", (settings.max_attempts,)).fetchall()]
        conn.commit()
    return sum(1 for i in ids if trigger_run(settings, connect, post, i))


# ---------- AI assessment ----------
def _readable(conn, reg, questions):
    out = {}
    for q in questions:
        k = q["key"]
        if k in reg["answers"] and k not in NOT_FOR_AI:
            v = reg["answers"][k]
            opts = {o["v"]: o.get("en", o["v"]) for o in (q.get("options") or [])}
            shown = ", ".join(opts.get(x, x) for x in v) if isinstance(v, list) else opts.get(v, v)
            out[k] = ((q["label"] or {}).get("en", k), shown)
    return out


def run_assessment(conn, llm, run_id):
    run = conn.execute("select * from automation_runs where id=%s", (run_id,)).fetchone()
    if not run:
        raise ApiError(404, "run_not_found")
    reg = conn.execute("select r.*, c.slug, c.programme_id, p.name as programme_name from registrations r join campaigns c on c.id=r.campaign_id join programmes p on p.id=c.programme_id where r.id=%s",
                       (run["registration_id"],)).fetchone()
    cfg = conn.execute("select * from assessment_configs where programme_id=%s and active order by version desc limit 1", (reg["programme_id"],)).fetchone()
    if not cfg:
        raise ApiError(409, "no_assessment_config")
    done = conn.execute("select id from ai_assessments where registration_id=%s and config_id=%s and prompt_version=%s", (reg["id"], cfg["id"], ai.PROMPT_VERSION)).fetchone()
    if done:
        conn.execute("update automation_runs set status='succeeded', finished_at=now() where id=%s", (run_id,)); conn.commit()
        return {"assessment_id": str(done["id"]), "reused": True}
    qs = conn.execute("select q.key,q.label,q.options from form_questions q join form_sections s on s.id=q.section_id where s.campaign_id=(select campaign_id from registrations where id=%s)",
                      (reg["id"],)).fetchall()
    readable = _readable(conn, reg, qs)
    user = ai.build_user_prompt(reg["programme_name"], cfg["objectives"], cfg["criteria"], readable)
    try:
        raw = llm.complete_json(ai.SYSTEM, user, ai.SCHEMA)
    except Exception as e:
        conn.execute("update automation_runs set status='failed', attempts=attempts+1, last_error=%s where id=%s", (f"ai_error:{type(e).__name__}", run_id))
        conn.commit()
        raise ApiError(502, "ai_unavailable")
    clean, dropped = ai.verify(raw, set(readable.keys()))
    aid = conn.execute("""insert into ai_assessments(registration_id,config_id,model,prompt_version,output,evidence) values (%s,%s,%s,%s,%s,%s) returning id""",
                       (reg["id"], cfg["id"], llm.name, ai.PROMPT_VERSION, json.dumps(clean), json.dumps({"answer_keys_seen": sorted(readable), "dropped": dropped}))).fetchone()["id"]
    for p in clean["pathways"]:
        conn.execute("insert into recommendations(registration_id,pathway,explanation,evidence) values (%s,%s,%s,%s)",
                     (reg["id"], p["pathway"], p["explanation"], json.dumps(p["evidence"])))
    conn.execute("update registrations set status='in_review' where id=%s and status='received'", (reg["id"],))
    conn.execute("update automation_runs set status='succeeded', attempts=attempts+1, finished_at=now(), last_error=null where id=%s", (run_id,))
    conn.execute("insert into activity_logs(action,entity,entity_id,detail) values ('assessment.created','registration',%s,%s)", (str(reg["id"]), json.dumps({"dropped": dropped})))
    conn.commit()
    return {"assessment_id": str(aid), "reused": False, "dropped_unsupported_items": dropped}


# ---------- matching ----------
DEFAULT_MODELS = ["professional_mentorship", "peer_mentorship"]


def run_matching(conn, programme_id, models=None, min_score=40.0):
    rows = conn.execute("""select p.id, p.full_name, p.country_code, co.region, r.answers,
                                  exists (select 1 from consents k where k.registration_id=r.id and k.purpose='contact' and k.given) as contact_ok
                           from registrations r join campaigns c on c.id=r.campaign_id join participants p on p.id=r.participant_id
                           left join countries co on co.code=p.country_code
                           where c.programme_id=%s and r.status<>'withdrawn'""", (programme_id,)).fetchall()
    people = [matching.person_from(str(x["id"]), x["full_name"], x["country_code"], x["region"], x["answers"], x["contact_ok"]) for x in rows]
    created = 0
    for model in (models or DEFAULT_MODELS):
        seen = {frozenset(m["participant_id"] for m in grp) for grp in _existing(conn, programme_id, model)}
        for m in matching.compute(people, model, min_score=min_score):
            key = frozenset(pid for pid, _ in m.members)
            if key in seen:
                continue
            sid = conn.execute("""insert into connection_suggestions(programme_id,model,score,score_breakdown,explanation,constraints)
                                  values (%s,%s,%s,%s,%s,%s) returning id""",
                               (programme_id, m.model, m.score, json.dumps(m.breakdown), m.explanation, json.dumps({"checks": m.constraints}))).fetchone()["id"]
            for pid, role in m.members:
                conn.execute("insert into connection_members(suggestion_id,participant_id,role) values (%s,%s,%s)", (sid, pid, role))
            created += 1
    conn.commit()
    return {"suggestions_created": created, "people_considered": len(people)}


def _existing(conn, programme_id, model):
    rows = conn.execute("""select s.id, m.participant_id from connection_suggestions s join connection_members m on m.suggestion_id=s.id
                           where s.programme_id=%s and s.model=%s and s.status<>'rejected'""", (programme_id, model)).fetchall()
    groups = {}
    for r in rows:
        groups.setdefault(r["id"], []).append({"participant_id": str(r["participant_id"])})
    return groups.values()
