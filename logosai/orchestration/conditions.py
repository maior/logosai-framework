"""When does a stage run? ``ExecutionStage.when``, read against what the earlier agents produced.

    {"differs": "opinion"}                              the agents gave different values for a field
    {"failed": "industry"}   {"failed": "*"}            that agent failed / any agent failed
    {"agent": "rules", "field": "ratio", "above": 70}   one value; also "below" and "is"
    {"not": {...}}   {"any": [...]}   {"all": [...]}

A function ``handoff -> bool`` works too (the shape is in ``logosai.handoff.build_handoff``), but a
workflow that is saved to disk needs one of the forms above.

A condition that cannot be judged — the agent failed, the value is missing — raises. "Unknown" is
not "no": quietly skipping an extra review because nobody gave an opinion is the wrong outcome.
"""
from typing import Any, Dict, List, Set

_FORMS = ({"differs"}, {"failed"}, {"not"}, {"any"}, {"all"},
          {"agent", "field", "is"}, {"agent", "field", "above"}, {"agent", "field", "below"})


def matches(when: Any, handoff: Dict[str, Any]) -> bool:
    if callable(when):
        return bool(when(handoff))
    if not isinstance(when, dict) or set(when) not in _FORMS:
        raise ValueError(f"not a condition: {when!r}")
    if "not" in when:
        return not matches(when["not"], handoff)
    if "any" in when or "all" in when:
        answers = [matches(w, handoff) for w in when.get("any") or when.get("all") or []]
        return any(answers) if "any" in when else all(answers)

    results = {r["agent"]: r for r in handoff["results"]}
    if "differs" in when:
        gave = [r for r in results.values() if when["differs"] in r["data"]]
        if len(gave) < 2:
            raise ValueError(f"{len(gave)} agent(s) gave {when['differs']!r}; nothing to compare")
        return when["differs"] in handoff["differences"]
    name = when.get("failed") or when.get("agent")
    if when.get("failed") == "*":
        return bool(handoff["failed"])
    if name not in results:
        raise ValueError(f"no earlier result from {name!r}")
    if "failed" in when:
        return name in handoff["failed"]
    if when["field"] not in results[name]["data"]:
        why = f": it failed ({results[name]['error']})" if name in handoff["failed"] else ""
        raise ValueError(f"{name!r} gave no {when['field']!r}{why}")
    value = results[name]["data"][when["field"]]
    if "is" in when:
        return value == when["is"]
    return value > when["above"] if "above" in when else value < when["below"]


def errors_in(when: Any, earlier: Set[str]) -> List[str]:
    """What is wrong with a condition, before anything runs. ``earlier``: agents of the earlier stages."""
    if callable(when):
        return []
    if not isinstance(when, dict) or set(when) not in _FORMS:
        return [f"not a condition: {when!r}"]
    if "not" in when:
        return errors_in(when["not"], earlier)
    if "any" in when or "all" in when:
        parts = when.get("any") or when.get("all")
        if not isinstance(parts, list) or not parts:
            return [f"'any' and 'all' need a list of conditions: {when!r}"]
        return [e for p in parts for e in errors_in(p, earlier)]
    name = when.get("failed") or when.get("agent")
    if name and name != "*" and str(name).split("#")[0] not in earlier:
        return [f"no agent {name!r} in an earlier stage"]
    return []
