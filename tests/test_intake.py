import uuid
from conftest import make_answers, body, INTERNAL


def post(client, slug, answers, **kw):
    return client.post(f"/api/campaigns/{slug}/registrations", json=body(answers, **kw))


def test_public_form_has_age_group_and_gender_for_every_programme(client):
    for slug in ("community-registration", "community-volunteers", "youth-leadership"):
        f = client.get(f"/api/campaigns/{slug}").json()
        keys = {q["key"] for s in f["sections"] for q in s["questions"]}
        assert {"age_range", "gender"} <= keys
        genders = next(q for s in f["sections"] for q in s["questions"] if q["key"] == "gender")["options"]
        assert {"female", "male"} <= {o["v"] for o in genders}


def test_togo_adult_registration_returns_only_reference_and_status(client, conn):
    a = make_answers(client, "community-registration", country="TG", gender="female")
    r = post(client, "community-registration", a)
    assert r.status_code == 201, r.text
    assert set(r.json()) == {"reference", "status"}           # nothing about assessment, pathway or match ever returned
    assert conn.execute("select count(*) n from registrations").fetchone()["n"] == 1
    assert conn.execute("select count(*) n from consents").fetchone()["n"] == 2


def test_man_in_kenya_and_nigerian_volunteer_both_work_in_a_general_programme(client, conn):
    ke = make_answers(client, "community-registration", country="KE", gender="male", email="ke@example.com", phone="+254700000001")
    ng = make_answers(client, "community-volunteers", country="NG", gender="male", email="ng@example.com", phone="+2348000000001")
    assert post(client, "community-registration", ke).status_code == 201
    assert post(client, "community-volunteers", ng).status_code == 201
    assert conn.execute("select count(distinct campaign_id) n from registrations").fetchone()["n"] == 2


def test_youth_programme_restricts_countries(client):
    a = make_answers(client, "youth-leadership", country="KE")
    assert post(client, "youth-leadership", a).status_code == 201
    bad = make_answers(client, "youth-leadership", country="KE", email="x2@example.com", phone="+254700000009")
    bad["country"] = "TG"
    r = post(client, "youth-leadership", bad)
    assert r.status_code == 422 and r.json()["error"]["country"] == "country_not_allowed"


def test_under_18_needs_guardian_agreement(client):
    a = make_answers(client, "youth-leadership", country="KE", age_range="15_17")
    a.pop("guardian", None)
    r = post(client, "youth-leadership", a)
    assert r.status_code == 422 and "guardian" in r.json()["error"]
    a["guardian"] = "yes"
    assert post(client, "youth-leadership", a).status_code == 201


def test_adult_only_programme_refuses_a_minor_age_group(client):
    a = make_answers(client, "community-registration", age_range="15_17")
    r = post(client, "community-registration", a)
    assert r.status_code == 422


def test_server_validation_catches_what_the_browser_could_skip(client):
    a = make_answers(client, "community-registration")
    a["email"] = "not-an-email"; a["surprise"] = "x"
    r = post(client, "community-registration", a)
    assert r.status_code == 422
    e = r.json()["error"]
    assert e["email"] == "invalid_email" and e["surprise"] == "unknown_question"


def test_processing_consent_is_required(client):
    a = make_answers(client, "community-registration")
    assert post(client, "community-registration", a, consent=False).status_code == 422


def test_same_submission_id_twice_writes_once(client, conn):
    a = make_answers(client, "community-registration")
    sid = str(uuid.uuid4())
    r1, r2 = post(client, "community-registration", a, sid=sid), post(client, "community-registration", a, sid=sid)
    assert r1.json()["reference"] == r2.json()["reference"]
    assert conn.execute("select count(*) n from registrations").fetchone()["n"] == 1
    assert conn.execute("select count(*) n from automation_runs").fetchone()["n"] == 1


def test_same_person_in_two_programmes_is_one_identity(client, conn):
    a = make_answers(client, "community-registration", email="same@example.com", phone="+22890001111")
    b = make_answers(client, "community-volunteers", email="Same@Example.com", phone="+22890001111")
    post(client, "community-registration", a); post(client, "community-volunteers", b)
    assert conn.execute("select count(*) n from participants").fetchone()["n"] == 1
    assert conn.execute("select count(*) n from registrations").fetchone()["n"] == 2


def test_resubmitting_the_same_programme_updates_instead_of_duplicating(client, conn):
    a = make_answers(client, "community-registration", email="again@example.com", phone="+22890002222")
    r1 = post(client, "community-registration", a)
    r2 = post(client, "community-registration", a)
    assert r1.json()["reference"] == r2.json()["reference"]
    assert conn.execute("select count(*) n from registrations").fetchone()["n"] == 1


def test_honeypot_stores_nothing(client, conn):
    a = make_answers(client, "community-registration")
    b = body(a); b["website"] = "http://spam"
    assert client.post("/api/campaigns/community-registration/registrations", json=b).status_code == 201
    assert conn.execute("select count(*) n from registrations").fetchone()["n"] == 0


def test_unknown_campaign_is_404(client):
    assert client.get("/api/campaigns/nope").status_code == 404


def test_closed_campaign_refuses(client, conn):
    a = make_answers(client, "community-volunteers")
    conn.execute("update campaigns set status='closed' where slug='community-volunteers'")
    r = post(client, "community-volunteers", a)
    conn.execute("update campaigns set status='open' where slug='community-volunteers'")
    assert r.status_code == 409
    assert client.get("/api/campaigns/community-volunteers").status_code == 200


def test_profile_entries_are_dated_and_evolving(client, conn):
    a = make_answers(client, "community-registration", email="p@example.com", phone="+22890003333")
    post(client, "community-registration", a)
    rows = conn.execute("select kind, valid_to from profile_entries").fetchall()
    assert rows and all(r["valid_to"] is None for r in rows)
    post(client, "community-registration", dict(a, goal_12m="A new goal"))
    old = conn.execute("select count(*) n from profile_entries where valid_to is not null").fetchone()["n"]
    assert old == len(rows)          # old entries are closed, not deleted


def test_rate_limit(settings, n8n_fake, llm):
    from app.main import create_app
    from app.db import connect
    from fastapi.testclient import TestClient
    settings.rate_limit_per_minute = 3
    c = TestClient(create_app(settings, connect=lambda: connect(settings), post=n8n_fake, llm=llm))
    codes = [c.get("/api/campaigns/community-registration").status_code for _ in range(5)]
    assert codes[:3] == [200] * 3 and codes[3] == 429
