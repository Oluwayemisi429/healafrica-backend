import json, os, subprocess, uuid, pathlib
import psycopg, pytest
from psycopg.rows import dict_row
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parents[2]
ADMIN_URL = os.environ.get("TEST_ADMIN_URL", "postgresql://postgres:test@127.0.0.1:5432/postgres")
DB_URL = ADMIN_URL.rsplit("/", 1)[0] + "/hai_test"

STUBS = """
do $$ begin
  if not exists (select 1 from pg_roles where rolname='anon') then create role anon nologin; end if;
  if not exists (select 1 from pg_roles where rolname='authenticated') then create role authenticated nologin; end if;
  if not exists (select 1 from pg_roles where rolname='service_role') then create role service_role nologin bypassrls; end if;
end $$;
create schema auth;
create function auth.uid() returns uuid language sql stable as $$ select nullif(current_setting('request.jwt.claim.sub', true),'')::uuid $$;
grant usage on schema auth to anon, authenticated; grant execute on function auth.uid() to anon, authenticated;
grant usage on schema public to anon, authenticated, service_role;
"""
TABLES = ("connection_relationships, connection_members, connection_suggestions, recommendations, ai_assessments, profile_entries, consents, "
          "internal_notes, automation_runs, registrations, participants, admin_user_roles, admin_users, activity_logs")


@pytest.fixture(scope="session")
def db_url():
    with psycopg.connect(ADMIN_URL, autocommit=True) as c:
        c.execute("drop database if exists hai_test with (force)")
        c.execute("create database hai_test")
    run = lambda *a: subprocess.run(["psql", DB_URL, "-v", "ON_ERROR_STOP=1", "-q", *a], check=True, capture_output=True)
    with psycopg.connect(DB_URL, autocommit=True) as c:
        c.execute(STUBS)
    run("-f", str(ROOT / "db" / "healafrica_schema.sql"))
    with psycopg.connect(DB_URL, autocommit=True) as c:
        c.execute("grant all on all tables in schema public to service_role")
    from app.seed import seed
    with psycopg.connect(DB_URL, row_factory=dict_row) as c:
        seed(c, json.load(open(ROOT / "db" / "campaigns.json")))
    return DB_URL


@pytest.fixture()
def conn(db_url):
    with psycopg.connect(db_url, row_factory=dict_row, autocommit=True) as c:
        c.execute(f"truncate {TABLES} cascade")
        yield c


class FakeN8n:
    def __init__(self):
        self.calls, self.fail = [], False

    def __call__(self, url, headers, body):
        self.calls.append((url, headers, body))
        if self.fail:
            raise ConnectionError("n8n is down")
        return 200


class FakeLLM:
    name = "fake-model"

    def __init__(self):
        self.prompts, self.fail, self.extra_bad_point = [], False, False

    def complete_json(self, system, user, schema):
        self.prompts.append(user)
        if self.fail:
            raise RuntimeError("model unavailable")
        keys = [ln.split(":", 1)[0] for ln in user.splitlines() if ":" in ln and ln.split(":", 1)[0].isidentifier()]
        use = [k for k in ("skills", "goal_12m", "support_areas") if k in keys][:2] or keys[:1]
        out = {"summary": {"point": "Offers a clear set of skills", "evidence": use},
               "strengths": [{"point": "Has skills to share", "evidence": use}],
               "contribution_areas": [], "development_needs": [],
               "mentorship_capacity": {"level": "possible", "point": "Wants to share skills", "evidence": use},
               "pathways": [{"pathway": "emerging_contributor", "explanation": "Early in the journey", "evidence": use}],
               "data_gaps": []}
        if self.extra_bad_point:
            out["strengths"].append({"point": "Invented claim", "evidence": ["not_a_real_question"]})
            out["strengths"].append({"point": "No evidence at all", "evidence": []})
        return out


@pytest.fixture()
def n8n_fake():
    return FakeN8n()


@pytest.fixture()
def llm():
    return FakeLLM()


@pytest.fixture()
def settings(db_url):
    from app.config import Settings
    return Settings(database_url=db_url, internal_key="internal-secret", n8n_webhook_url="https://n8n.test/webhook/ha",
                    n8n_header_key="hdr", n8n_shared_secret="shared", jwt_secret="jwt-secret-for-tests-0123456789abcdef", rate_limit_per_minute=1000)


@pytest.fixture()
def client(settings, n8n_fake, llm):
    from app.main import create_app
    from app.db import connect
    app = create_app(settings, connect=lambda: connect(settings), post=n8n_fake, llm=llm)
    return TestClient(app)


INTERNAL = {"X-Internal-Key": "internal-secret"}


def token(settings, uid, **over):
    import jwt, time
    claims = {"sub": uid, "aud": "authenticated", "exp": int(time.time()) + 600, **over}
    return jwt.encode(claims, settings.jwt_secret, algorithm="HS256")


def make_answers(client, slug, country="TG", **over):
    """Fills every visible required question from the published form, so tests work for any programme."""
    from app import forms
    form = client.get(f"/api/campaigns/{slug}").json()
    qs = [dict(q, section=s["key"]) for s in form["sections"] for q in s["questions"]]
    qmap = {q["key"]: q for q in qs}
    a = {}
    for _ in range(4):
        for q in qs:
            if q["key"] in over:
                a[q["key"]] = over[q["key"]]; continue
            if not forms.visible(q, a, qmap) or not (q["required"] or q.get("group_key")):
                continue
            t, opts = q["type"], q.get("options") or []
            a[q["key"]] = {"text": "Sample text", "textarea": "Sample longer text", "email": "sample@example.com", "tel": "+22890000000", "country": country}.get(t)
            if t in ("select", "radio"):
                a[q["key"]] = next((o["v"] for o in opts if o["v"] not in ("15_17",)), opts[0]["v"])
            elif t == "multi":
                a[q["key"]] = [next(o["v"] for o in opts if not o.get("exclusive"))]
            if q.get("group_key") and not q["required"]:
                pass
    for k, v in over.items():
        a[k] = v
    a = {k: v for k, v in a.items() if v is not None}
    for _ in range(3):   # drop answers that became hidden after overrides
        a = {k: v for k, v in a.items() if forms.visible(qmap[k], a, qmap)}
    return a


def body(answers, sid=None, contact=True, consent=True):
    return {"client_submission_id": sid or str(uuid.uuid4()), "answers": answers,
            "consents": {"processing": {"given": consent, "version": "t1"}, "contact": {"given": contact, "version": "t1"}},
            "meta": {"language": "en", "timezone": "Africa/Lome"}}
