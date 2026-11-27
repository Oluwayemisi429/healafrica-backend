# HealAfrica Intelligence backend

FastAPI service, PostgreSQL (Supabase) and n8n. Built for any HealAfrica programme, audience, gender, age group and African country. Nothing in the code is specific to women, Togo or East Africa. The first rollout (about 600 women in Togo) is just the first data.

## What it does

1. **Registration.** The form is stored in the database (sections, questions, rules, countries, age limits). `POST /api/campaigns/{slug}/registrations` checks every answer on the server, saves the person and the registration in one transaction, then replies with a reference and a status only. Nothing about assessments, pathways or matches ever goes back to a participant.
2. **Identity is separate from programmes.** One person, one `participants` row, any number of registrations. Submitting twice updates, never duplicates. A repeated submission id writes nothing.
3. **n8n runs the steps after saving.** The API signs a call to n8n (ids only, no personal data). n8n then calls back to run the AI assessment, run matching and send a confirmation email. If n8n is down the registration is already safe and the run is marked `failed`. A schedule retries it, up to 4 times, then it is marked `dead` and an alert email goes out.
4. **AI assessment.** Each programme has its own objectives and criteria. The model receives answers only. Name, contact details, gender, age group, guardian, city and country are never sent. Every point it writes must cite real answer keys, and points without valid evidence are dropped before saving. Output is for staff only.
5. **Matching.** Plain Python, no AI. Scores are a sum of documented parts and each suggestion carries its explanation. A pair needs contact consent from both people, and a minor is never paired with another minor as mentor and mentee. The engine only suggests. An administrator approves, each person accepts, and the database refuses to start a relationship before both happened.
6. **Staff access.** Staff send their Supabase token. Every admin query runs as that person under row level security, so the database decides what they see, by role and by programme.
7. **Insights.** Skill counts appear only for groups of 5 or more people.

## Run it

```
pip install -r requirements.txt
cp .env.example .env     # fill it in, then export the values
psql "$DATABASE_URL" -f ../db/healafrica_schema.sql
python -m app.seed ../db/campaigns.json
uvicorn app.main:get_app --factory --port 8000
```

Or build the Dockerfile and deploy it anywhere that runs a container.

On Supabase the `anon`, `authenticated` and `service_role` roles and `auth.uid()` already exist. The schema creates the tables, policies and roles. Create your first staff user in Supabase Auth, add the same id to `admin_users`, and give it a row in `admin_user_roles` (for example `super_admin` with no programme).

## Connect the form

In the form file set `PORTAL.endpoint` to `https://YOUR-API/api/campaigns/{campaign}/registrations`. The form fills in the campaign id itself and shows the reference the API returns. Add the form address to `ALLOWED_ORIGINS`.

## Admin dashboard

`../admin/index.html` is one file. Host it anywhere static. At the top of the page set `API` (your FastAPI address) and, for email and password sign-in, `SUPABASE_URL` and `SUPABASE_ANON_KEY` (or define `window.HA_SETTINGS` before the script). Tabs: registrations with the internal AI assessment and pathway confirmation, connections (approve, record each person's answer, start), community insights, and a question box.

## n8n

Import the three files in `workflows/` (Workflows, Import from file).

- `process_registration.json`: webhook with header auth, signature check, assessment (3 tries), matching (3 tries), confirmation email only when the person agreed to be contacted, failures reported back to the API.
- `retry_failed_runs.json`: every 15 minutes asks the API to retry failed runs.
- `error_alert.json`: set it as the error workflow of the other two. It emails your team without personal data.

Before activating: edit the `Config` node (API address, emails), create the credentials named in the files (a header auth credential with name `X-N8N-Auth` and the value of `N8N_HEADER_KEY`, a header auth credential named `X-Internal-Key` with the value of `INTERNAL_API_KEY`, and your SMTP), and set the n8n environment variables `HA_SHARED_SECRET` (same as `N8N_SHARED_SECRET`) and `NODE_FUNCTION_ALLOW_BUILTIN=crypto`. `build_workflows.py` regenerates the files.

## Tests

```
createdb hai_test   # or set TEST_ADMIN_URL to a Postgres superuser URL
python -m pytest tests
```

The tests build a throwaway database from the real schema and seed, then cover registration across three programmes and different profiles, server validation, idempotency, n8n failure and retry, signature checks, the AI safeguards (with a fake model, no OpenAI call), matching rules, role and programme access, and the consent gate.

## Known limits

- The n8n workflow files were checked for structure and the signature maths was checked against the Python signer, but they have not been imported into a live n8n here. Expect to fix small node-version differences on import.
- Live OpenAI calls and real Supabase Auth tokens were not exercised. Tests use a fake model and locally signed tokens. Staff sign-in works with both kinds of Supabase project: new ones (set `SUPABASE_URL`) and older ones that use the legacy JWT secret (set `SUPABASE_JWT_SECRET`). The new-style path is tested with a locally generated key, not a real Supabase token.
- The rate limit is in memory, per process. Use a shared store if you run several copies.
- The admin dashboard (`../admin/index.html`) has been clicked through against the live API with a locally signed token. Sign-in with Supabase email and password is written but was not tried against a real Supabase project.
- The question box in the dashboard sends the question to the model, which can only choose from fixed read-only queries (count, list, breakdown by country, gender, age group, programme or status). It cannot write SQL.
- The matching topic map and weights in `app/matching.py` should be reviewed by the HealAfrica team.
