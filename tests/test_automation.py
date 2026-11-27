import json, time
from conftest import make_answers, body, INTERNAL
from app import n8n


def register(client, slug="community-registration", **over):
    a = make_answers(client, slug, **over)
    r = client.post(f"/api/campaigns/{slug}/registrations", json=body(a))
    assert r.status_code == 201, r.text
    return r.json()["reference"]


def run_of(conn):
    return conn.execute("select * from automation_runs order by created_at desc limit 1").fetchone()


def test_n8n_gets_ids_only_and_a_valid_signature(client, conn, n8n_fake, settings):
    register(client, email="private@example.com", full_name="Private Person")
    url, headers, raw = n8n_fake.calls[0]
    assert b"private@example.com" not in raw and b"Private Person" not in raw
    assert set(json.loads(raw)) == {"run_id", "registration_id", "programme_id", "campaign", "reference"}
    assert n8n.verify(settings.n8n_shared_secret, headers["X-HA-Timestamp"], raw, headers["X-HA-Signature"])
    assert not n8n.verify(settings.n8n_shared_secret, headers["X-HA-Timestamp"], raw + b" ", headers["X-HA-Signature"])
    assert not n8n.verify(settings.n8n_shared_secret, str(int(time.time()) - 4000), raw, n8n.sign(settings.n8n_shared_secret, str(int(time.time()) - 4000), raw))
    assert headers["X-N8N-Auth"] == "hdr" and run_of(conn)["status"] == "running"


def test_registration_survives_n8n_being_down_and_retry_recovers(client, conn, n8n_fake):
    n8n_fake.fail = True
    ref = register(client)
    assert conn.execute("select count(*) n from registrations where reference=%s", (ref,)).fetchone()["n"] == 1
    r = run_of(conn)
    assert r["status"] == "failed" and r["attempts"] == 1 and "n8n_error" in r["last_error"]
    conn.execute("update automation_runs set created_at = now() - interval '5 minutes'")
    n8n_fake.fail = False
    out = client.post("/internal/runs/retry", headers=INTERNAL).json()
    assert out["retriggered"] == 1 and run_of(conn)["status"] == "running"


def test_run_goes_dead_after_max_attempts(client, conn, n8n_fake, settings):
    n8n_fake.fail = True
    register(client)
    for _ in range(6):
        conn.execute("update automation_runs set created_at = now() - interval '5 minutes'")
        client.post("/internal/runs/retry", headers=INTERNAL)
    r = run_of(conn)
    assert r["status"] == "dead" and r["attempts"] == settings.max_attempts


def test_internal_endpoints_need_the_key(client):
    for path in ("/internal/runs/retry",):
        assert client.post(path).status_code == 401
        assert client.post(path, headers={"X-Internal-Key": "wrong"}).status_code == 401
    assert client.post("/internal/runs/00000000-0000-0000-0000-000000000000/assess").status_code == 401


def test_assessment_is_saved_for_staff_and_pathways_created(client, conn, llm):
    register(client)
    run = run_of(conn)
    out = client.post(f"/internal/runs/{run['id']}/assess", headers=INTERNAL).json()
    assert out["reused"] is False
    assert conn.execute("select count(*) n from ai_assessments").fetchone()["n"] == 1
    assert conn.execute("select pathway from recommendations").fetchone()["pathway"] == "emerging_contributor"
    assert run_of(conn)["status"] == "succeeded"
    again = client.post(f"/internal/runs/{run['id']}/assess", headers=INTERNAL).json()
    assert again["reused"] is True and conn.execute("select count(*) n from ai_assessments").fetchone()["n"] == 1


def test_ai_never_sees_identity_gender_or_age(client, conn, llm):
    register(client, full_name="Zed Unique", email="zed@example.com", gender="male", age_range="25_34")
    client.post(f"/internal/runs/{run_of(conn)['id']}/assess", headers=INTERNAL)
    p = llm.prompts[0]
    for secret in ("Zed Unique", "zed@example.com", "gender", "age_range", "Age group"):
        assert secret not in p
    assert "Programme:" in p and "Objectives:" in p     # the programme's own objectives are in the prompt


def test_unsupported_claims_are_dropped_before_saving(client, conn, llm):
    llm.extra_bad_point = True
    register(client)
    out = client.post(f"/internal/runs/{run_of(conn)['id']}/assess", headers=INTERNAL).json()
    assert out["dropped_unsupported_items"] == 2
    saved = conn.execute("select output from ai_assessments").fetchone()["output"]
    assert [s["point"] for s in saved["strengths"]] == ["Has skills to share"]


def test_ai_failure_keeps_the_registration_and_marks_the_run(client, conn, llm):
    llm.fail = True
    register(client)
    r = client.post(f"/internal/runs/{run_of(conn)['id']}/assess", headers=INTERNAL)
    assert r.status_code == 502
    assert conn.execute("select count(*) n from registrations").fetchone()["n"] == 1
    assert conn.execute("select count(*) n from ai_assessments").fetchone()["n"] == 0
    assert run_of(conn)["status"] == "failed"


def test_each_programme_uses_its_own_objectives(client, conn, llm):
    register(client, "youth-leadership", country="KE", email="y@example.com", phone="+254711111111")
    client.post(f"/internal/runs/{run_of(conn)['id']}/assess", headers=INTERNAL)
    assert "leadership potential" in llm.prompts[-1] and "safeguarding" in llm.prompts[-1]
    register(client, "community-volunteers", email="v@example.com", phone="+22890004444")
    client.post(f"/internal/runs/{run_of(conn)['id']}/assess", headers=INTERNAL)
    assert "volunteers" in llm.prompts[-1].lower() and "safeguarding" not in llm.prompts[-1]


def test_notification_respects_contact_consent(client, conn):
    ref = register(client, email="n@example.com", phone="+22890005555")
    d = client.get(f"/internal/runs/{run_of(conn)['id']}/notification", headers=INTERNAL).json()
    assert d["send"] is True and d["email"] == "n@example.com" and d["reference"] == ref
    a = make_answers(client, "community-volunteers", email="no@example.com", phone="+22890006666")
    client.post("/api/campaigns/community-volunteers/registrations", json=body(a, contact=False))
    d2 = client.get(f"/internal/runs/{run_of(conn)['id']}/notification", headers=INTERNAL).json()
    assert d2["send"] is False and d2["email"] is None


def test_failed_callback_from_n8n_is_tracked(client, conn):
    register(client)
    rid = run_of(conn)["id"]
    client.post(f"/internal/runs/{rid}/failed", headers=INTERNAL, json={"error": "node X crashed"})
    r = run_of(conn)
    assert r["status"] == "failed" and r["last_error"] == "node X crashed"
