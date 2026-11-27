"""Explainable matching. Plain Python, no AI. Every score is a sum of documented parts.

Score (0 to 100), mentor -> mentee direction:
  skills_fit       40  share of the mentee's support topics the mentor can offer
  topic_interest   15  share of the mentee's interest topics the mentor can offer
  language         15  at least one shared language
  availability     10  overlap of free time slots, relative to the smaller set
  channel           5  at least one shared way to stay in touch
  location         10  same country 10, same region 6
  time_commitment   5  mentor hours per month (3+ hours 5, up to 2 hours 2.5)
Peer and skills-sharing models score both directions and average them.

Hard rules (a pair that breaks one is never suggested):
  - nobody is paired with themselves
  - both people agreed to be contacted about connections
  - mentors said yes or maybe to sharing; mentees said yes or maybe to wanting a mentor
  - a mentor who is under 18 is never paired with a mentee who is also under 18
The engine only SUGGESTS. A person at HealAfrica reviews every suggestion, and each participant must accept.
"""
from dataclasses import dataclass, field

WEIGHTS = {"skills_fit": 40, "topic_interest": 15, "language": 15, "availability": 10, "channel": 5, "location": 10, "time_commitment": 5}

# Answer options from different questions map onto shared topics. Extend per programme as needed.
TOPIC = {
    "business": {"business", "start_biz", "grow_biz", "marketing", "trade"},
    "leadership": {"leading", "leadership", "organising", "projects"},
    "communication": {"speaking", "confidence", "writing", "negotiation", "advocacy", "media"},
    "money": {"money", "finance"},
    "digital": {"digital", "tech"},
    "learning": {"teaching", "education"},
    "wellbeing": {"counselling", "wellbeing", "health"},
    "career": {"career"},
    "crafts": {"crafts", "food", "cooking"},
    "farming": {"farming", "agri"},
    "legal": {"rights", "law"},
    "network": {"network"},
    "community": {"community", "outreach", "events"},
}
_LOOKUP = {opt: topic for topic, opts in TOPIC.items() for opt in opts}
MENTORSHIP_MODELS = {"professional_mentorship", "youth_mentorship", "leadership_mentorship", "entrepreneurship_mentorship"}
PEER_MODELS = {"peer_mentorship", "skills_sharing", "learning_circle", "support_group", "knowledge_network"}
HOURS = {"up_2": 2.5, "3_5": 5, "6_10": 5, "10_plus": 5}


def topics(values):
    return {_LOOKUP[v] for v in (values or []) if v in _LOOKUP}


@dataclass
class Person:
    id: str
    name: str = ""
    country: str = ""
    region: str = ""
    languages: set = field(default_factory=set)
    offers: set = field(default_factory=set)
    wants: set = field(default_factory=set)
    interests: set = field(default_factory=set)
    availability: set = field(default_factory=set)
    channels: set = field(default_factory=set)
    can_mentor: bool = False
    wants_mentor: bool = False
    open_to_peer: bool = False
    is_minor: bool = False
    hours: str = ""
    contact_ok: bool = False


def person_from(pid, name, country, region, answers, contact_ok):
    a = answers or {}
    langs = set(a.get("languages") or [])
    if a.get("contact_language") in ("en", "fr"):
        langs.add(a["contact_language"])
    wants = [x for x in (a.get("support_areas") or []) if x != "none"]
    return Person(
        id=pid, name=name, country=country or "", region=region or "", languages=langs,
        offers=topics(a.get("skills")) | topics(a.get("sectors")) | topics(a.get("vol_areas")),
        wants=topics(wants), interests=topics(a.get("interests")),
        availability=set(a.get("availability") or []), channels=set(a.get("channels") or []),
        can_mentor=a.get("share_knowledge") in ("yes", "maybe") and a.get("mentor_open") != "no",
        wants_mentor=a.get("mentor_wish") in ("yes", "maybe"),
        open_to_peer=a.get("peer_learning") in ("yes", "maybe"),
        is_minor=a.get("age_range") == "15_17", hours=a.get("hours") or "", contact_ok=contact_ok,
    )


def _ratio(n, d):
    return min(1.0, n / d) if d else 0.0


def score_direction(giver: Person, taker: Person):
    parts, reasons = {}, []
    fit = giver.offers & taker.wants
    parts["skills_fit"] = round(WEIGHTS["skills_fit"] * _ratio(len(fit), len(taker.wants)), 1)
    if fit:
        reasons.append("can help with " + ", ".join(sorted(fit)))
    inter = giver.offers & taker.interests
    parts["topic_interest"] = round(WEIGHTS["topic_interest"] * _ratio(len(inter), len(taker.interests)), 1)
    if inter:
        reasons.append("shares interest in " + ", ".join(sorted(inter)))
    shared_lang = giver.languages & taker.languages
    parts["language"] = WEIGHTS["language"] if shared_lang else 0
    if shared_lang:
        reasons.append("share " + ", ".join(sorted(shared_lang)))
    ov = giver.availability & taker.availability
    small = min(len(giver.availability), len(taker.availability))
    parts["availability"] = round(WEIGHTS["availability"] * _ratio(len(ov), small), 1)
    if ov:
        reasons.append("both free " + ", ".join(sorted(ov)))
    ch = giver.channels & taker.channels
    parts["channel"] = WEIGHTS["channel"] if ch else 0
    if ch:
        reasons.append("both use " + ", ".join(sorted(ch)))
    if giver.country and giver.country == taker.country:
        parts["location"] = WEIGHTS["location"]; reasons.append("same country")
    elif giver.region and giver.region == taker.region:
        parts["location"] = 6; reasons.append("same region")
    else:
        parts["location"] = 0
    parts["time_commitment"] = HOURS.get(giver.hours, 0)
    return parts, reasons


@dataclass
class Match:
    model: str
    members: list           # [(person_id, role)]
    score: float
    breakdown: dict
    explanation: str
    constraints: list


def _explain(model, names, score, reasons, constraints):
    text = f"{names[0]} and {names[1]} score {score:.0f} out of 100 for {model.replace('_', ' ')}: " + "; ".join(reasons or ["few shared signals"]) + "."
    if constraints:
        text += " Check before approving: " + "; ".join(constraints) + "."
    return text


def compute(people, model, min_score=40.0, max_per_person=3):
    people = sorted(people, key=lambda p: p.id)
    out = []
    if model in MENTORSHIP_MODELS:
        for g in people:
            for t in people:
                if g.id == t.id or not (g.contact_ok and t.contact_ok):
                    continue
                if not g.can_mentor or not t.wants_mentor or (g.is_minor and t.is_minor):
                    continue
                parts, reasons = score_direction(g, t)
                score = round(sum(parts.values()), 1)
                if score < min_score:
                    continue
                cons = []
                if t.is_minor:
                    cons.append("mentee is under 18, confirm guardian agreement and safeguarding steps")
                if not g.availability or not t.availability:
                    cons.append("availability not given by both people")
                out.append(Match(model, [(g.id, "mentor"), (t.id, "mentee")], score, parts,
                                 _explain(model, (g.name or g.id, t.name or t.id), score, reasons, cons), cons))
    elif model in PEER_MODELS:
        for i, a in enumerate(people):
            for b in people[i + 1:]:
                if not (a.contact_ok and b.contact_ok and a.open_to_peer and b.open_to_peer):
                    continue
                p1, r1 = score_direction(a, b)
                p2, r2 = score_direction(b, a)
                parts = {k: round((p1[k] + p2[k]) / 2, 1) for k in p1}
                score = round(sum(parts.values()), 1)
                if score < min_score:
                    continue
                cons = []
                if a.is_minor != b.is_minor:
                    cons.append("one person is under 18 and the other is not, review before pairing")
                out.append(Match(model, [(a.id, "peer"), (b.id, "peer")], score, parts,
                                 _explain(model, (a.name or a.id, b.name or b.id), score, sorted(set(r1 + r2)), cons), cons))
    else:
        raise ValueError(f"unknown connection model: {model}")
    out.sort(key=lambda m: (-m.score, [pid for pid, _ in m.members]))
    load, chosen = {}, []
    for m in out:
        if all(load.get(pid, 0) < max_per_person for pid, _ in m.members):
            chosen.append(m)
            for pid, _ in m.members:
                load[pid] = load.get(pid, 0) + 1
    return chosen
