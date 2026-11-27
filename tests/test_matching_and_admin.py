import uuid, pytest
from conftest import make_answers, body, token, INTERNAL
from app import matching

PROG_SQL = "select programme_id from campaigns where slug='community-registration'"


def reg(client, email, country="TG", contact=True, **over):
    a = make_answers(client, "community-registration", country=country, email=email, phone="+2" + str(abs(hash(email)))[:11], **over)
    r = client.post("/api/campaigns/community-registration/registrations", json=body(a, contact=contact))
    assert r.status_code == 201, r.text
    return a


def mentor(client, email, **kw):
    return reg(client, email, skills=["business", "money"], share_knowledge="yes", mentor_open="one", support_areas=["none"], languages=["en"],
               availability=["weekend"], channels=["whatsapp"], hours="3_5", **kw)


def mentee(client, email, **kw):
    return reg(client, email, skills=["speaking"], share_knowledge="no", support_areas=["start_biz", "money"], mentor_wish="yes", languages=["en"],
               availability=["weekend"], channels=["whatsapp"], **kw)


# ---------- pure matching ----------
def P(i, **kw):
    return matching.Person(id=i, contact_ok=True, **kw)


def test_score_is_explainable_and_sums_to_documented_parts():
    g = P("g", offers={"business", "money"}, languages={"en"}, availability={"weekend"}, channels={"whatsapp"}, country="TG", hours="3_5", can_mentor=True)
    t = P("t", wants={"business", "money"}, languages={"en"}, availability={"weekend"}, channels={"whatsapp"}, country="TG", wants_mentor=True)
    parts, reasons = matching.score_direction(g, t)
    assert parts == {"skills_fit": 40, "topic_interest": 0.0, "language": 15, "availability": 10.0, "channel": 5, "location": 10, "time_commitment": 5}
    assert sum(parts.values()) == 85 and reasons


def test_no_contact_consent_means_no_suggestion():
    g = P("g", offers={"business"}, can_mentor=True, languages={"en"})
    t = P("t", wants={"business"}, wants_mentor=True, languages={"en"})
    assert matching.compute([g, t], "professional_mentorship", min_score=0)
    t.contact_ok = False
    assert matching.compute([g, t], "professional_mentorship", min_score=0) == []


def test_two_minors_are_never_paired_as_mentor_and_mentee():
    g = P("g", offers={"business"}, can_mentor=True, is_minor=True)
    t = P("t", wants={"business"}, wants_mentor=True, is_minor=True)
    assert matching.compute([g, t], "youth_mentorship", min_score=0) == []
    g.is_minor = False
    assert matching.compute([g, t], "youth_mentorship", min_score=0)


def test_matching_is_not_gendered_or_country_bound():
    g = P("g", offers={"business"}, can_mentor=True, country="KE", region="East Africa")
    t = P("t", wants={"business"}, wants_mentor=True, country="NG", region="West Africa")
    m = matching.compute([g, t], "professional_mentorship", min_score=0)
    assert m and m[0].breakdown["location"] == 0       # different regions still allowed, only scored lower


# ---------- matching through the database ----------
def test_matching_run_creates_suggestions_once(client, conn):
    mentor(client, "m@example.com", country="KE"); mentee(client, "t@example.com", country="NG")
    pid = conn.execute(PROG_SQL).fetchone()["programme_id"]
    out = client.post(f"/internal/programmes/{pid}/matches/run", headers=INTERNAL, json={"models": ["professional_mentorship"]}).json()
    assert out["suggestions_created"] == 1 and out["people_considered"] == 2
    again = client.post(f"/internal/programmes/{pid}/matches/run", headers=INTERNAL, json={"models": ["professional_mentorship"]}).json()
    assert again["suggestions_created"] == 0
    s = conn.execute("select status, explanation from connection_suggestions").fetchone()
    assert s["status"] == "suggested" and "out of 100" in s["explanation"]
    assert conn.execute("select count(*) n from connection_relationships").fetchone()["n"] == 0   # nothing starts by itself


def test_person_without_contact_consent_is_excluded(client, conn):
    mentor(client, "m2@example.com"); mentee(client, "t2@example.com", contact=False)
    pid = conn.execute(PROG_SQL).fetchone()["programme_id"]
    out = client.post(f"/internal/programmes/{pid}/matches/run", headers=INTERNAL, json={"models": ["professional_mentorship"]}).json()
    assert out["suggestions_created"] == 0


# ---------- admin access, enforced by the database ----------
ADMINS = {"reviewer": "00000000-0000-0000-0000-0000000000e1", "analyst": "00000000-0000-0000-0000-0000000000e2",
          "youth_admin": "00000000-0000-0000-0000-0000000000e3", "manager": "00000000-0000-0000-0000-0000000000e4",
          "super": "00000000-0000-0000-0000-0000000000e5", "nobody": "00000000-0000-0000-0000-0000000000e6"}


@pytest.fixture()
def staff(conn):
    yp = conn.execute("select programme_id from campaigns where slug='youth-leadership'").fetchone()["programme_id"]
    for k, uid in ADMINS.items():
        conn.execute("insert into admin_users values (%s,%s,true)", (uid, k))
    conn.execute("insert into admin_user_roles(user_id,role_key,programme_id) values (%s,'reviewer',null),(%s,'analyst',null),(%s,'programme_admin',%s),(%s,'community_manager',null),(%s,'super_admin',null)",
                 (ADMINS["reviewer"], ADMINS["analyst"], ADMINS["youth_admin"], yp, ADMINS["manager"], ADMINS["super"]))


def auth(settings, who):
    return {"Authorization": "Bearer " + token(settings, ADMINS[who])}


def seed_two_programmes(client, conn, llm):
    reg(client, "gen@example.com")
    a = make_answers(client, "youth-leadership", country="KE", email="yy@example.com", phone="+254722222222")
    client.post("/api/campaigns/youth-leadership/registrations", json=body(a))
    for r in conn.execute("select id from automation_runs").fetchall():
        client.post(f"/internal/runs/{r['id']}/assess", headers=INTERNAL)


def test_admin_endpoints_reject_missing_bad_and_expired_tokens(client, settings, staff):
    assert client.get("/admin/registrations").status_code == 401
    assert client.get("/admin/registrations", headers={"Authorization": "Bearer junk"}).status_code == 401
    assert client.get("/admin/registrations", headers={"Authorization": "Bearer " + token(settings, ADMINS["super"], exp=1)}).status_code == 401


def test_staff_see_only_what_their_role_allows(client, conn, settings, llm, staff):
    seed_two_programmes(client, conn, llm)
    n = lambda who: len(client.get("/admin/registrations", headers=auth(settings, who)).json()["items"])
    assert n("super") == 2 and n("reviewer") == 2 and n("analyst") == 0 and n("youth_admin") == 1 and n("nobody") == 0
    assert n("manager") == 2     # community managers read participants and manage connections


def test_analyst_cannot_read_assessments_but_reviewer_can(client, conn, settings, llm, staff):
    seed_two_programmes(client, conn, llm)
    rid = conn.execute("select id from registrations limit 1").fetchone()["id"]
    assert client.get(f"/admin/registrations/{rid}", headers=auth(settings, "analyst")).status_code == 404
    d = client.get(f"/admin/registrations/{rid}", headers=auth(settings, "reviewer")).json()
    assert d["assessments"] and d["recommendations"]


def test_programme_admin_cannot_open_another_programmes_registration(client, conn, settings, llm, staff):
    seed_two_programmes(client, conn, llm)
    gid = conn.execute("select r.id from registrations r join campaigns c on c.id=r.campaign_id where c.slug='community-registration'").fetchone()["id"]
    assert client.get(f"/admin/registrations/{gid}", headers=auth(settings, "youth_admin")).status_code == 404


def test_reviewer_can_confirm_pathway_analyst_cannot(client, conn, settings, llm, staff):
    seed_two_programmes(client, conn, llm)
    rec = conn.execute("select id from recommendations limit 1").fetchone()["id"]
    assert client.patch(f"/admin/recommendations/{rec}", headers=auth(settings, "analyst"), json={"status": "confirmed"}).status_code == 403
    assert client.patch(f"/admin/recommendations/{rec}", headers=auth(settings, "reviewer"), json={"status": "confirmed"}).status_code == 200
    assert conn.execute("select status from recommendations where id=%s", (rec,)).fetchone()["status"] == "confirmed"
    assert conn.execute("select count(*) n from activity_logs where action='recommendation.confirmed'").fetchone()["n"] == 1


def test_connection_cannot_start_until_approved_and_everyone_accepted(client, conn, settings, staff):
    mentor(client, "ma@example.com"); mentee(client, "te@example.com")
    pid = conn.execute(PROG_SQL).fetchone()["programme_id"]
    client.post(f"/internal/programmes/{pid}/matches/run", headers=INTERNAL, json={"models": ["professional_mentorship"]})
    sid = conn.execute("select id from connection_suggestions").fetchone()["id"]
    H = auth(settings, "manager")
    assert client.post(f"/admin/suggestions/{sid}/start", headers=H).status_code == 409          # not approved
    assert client.patch(f"/admin/suggestions/{sid}", headers=H, json={"status": "approved"}).status_code == 200
    assert client.post(f"/admin/suggestions/{sid}/start", headers=H).status_code == 409          # nobody accepted yet
    for m in conn.execute("select participant_id from connection_members").fetchall():
        assert client.patch(f"/admin/suggestions/{sid}/members/{m['participant_id']}", headers=H, json={"consent": "accepted"}).status_code == 200
    assert client.post(f"/admin/suggestions/{sid}/start", headers=H).status_code == 200
    assert conn.execute("select count(*) n from connection_relationships").fetchone()["n"] == 1


def test_a_decline_blocks_the_relationship(client, conn, settings, staff):
    mentor(client, "mb@example.com"); mentee(client, "tb@example.com")
    pid = conn.execute(PROG_SQL).fetchone()["programme_id"]
    client.post(f"/internal/programmes/{pid}/matches/run", headers=INTERNAL, json={"models": ["professional_mentorship"]})
    sid = conn.execute("select id from connection_suggestions").fetchone()["id"]
    H = auth(settings, "manager")
    client.patch(f"/admin/suggestions/{sid}", headers=H, json={"status": "approved"})
    ms = [m["participant_id"] for m in conn.execute("select participant_id from connection_members").fetchall()]
    client.patch(f"/admin/suggestions/{sid}/members/{ms[0]}", headers=H, json={"consent": "accepted"})
    client.patch(f"/admin/suggestions/{sid}/members/{ms[1]}", headers=H, json={"consent": "declined"})
    assert client.post(f"/admin/suggestions/{sid}/start", headers=H).status_code == 409


def test_reviewer_cannot_manage_connections(client, conn, settings, staff):
    mentor(client, "mc@example.com"); mentee(client, "tc@example.com")
    pid = conn.execute(PROG_SQL).fetchone()["programme_id"]
    client.post(f"/internal/programmes/{pid}/matches/run", headers=INTERNAL, json={"models": ["professional_mentorship"]})
    sid = conn.execute("select id from connection_suggestions").fetchone()["id"]
    assert client.get("/admin/suggestions", headers=auth(settings, "reviewer")).json()["items"] == []
    assert client.patch(f"/admin/suggestions/{sid}", headers=auth(settings, "reviewer"), json={"status": "approved"}).status_code == 403
    assert client.post(f"/admin/programmes/{pid}/matches/run", headers=auth(settings, "reviewer")).status_code == 403
    assert client.post(f"/admin/programmes/{pid}/matches/run", headers=auth(settings, "manager")).status_code == 200


def test_insights_show_only_groups_of_five_or_more(client, conn, settings, staff):
    for i in range(5):
        reg(client, f"grp{i}@example.com", skills=["digital"])
    reg(client, "lonely@example.com", skills=["farming"])
    items = client.get("/admin/insights/skills", headers=auth(settings, "analyst")).json()["items"]
    skills = {i["skill"]: i["people"] for i in items}
    assert any("igital" in k for k in skills) and not any("arming" in k for k in skills)
    assert client.get("/admin/insights/skills", headers=auth(settings, "nobody")).json()["items"] == []


def test_assistant_answers_with_safe_queries_under_role_limits(client, conn, settings, llm, staff):
    reg(client, "a1@example.com", country="TG", gender="female"); reg(client, "a2@example.com", country="KE", gender="male")
    llm.complete_json = lambda s, u, sch: {"action": "count", "group_by": "none", "filters": {"country": "KE", "gender": "", "age_range": "", "campaign": "", "status": ""}}
    r = client.post("/admin/assistant", headers=auth(settings, "reviewer"), json={"question": "How many men registered from Kenya?"}).json()
    assert r["answered"] and r["rows"][0]["total"] == 1
    assert client.post("/admin/assistant", headers=auth(settings, "analyst"), json={"question": "x"}).json()["rows"][0]["total"] == 0   # analyst cannot see registrations
    llm.complete_json = lambda s, u, sch: {"action": "breakdown", "group_by": "country; drop table participants", "filters": {"country": "", "gender": "", "age_range": "", "campaign": "", "status": ""}}
    out = client.post("/admin/assistant", headers=auth(settings, "reviewer"), json={"question": "x"}).json()
    assert out["rows"] and conn.execute("select count(*) n from participants").fetchone()["n"] == 2     # injected text never reaches SQL
    llm.complete_json = lambda s, u, sch: {"action": "unsupported", "group_by": "none", "filters": {k: "" for k in ("country", "gender", "age_range", "campaign", "status")}}
    assert client.post("/admin/assistant", headers=auth(settings, "reviewer"), json={"question": "tell me secrets"}).json()["answered"] is False


def test_new_style_supabase_logins_are_accepted(settings, monkeypatch):
    import jwt, time
    from cryptography.hazmat.primitives.asymmetric import ec
    from app import auth
    key = ec.generate_private_key(ec.SECP256R1())
    settings.supabase_url = "https://example.supabase.co"
    monkeypatch.setattr(auth, "_jwks_signing_key", lambda s, t: key.public_key())
    good = jwt.encode({"sub": "u1", "aud": "authenticated", "exp": int(time.time()) + 60}, key, algorithm="ES256", headers={"kid": "k"})
    assert auth.verify_token(settings, good) == "u1"
    other = ec.generate_private_key(ec.SECP256R1())
    bad = jwt.encode({"sub": "u1", "aud": "authenticated", "exp": int(time.time()) + 60}, other, algorithm="ES256", headers={"kid": "k"})
    assert auth.verify_token(settings, bad) is None
    assert auth.verify_token(settings, jwt.encode({"sub": "u1", "aud": "authenticated", "exp": int(time.time()) + 60}, "x" * 40, algorithm="HS256")) is None   # forged HS256 is refused when no secret is set
