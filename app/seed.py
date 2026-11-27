"""Loads campaign definitions into the database. Run once per environment, and again when a form changes.
In production, administrators edit these tables through the registration builder instead."""
import json, sys
import pycountry
from .config import Settings
from .db import connect

PROFILE_KIND = {  # which answers feed the evolving participant profile
    "skills": "skill", "sectors": "experience", "education": "education", "achievement": "achievement",
    "teach_area": "contribution", "contributions": "contribution", "interests": "interest", "goal_12m": "goal",
    "support_areas": "need", "availability": "availability", "vol_areas": "contribution",
}
LANGS = {"en": "English", "fr": "French", "ee": "Ewe", "kbp": "Kabiye", "gej": "Mina", "ha": "Hausa", "yo": "Yoruba", "sw": "Swahili",
         "ar": "Arabic", "pt": "Portuguese", "am": "Amharic", "zu": "Zulu", "rw": "Kinyarwanda", "lg": "Luganda"}
REGIONS = {"West Africa": "BJ BF CV CI GM GH GN GW LR ML MR NE NG SN SL TG".split(),
           "East Africa": "BI KM DJ ER ET KE MG MW MU MZ RW SC SO SS SD TZ UG ZM ZW".split(),
           "Central Africa": "AO CM CF TD CG CD GQ GA ST".split(),
           "North Africa": "DZ EG LY MA TN".split(),
           "Southern Africa": "BW SZ LS NA ZA".split()}
ASSESS = {
    "community-registration": ("Understand the skills, leadership experience and development needs of participants so HealAfrica can design programmes and suggest mentorship.",
                                      {"skills": 3, "teach_area": 3, "leadership": 2, "support_areas": 3, "goal_12m": 2}),
    "youth-leadership": ("Recognise leadership potential, activities and growth needs of young people. Note safeguarding needs for under 18s without drawing conclusions.",
                         {"youth_roles": 3, "youth_led": 3, "leadership": 2, "support_areas": 2, "goal_12m": 2}),
    "community-volunteers": ("Match volunteers' skills, motivation and availability to opportunities.",
                             {"vol_areas": 3, "vol_motivation": 2, "availability": 3, "hours": 2, "skills": 2}),
}


def seed(conn, data):
    names = {}
    for c in data["AFRICA"]:
        r = pycountry.countries.get(alpha_2=c)
        reg = next((k for k, v in REGIONS.items() if c in v), None)
        conn.execute("insert into countries(code,name,region) values (%s,%s,%s) on conflict (code) do update set region=excluded.region",
                     (c, r.name if r else c, reg))
    for code, name in LANGS.items():
        conn.execute("insert into languages values (%s,%s) on conflict do nothing", (code, name))
    org = conn.execute("select id from organisations where name='HealAfrica'").fetchone()
    org_id = org["id"] if org else conn.execute("insert into organisations(name) values ('HealAfrica') returning id").fetchone()["id"]
    for slug, c in data["CAMPAIGNS"].items():
        if conn.execute("select 1 from campaigns where slug=%s", (slug,)).fetchone():
            continue
        aud = {"label": c.get("audience"), "min_age": c.get("minAge")}
        prog = conn.execute("insert into programmes(organisation_id,slug,name,audience,status) values (%s,%s,%s,%s,'active') returning id",
                            (org_id, slug, c["name"]["en"], json.dumps(aud))).fetchone()["id"]
        minage = c.get("minAge")
        cid = conn.execute("""insert into campaigns(programme_id,slug,version,name,status,languages,min_age,guardian_consent_below_age,config)
                              values (%s,%s,%s,%s,%s,%s,%s,%s,%s) returning id""",
                           (prog, slug, c["version"], json.dumps(c["name"]), c["status"], c["languages"], minage,
                            18 if minage and minage < 18 else None,
                            json.dumps({k: c.get(k) for k in ("hero", "eligibility", "images")}))).fetchone()["id"]
        if c["countries"] != "africa":
            for i, cc in enumerate(c["countries"]):
                conn.execute("insert into campaign_countries values (%s,%s,%s)", (cid, cc, cc in c.get("pinnedCountries", [])))
                conn.execute("insert into programme_countries values (%s,%s) on conflict do nothing", (prog, cc))
        for si, sec in enumerate(c["sections"]):
            sid = conn.execute("insert into form_sections(campaign_id,position,key,title,short_title,intro) values (%s,%s,%s,%s,%s,%s) returning id",
                               (cid, si, sec["id"], json.dumps(sec["title"]), json.dumps(sec.get("short")), json.dumps(sec.get("intro")))).fetchone()["id"]
            for qi, q in enumerate(sec["questions"]):
                val = {}
                if q["type"] == "multi" and q.get("max"):
                    val["max_choices"] = q["max"]
                elif q.get("max"):
                    val["max_length"] = q["max"]
                if q["id"] in PROFILE_KIND:
                    val["profile_kind"] = PROFILE_KIND[q["id"]]
                opts = [{"v": o["v"], "en": o["en"], "fr": o["fr"], "exclusive": bool(o.get("exclusive"))} for o in q.get("options", [])] or None
                conn.execute("""insert into form_questions(section_id,position,key,type,label,help,example,required,group_key,validation,show_if,options)
                                values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                             (sid, qi, q["id"], q["type"], json.dumps(q["label"]), json.dumps(q.get("help")), json.dumps(q.get("example")),
                              bool(q.get("required")), q.get("group"), json.dumps(val),
                              json.dumps(q["showIf"]) if q.get("showIf") else None, json.dumps(opts) if opts else None))
        obj, crit = ASSESS[slug]
        conn.execute("insert into assessment_configs(programme_id,objectives,criteria,prompt_version) values (%s,%s,%s,'assess-v1')", (prog, obj, json.dumps(crit)))
    conn.commit()


if __name__ == "__main__":
    s = Settings()
    with connect(s) as conn:
        seed(conn, json.load(open(sys.argv[1] if len(sys.argv) > 1 else "../db/campaigns.json")))
    print("seeded")
