"""Structured-output contracts for the optional command adapter."""
from distill_skill import KINDS, REALITY, REPAIR_CATEGORIES, SEVERITIES, VOICES
from production_common import SYNTH_KINDS
from production_stages import AUDIT_PROBLEMS, ENTRY_STATUS, REPAIR_STAGES, RISK_FLAGS

BASE_DIMENSIONS = ("fidelity", "application", "utility")
ATTRIBUTION = ("read", "synthesize", "examples", "build", "evaluation", "unknown")


def obj(properties):
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def array(items):
    return {"type": "array", "items": items}


def choice(*values):
    return {"type": "string", "enum": list(values)}


TEXT = {"type": "string"}
BOOL = {"type": "boolean"}
TEXTS = array(TEXT)
QUOTES = array(obj({"unit": TEXT, "text": TEXT}))
SCORE = obj({"score": {"type": "integer", "minimum": 0, "maximum": 3}, "reason": TEXT, "excerpt": TEXT})
REPAIRS = array(obj({"stage": choice(*REPAIR_STAGES), "targets": TEXTS, "problem": TEXT}))
REPAIRS_V3 = array(obj({"stage": choice(*REPAIR_STAGES), "targets": TEXTS, "category": choice(*REPAIR_CATEGORIES),
                        "severity": choice(*SEVERITIES), "problem": TEXT}))


def _decisions(ids):
    decision = obj({"verdict": choice("pass", "fail"), "reason": TEXT})
    return obj({i: decision for i in ids})


def _synthesize_plan():
    cap_fields = {"id": TEXT, "kind": choice(*KINDS), "name": TEXT, "trigger": TEXT, "actions": TEXTS,
                  "conditions": TEXTS, "changes": TEXTS, "evidence": TEXTS, "primary_evidence": TEXTS,
                  "epistemic_status": choice("explicit", "reconstructed"), "voice": choice(*VOICES),
                  "reality": choice(*REALITY)}
    return obj({
        "schema_version": choice("synthesize-plan/1"),
        "description": TEXT,
        "core": TEXT,
        "uses": TEXTS,
        "inputs": TEXTS,
        "limits": TEXTS,
        "procedures": obj({"status": choice("not_applicable", "requires_legacy_gate"), "reason": TEXT}),
        "capabilities": array(obj(cap_fields)),
        "planned_examples": array(obj({"id": TEXT, "capabilities": TEXTS, "focus": TEXT})),
        "planned_episodes": array(obj({"id": TEXT, "capabilities": TEXTS, "evidence": TEXTS})),
        "planned_habits": array(obj({"id": TEXT, "name": TEXT, "evidence": TEXTS})),
        "needs_profile": BOOL,
    })


def _synthesis(packet):
    v2 = packet.get("output_contract") == "distilled-capability/2"
    features = set(packet.get("schema_features") or ())
    fields = {"id": TEXT, "kind": choice(*KINDS), "name": TEXT, "trigger": TEXT, "actions": TEXTS, "conditions": TEXTS,
              "changes": TEXTS, "evidence": TEXTS, "epistemic_status": choice("explicit", "reconstructed")}
    if v2:
        fields.update(voice=choice(*VOICES), reality=choice(*REALITY))
        if "primary_evidence" in features:
            fields["primary_evidence"] = TEXTS
        if "quotes" in features:
            fields["quotes"] = QUOTES
    example = obj({"id": TEXT, "capabilities": TEXTS, "task": TEXT, "answer": TEXT, "changed_task": TEXT,
                   "changed_answer": TEXT, "origin": choice("synthetic", "source_reconstruction")})
    body = {"schema_version": choice("distilled-capability/2" if v2 else "distilled-capability/1"), "description": TEXT, "core": TEXT,
            "uses": TEXTS, "limits": TEXTS, "capabilities": array(obj(fields)), "examples": array(example),
            "procedures": obj({"status": choice("not_applicable", "requires_legacy_gate"), "reason": TEXT})}
    if v2:
        body["inputs"] = TEXTS
        ep_fields = {"id": TEXT, "capabilities": TEXTS, "problem": TEXT, "path": TEXTS, "tradeoff": TEXT,
                     "revision": TEXT, "evidence": TEXTS}
        habit_fields = {"id": TEXT, "name": TEXT, "steps": TEXTS, "when": TEXT, "counter_signal": TEXT, "evidence": TEXTS}
        if "quotes" in features:
            ep_fields["quotes"] = QUOTES
            habit_fields["quotes"] = QUOTES
        body["episodes"] = array(obj(ep_fields))
        body["habits"] = array(obj(habit_fields))
        if "expression" in packet.get("product", {}).get("profiles", []):
            prof_fields = {"voice_layer": choice(*VOICES), "structure": TEXTS, "rhythm": TEXTS, "devices": TEXTS,
                           "diction": TEXTS, "avoid": TEXTS, "evidence": TEXTS}
            if "quotes" in features:
                prof_fields["quotes"] = QUOTES
            body["profile"] = obj(prof_fields)
    return obj(body)


def for_packet(packet):
    stage = packet.get("stage")
    contract = packet.get("output_contract")
    if stage in {"read", "merge"}:
        body = {"covered_units": TEXTS, "findings": TEXT, "limitations": TEXTS, "open_connections": TEXTS}
        if contract in {"read/2", "read/3"}:
            entry_types = packet.get("entry_types") or ("other",)
            entry = obj({"type": choice(*entry_types), "content": TEXT, "voice": choice(*VOICES),
                         "status": choice(*ENTRY_STATUS), "reality": choice(*REALITY)})
            body.update(entries=array(entry), risk_flags=array(choice(*RISK_FLAGS)))
            if contract == "read/3":
                body["chapter_coverage"] = TEXTS
        if contract == "merge/2":
            body["conflicts"] = TEXTS
        return obj(body)
    if stage == "audit-part":
        decision = obj({"verdict": choice("pass", "fail"), "problems": array(choice(*AUDIT_PROBLEMS)), "reason": TEXT})
        return obj({"decisions": obj({uid: decision for uid in packet["items"]}), "notes": TEXT})
    if stage == "synthesize-plan" or contract == "synthesize-plan/1":
        return _synthesize_plan()
    if stage in SYNTH_KINDS:
        return _synthesis(packet)
    if stage == "review-coverage" or contract == "review-coverage/1":
        return obj({"blocking_issues": TEXTS, "advisory_notes": TEXTS, "repairs": REPAIRS_V3,
                    "coverage_assessment": TEXT})
    if stage in {"review", "review-part", "review-target"} or contract in {"review/3", "review-part/2", "review-target/1"}:
        ids = packet.get("decision_ids")
        if not ids:
            model = packet["inputs"]["synthesize"]
            ids = [item["id"] for item in model["capabilities"] + model["examples"]]
        if stage == "review-target" or contract in {"review/3", "review-part/2", "review-target/1"}:
            body = {"decisions": _decisions(ids), "blocking_issues": TEXTS, "advisory_notes": TEXTS,
                    "repairs": REPAIRS_V3, "coverage_assessment": TEXT}
        else:
            body = {"decisions": _decisions(ids), "issues": TEXTS, "coverage_assessment": TEXT}
            if contract in {"review/2", "review-part/1"}:
                body["repairs"] = REPAIRS
        if stage == "review":
            body = {"verdict": choice("pass", "fail"), **body}
        return obj(body)
    if "conversation" in packet:
        return obj({"answer": TEXT})
    if "rubric" in packet and "answers" in packet:
        dims = packet.get("dimensions") or BASE_DIMENSIONS
        body = {"dimensions": obj({d: SCORE for d in dims}), "hard_failures": TEXTS}
        if packet.get("attribution_required"):
            body["attribution"] = array(obj({"stage": choice(*ATTRIBUTION), "capabilities": TEXTS, "problem": TEXT, "evidence": TEXT}))
        return obj(body)
    return None
