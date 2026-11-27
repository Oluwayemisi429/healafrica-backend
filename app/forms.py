"""Server-side validation of a registration against the form stored in the database.
The browser validates for comfort. This is the check that counts."""
import re

EMAIL = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]{2,}$")
PHONE = re.compile(r"^\+?[\d\s().-]+$")


def is_empty(v):
    return v is None or (isinstance(v, (list, tuple)) and len(v) == 0) or (isinstance(v, str) and v.strip() == "")


def visible(q, answers, qmap):
    cond = q.get("show_if")
    if not cond:
        return True
    parent = qmap.get(cond["q"])
    if parent is not None and not visible(parent, answers, qmap):
        return False
    v, op, want = answers.get(cond["q"]), cond["op"], cond.get("v")
    if op == "eq":
        return v == want
    if op == "in":
        return v in (want or [])
    if op == "has":
        return isinstance(v, list) and want in v
    if op == "filled":
        return not is_empty(v)
    if op == "hasOtherThan":
        return isinstance(v, list) and any(x != want for x in v)
    return True


def clean_and_validate(questions, answers, allowed_countries=None):
    """Returns (clean_answers, errors). Hidden questions are dropped. Unknown keys are errors."""
    qmap = {q["key"]: q for q in questions}
    errors = {}
    for k in answers:
        if k not in qmap:
            errors[k] = "unknown_question"
    clean = {}
    groups = {}
    for q in questions:
        key = q["key"]
        if not visible(q, answers, qmap):
            continue
        v = answers.get(key)
        if isinstance(v, str):
            v = v.strip()
        vd = q.get("validation") or {}
        if is_empty(v):
            if q["required"]:
                errors[key] = "required"
            if q.get("group_key"):
                groups.setdefault(q["group_key"], []).append(key)
            continue
        if q.get("group_key"):
            groups.setdefault(q["group_key"], []).append(None)
        t = q["type"]
        if t in ("text", "textarea", "email", "tel"):
            if not isinstance(v, str):
                errors[key] = "invalid_type"; continue
            limit = vd.get("max_length") or (600 if t == "textarea" else 200)
            if len(v) > limit:
                errors[key] = "too_long"; continue
            if t == "email" and not EMAIL.match(v):
                errors[key] = "invalid_email"; continue
            if t == "tel":
                digits = re.sub(r"\D", "", v)
                if not PHONE.match(v) or not 7 <= len(digits) <= 15:
                    errors[key] = "invalid_phone"; continue
        elif t in ("select", "radio"):
            valid = {o["v"] for o in (q.get("options") or [])}
            if v not in valid:
                errors[key] = "invalid_option"; continue
        elif t == "multi":
            opts = q.get("options") or []
            valid = {o["v"] for o in opts}
            if not isinstance(v, list) or len(set(v)) != len(v) or any(x not in valid for x in v):
                errors[key] = "invalid_option"; continue
            excl = {o["v"] for o in opts if o.get("exclusive")}
            if excl & set(v) and len(v) > 1:
                errors[key] = "exclusive_option"; continue
            limit = vd.get("max_choices")
            if limit and len([x for x in v if x not in excl]) > limit:
                errors[key] = "too_many_choices"; continue
        elif t == "country":
            if allowed_countries is not None and v not in allowed_countries:
                errors[key] = "country_not_allowed"; continue
        clean[key] = v
    for g, members in groups.items():
        if all(m is not None for m in members) and members:  # every member empty
            for m in members:
                errors[m] = f"one_of_required:{g}"
    return {k: v for k, v in clean.items() if k not in errors}, errors
