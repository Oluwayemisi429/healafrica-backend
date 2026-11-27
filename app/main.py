"""HealAfrica Intelligence API.

Public     GET  /health, GET /api/campaigns/{slug}, POST /api/campaigns/{slug}/registrations  (returns reference and status only)
Internal   /internal/*  called by n8n with X-Internal-Key. Never exposed to browsers.
Admin      /admin/*     staff with a Supabase token. Queries run as that user, so row level security applies.
"""
import hmac, json, time
from collections import defaultdict, deque
from fastapi import FastAPI, Request, Depends, BackgroundTasks, HTTPException, Header
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from .config import Settings
from .db import connect as default_connect
from . import service, auth, n8n, ai


def create_app(settings=None, connect=None, post=None, llm=None):
    settings = settings or Settings()
    open_conn = connect or (lambda: default_connect(settings))
    send = post or n8n.default_post
    app = FastAPI(title="HealAfrica Intelligence API", docs_url=None, redoc_url=None)
    if settings.allowed_origins:
        app.add_middleware(CORSMiddleware, allow_origins=settings.allowed_origins, allow_methods=["GET", "POST", "PATCH"],
                           allow_headers=["Content-Type", "Authorization"])
    hits = defaultdict(deque)

    def limited(request: Request):
        ip = (request.headers.get("x-forwarded-for", "").split(",")[0].strip()) or (request.client.host if request.client else "?")
        now, q = time.time(), hits[ip]
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= settings.rate_limit_per_minute:
            raise HTTPException(429, "rate_limited")
        q.append(now)

    def internal(x_internal_key: str = Header(default="")):
        if not settings.internal_key or not hmac.compare_digest(x_internal_key, settings.internal_key):
            raise HTTPException(401, "unauthorised")

    def staff(authorization: str = Header(default="")):
        uid = auth.verify_token(settings, authorization.removeprefix("Bearer ").strip())
        if not uid:
            raise HTTPException(401, "unauthorised")
        return uid

    def get_llm():
        return llm or ai.OpenAILLM(settings.openai_model)

    @app.exception_handler(service.ApiError)
    async def api_error(_, e: service.ApiError):
        return JSONResponse({"error": e.detail}, status_code=e.status)

    @app.get("/health")
    def health():
        return {"ok": True}

    # ---------------- public ----------------
    @app.get("/api/campaigns/{slug}")
    def campaign(slug: str, request: Request):
        limited(request)
        with open_conn() as conn:
            return service.public_form(conn, slug)

    @app.post("/api/campaigns/{slug}/registrations", status_code=201)
    async def register(slug: str, request: Request, bg: BackgroundTasks):
        limited(request)
        try:
            body = await request.json()
        except Exception:
            raise service.ApiError(422, {"body": "invalid_json"})
        if not isinstance(body, dict):
            raise service.ApiError(422, {"body": "invalid_json"})
        if body.get("website"):                     # honeypot: bots fill the hidden field. Pretend it worked, store nothing.
            return {"reference": "HA-000000-XXXXX", "status": "received"}
        with open_conn() as conn:
            out = service.intake(conn, slug, body)
        if out["run_id"]:
            bg.add_task(service.trigger_run, settings, open_conn, send, out["run_id"])   # after the response, so a slow n8n never delays the person
        return {"reference": out["reference"], "status": out["status"]}

    # ---------------- internal, for n8n ----------------
    @app.post("/internal/runs/{run_id}/assess", dependencies=[Depends(internal)])
    def assess(run_id: str):
        with open_conn() as conn:
            return service.run_assessment(conn, get_llm(), run_id)

    @app.post("/internal/programmes/{programme_id}/matches/run", dependencies=[Depends(internal)])
    def match(programme_id: str, body: dict | None = None):
        with open_conn() as conn:
            return service.run_matching(conn, programme_id, (body or {}).get("models"), float((body or {}).get("min_score", 40)))

    @app.post("/internal/runs/retry", dependencies=[Depends(internal)])
    def retry():
        return {"retriggered": service.retry_failed(settings, open_conn, send)}

    @app.post("/internal/runs/{run_id}/failed", dependencies=[Depends(internal)])
    def failed(run_id: str, body: dict | None = None):
        with open_conn() as conn:
            conn.execute("update automation_runs set status=case when attempts+1>=%s then 'dead' else 'failed' end, attempts=attempts+1, last_error=%s where id=%s",
                         (settings.max_attempts, str((body or {}).get("error", "workflow_error"))[:300], run_id))
            conn.commit()
        return {"ok": True}

    @app.get("/internal/runs/{run_id}/notification", dependencies=[Depends(internal)])
    def notification(run_id: str):
        """What n8n needs to send the confirmation email. Contact details go back to n8n only here, and only if the person agreed to contact."""
        with open_conn() as conn:
            r = conn.execute("""select p.email, p.preferred_language as lang, r.reference, c.name->>'en' as programme,
                                       exists (select 1 from consents k where k.registration_id=r.id and k.purpose='contact' and k.given) as contact_ok
                                from automation_runs a join registrations r on r.id=a.registration_id join participants p on p.id=r.participant_id
                                join campaigns c on c.id=r.campaign_id where a.id=%s""", (run_id,)).fetchone()
        if not r:
            raise service.ApiError(404, "run_not_found")
        return {"send": bool(r["contact_ok"] and r["email"]), "email": r["email"] if r["contact_ok"] else None,
                "language": r["lang"] or "en", "reference": r["reference"], "programme": r["programme"]}

    # ---------------- admin, every query runs as the staff member ----------------
    def run_as(uid, fn):
        with open_conn() as conn:
            auth.as_user(conn, uid)
            try:
                return fn(conn)
            except HTTPException:
                raise
            except Exception as e:
                msg = str(e)
                if "row-level security" in msg or "permission denied" in msg:
                    raise HTTPException(403, "forbidden")
                if "not approved" in msg or "must accept" in msg:
                    raise HTTPException(409, msg.splitlines()[0])
                raise

    def log(conn, uid, action, entity, entity_id, detail=None):
        conn.execute("insert into activity_logs(actor,action,entity,entity_id,detail) values (%s,%s,%s,%s,%s)", (uid, action, entity, str(entity_id), json.dumps(detail or {})))

    @app.get("/admin/registrations")
    def list_regs(programme_id: str | None = None, uid: str = Depends(staff)):
        def f(conn):
            rows = conn.execute("""select r.id, r.reference, r.status, r.submitted_at, c.slug as campaign, p.full_name, p.country_code
                                   from registrations r join campaigns c on c.id=r.campaign_id join participants p on p.id=r.participant_id
                                   where (%s::uuid is null or c.programme_id=%s::uuid) order by r.submitted_at desc limit 200""", (programme_id, programme_id)).fetchall()
            return {"items": rows}
        return run_as(uid, f)

    @app.get("/admin/registrations/{rid}")
    def reg_detail(rid: str, uid: str = Depends(staff)):
        def f(conn):
            r = conn.execute("select r.*, p.full_name, p.email, p.phone, p.country_code, p.city from registrations r join participants p on p.id=r.participant_id where r.id=%s", (rid,)).fetchone()
            if not r:
                raise HTTPException(404, "not_found")
            a = conn.execute("select id, output, evidence, review_state, created_at from ai_assessments where registration_id=%s order by created_at desc", (rid,)).fetchall()
            rec = conn.execute("select id, pathway, explanation, evidence, status from recommendations where registration_id=%s", (rid,)).fetchall()
            log(conn, uid, "registration.viewed", "registration", rid)
            conn.commit()
            return {"registration": r, "assessments": a, "recommendations": rec}
        return run_as(uid, f)

    @app.patch("/admin/recommendations/{rec_id}")
    def decide_rec(rec_id: str, body: dict, uid: str = Depends(staff)):
        if body.get("status") not in ("confirmed", "corrected", "dismissed"):
            raise HTTPException(422, "invalid_status")
        def f(conn):
            n = conn.execute("update recommendations set status=%s, decided_by=%s where id=%s", (body["status"], uid, rec_id)).rowcount
            if not n:
                raise HTTPException(403, "forbidden")
            log(conn, uid, "recommendation." + body["status"], "recommendation", rec_id)
            conn.commit()
            return {"ok": True}
        return run_as(uid, f)

    @app.get("/admin/suggestions")
    def list_sugg(programme_id: str | None = None, uid: str = Depends(staff)):
        def f(conn):
            rows = conn.execute("""select s.id, s.model, s.score, s.score_breakdown, s.explanation, s.constraints, s.status,
                       (select json_agg(json_build_object('participant_id', m.participant_id, 'role', m.role, 'consent', m.consent_status)) from connection_members m where m.suggestion_id=s.id) as members
                       from connection_suggestions s where (%s::uuid is null or s.programme_id=%s::uuid) order by s.score desc limit 200""", (programme_id, programme_id)).fetchall()
            return {"items": rows}
        return run_as(uid, f)

    @app.patch("/admin/suggestions/{sid}")
    def decide_sugg(sid: str, body: dict, uid: str = Depends(staff)):
        if body.get("status") not in ("approved", "rejected"):
            raise HTTPException(422, "invalid_status")
        def f(conn):
            n = conn.execute("update connection_suggestions set status=%s, decided_by=%s, decided_at=now() where id=%s", (body["status"], uid, sid)).rowcount
            if not n:
                raise HTTPException(403, "forbidden")
            log(conn, uid, "suggestion." + body["status"], "suggestion", sid)
            conn.commit()
            return {"ok": True}
        return run_as(uid, f)

    @app.patch("/admin/suggestions/{sid}/members/{pid}")
    def member_consent(sid: str, pid: str, body: dict, uid: str = Depends(staff)):
        """Staff record what the participant said (accepted or declined). Participants never log in."""
        if body.get("consent") not in ("accepted", "declined", "withdrawn"):
            raise HTTPException(422, "invalid_consent")
        def f(conn):
            n = conn.execute("update connection_members set consent_status=%s, consent_recorded_by=%s, consent_recorded_at=now() where suggestion_id=%s and participant_id=%s",
                             (body["consent"], uid, sid, pid)).rowcount
            if not n:
                raise HTTPException(403, "forbidden")
            log(conn, uid, "connection.consent_" + body["consent"], "suggestion", sid, {"participant": pid})
            conn.commit()
            return {"ok": True}
        return run_as(uid, f)

    @app.post("/admin/suggestions/{sid}/start")
    def start_rel(sid: str, uid: str = Depends(staff)):
        def f(conn):
            if not conn.execute("select 1 from connection_suggestions where id=%s", (sid,)).fetchone():
                raise HTTPException(403, "forbidden")
            conn.execute("insert into connection_relationships(suggestion_id) values (%s)", (sid,))   # the database refuses unless approved and all accepted
            log(conn, uid, "connection.started", "suggestion", sid)
            conn.commit()
            return {"ok": True}
        return run_as(uid, f)

    @app.get("/admin/insights/skills")
    def insights(uid: str = Depends(staff)):
        def f(conn):
            return {"items": conn.execute("select programme_id, country_code, skill, people from community_skill_counts order by people desc limit 200").fetchall()}
        return run_as(uid, f)

    @app.post("/admin/programmes/{programme_id}/matches/run")
    def admin_match(programme_id: str, uid: str = Depends(staff)):
        def f(conn):
            if not conn.execute("select has_perm_on('connections.manage', %s::uuid) as ok", (programme_id,)).fetchone()["ok"]:
                raise HTTPException(403, "forbidden")
            return True
        run_as(uid, f)
        with open_conn() as conn:            # the matching itself runs with service access; permission was checked above
            out = service.run_matching(conn, programme_id)
            log(conn, uid, "matching.run", "programme", programme_id, out); conn.commit()
        return out

    # ---------------- admin assistant: plain-language questions, answered by fixed, safe queries ----------------
    ASSIST_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["action", "group_by", "filters"],
                     "properties": {"action": {"type": "string", "enum": ["count", "list", "breakdown", "unsupported"]},
                                    "group_by": {"type": "string", "enum": ["none", "country", "gender", "age_range", "campaign", "status"]},
                                    "filters": {"type": "object", "additionalProperties": False, "required": ["country", "gender", "age_range", "campaign", "status"],
                                                "properties": {k: {"type": "string"} for k in ("country", "gender", "age_range", "campaign", "status")}}}}
    ASSIST_SYSTEM = ("You turn a HealAfrica staff question about registrations into one query plan. Actions: count, list, breakdown (needs group_by), "
                     "unsupported (anything else, including questions about one named person's private details or anything not about registrations). "
                     "Use empty string for filters that were not asked for. country is an ISO 2-letter code, gender is female, male or na, age_range looks like 25_34, "
                     "status is received, in_review, reviewed or withdrawn. Never invent filters.")
    COL = {"country": "p.country_code", "gender": "r.answers->>'gender'", "age_range": "r.answers->>'age_range'", "campaign": "c.slug", "status": "r.status"}

    @app.post("/admin/assistant")
    def assistant(body: dict, uid: str = Depends(staff)):
        q = str(body.get("question", ""))[:500].strip()
        if not q:
            raise HTTPException(422, "question_required")
        try:
            plan = get_llm().complete_json(ASSIST_SYSTEM, q, ASSIST_SCHEMA)
        except Exception:
            raise HTTPException(502, "ai_unavailable")
        if plan.get("action") not in ("count", "list", "breakdown"):
            return {"answered": False, "message": "I can count, list or break down registrations by country, gender, age group, programme or status."}
        where, args = [], []
        for k, v in (plan.get("filters") or {}).items():
            if k in COL and v:
                where.append(f"{COL[k]} = %s"); args.append(v)
        w = (" where " + " and ".join(where)) if where else ""
        frm = "from registrations r join campaigns c on c.id=r.campaign_id join participants p on p.id=r.participant_id" + w
        def f(conn):
            if plan["action"] == "count":
                rows = conn.execute("select count(*) as total " + frm, args).fetchall()
            elif plan["action"] == "breakdown" and plan.get("group_by") in COL:
                col = COL[plan["group_by"]]
                rows = conn.execute(f"select coalesce({col},'unknown') as {plan['group_by']}, count(*) as total " + frm + " group by 1 order by 2 desc limit 50", args).fetchall()
            else:
                rows = conn.execute("select r.reference, c.slug as campaign, p.full_name, p.country_code, r.status " + frm + " order by r.submitted_at desc limit 50", args).fetchall()
            log(conn, uid, "assistant.query", "registration", "-", {"plan": plan})
            conn.commit()
            return rows
        rows = run_as(uid, f)
        return {"answered": True, "interpreted_as": plan, "rows": rows}

    return app


app = None
def get_app():
    global app
    if app is None:
        app = create_app()
    return app
