"""Participant assessment. The model reads one registration and writes structured notes for HealAfrica staff.
Safeguards: the prompt forbids invention, and every point must cite answer keys that really exist.
Points without valid evidence are dropped before anything is saved. Nothing here is shown to participants."""
import json
from typing import Protocol

PROMPT_VERSION = "assess-v1"
PATHWAYS = ["experienced_contributor", "emerging_contributor", "growth_opportunity", "specialised_support"]

_POINT = {"type": "object", "additionalProperties": False, "required": ["point", "evidence"],
          "properties": {"point": {"type": "string"}, "evidence": {"type": "array", "items": {"type": "string"}}}}
SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["summary", "strengths", "contribution_areas", "development_needs", "mentorship_capacity", "pathways", "data_gaps"],
    "properties": {
        "summary": _POINT,
        "strengths": {"type": "array", "items": _POINT},
        "contribution_areas": {"type": "array", "items": _POINT},
        "development_needs": {"type": "array", "items": _POINT},
        "mentorship_capacity": {"type": "object", "additionalProperties": False, "required": ["level", "point", "evidence"],
                                "properties": {"level": {"type": "string", "enum": ["none_stated", "possible", "likely"]},
                                               "point": {"type": "string"}, "evidence": {"type": "array", "items": {"type": "string"}}}},
        "pathways": {"type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["pathway", "explanation", "evidence"],
                     "properties": {"pathway": {"type": "string", "enum": PATHWAYS}, "explanation": {"type": "string"},
                                    "evidence": {"type": "array", "items": {"type": "string"}}}}},
        "data_gaps": {"type": "array", "items": {"type": "string"}},
    },
}

SYSTEM = """You help the HealAfrica team understand one registration. You write internal notes for staff.
Rules:
- Use only what the person wrote. Never invent experience, ability, background or intent.
- Never guess or comment on gender, age, religion, health, ethnicity or nationality beyond what a question asked.
- Every point must list evidence: the question keys (for example "skills" or "goal_12m") that support it.
- A person can fit several pathways and can both offer and need help. Do not label the person with one category.
- If information is missing, say so in data_gaps. Do not fill the gap.
- Judge only against this programme's objectives and criteria. You support human decisions. You do not make them.
Pathways: experienced_contributor, emerging_contributor, growth_opportunity, specialised_support."""


class LLM(Protocol):
    name: str
    def complete_json(self, system: str, user: str, schema: dict) -> dict: ...


class OpenAILLM:
    def __init__(self, model: str, client=None):
        from openai import OpenAI
        self.name = model
        self._c = client or OpenAI()

    def complete_json(self, system, user, schema):
        r = self._c.chat.completions.create(
            model=self.name, temperature=0.2,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            response_format={"type": "json_schema", "json_schema": {"name": "assessment", "strict": True, "schema": schema}})
        return json.loads(r.choices[0].message.content)


def build_user_prompt(programme_name, objectives, criteria, readable_answers):
    return (f"Programme: {programme_name}\nObjectives: {objectives}\nCriteria (name: weight): {json.dumps(criteria)}\n\n"
            "Registration answers, as key: question: answer\n" + "\n".join(f"{k}: {q}: {a}" for k, (q, a) in readable_answers.items()))


def verify(output, valid_keys):
    """Drop anything the answers do not support. Returns (clean_output, dropped_count)."""
    dropped = 0

    def ok(ev):
        return isinstance(ev, list) and len(ev) > 0 and all(e in valid_keys for e in ev)

    def keep(items):
        nonlocal dropped
        res = []
        for it in items or []:
            if ok(it.get("evidence")) and str(it.get("point", "")).strip():
                res.append(it)
            else:
                dropped += 1
        return res

    out = {"summary": output.get("summary") if ok((output.get("summary") or {}).get("evidence")) else None,
           "strengths": keep(output.get("strengths")),
           "contribution_areas": keep(output.get("contribution_areas")),
           "development_needs": keep(output.get("development_needs")),
           "data_gaps": [str(x) for x in output.get("data_gaps", [])]}
    if out["summary"] is None:
        dropped += 1
    mc = output.get("mentorship_capacity") or {}
    if ok(mc.get("evidence")) and mc.get("level") in ("possible", "likely"):
        out["mentorship_capacity"] = mc
    else:
        out["mentorship_capacity"] = {"level": "none_stated", "point": "No supported evidence of mentoring capacity", "evidence": []}
        if mc.get("level") in ("possible", "likely"):
            dropped += 1
    pw = []
    for p in output.get("pathways", []):
        if p.get("pathway") in PATHWAYS and ok(p.get("evidence")) and str(p.get("explanation", "")).strip():
            pw.append(p)
        else:
            dropped += 1
    out["pathways"] = pw
    out["verification"] = {"dropped_unsupported_items": dropped}
    return out, dropped
