"""Request an LLM diagnosis and resolve its references against the observed region."""

from itertools import chain

import networkx as nx
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import ValidationError

from .prompt import DEFAULT_PROMPT_VERSION, SYSTEM_PROMPTS, prepare_prompt
from .schema import AnalysisResult, AttemptIssue, Diagnosis, DiagnosisDraft


class EvidenceError(ValueError):
    """The proposed attribution is unsupported by the candidate graph."""


def resolve_diagnosis(draft, nodes, citations):
    def transition(ref):
        if ref not in nodes:
            raise EvidenceError("Use only the T references listed in the candidate region.")
        return nodes[ref]

    def evidence(refs):
        if any(ref not in citations for ref in refs):
            raise EvidenceError("Use only E references listed in the nodes' evidence_refs.")
        return [citations[ref] for ref in dict.fromkeys(refs)]

    def finding(item):
        return {
            "transition_id": transition(item.transition)["transition_id"],
            "explanation": item.explanation,
            "evidence": evidence(item.evidence),
        }

    origin = transition(draft.origin) if draft.origin is not None else None
    guidance = []
    for item in draft.guidance:
        target = transition(item.transition)
        guidance.append({"agent": target["agent"], "transition_id": target["transition_id"], "instruction": item.instruction})
    return Diagnosis(
        status=draft.status,
        responsible_agent=origin["agent"] if origin else None,
        failure_transition_id=origin["transition_id"] if origin else None,
        failure_category=draft.category,
        root_cause=(draft.cause or draft.summary) if draft.status == "diagnosed" else draft.cause,
        summary=draft.summary,
        affected_transitions=[transition(ref)["transition_id"] for ref in dict.fromkeys(draft.affected)],
        evidence=evidence(draft.evidence),
        alternative_hypotheses=[finding(item) for item in draft.alternatives],
        transition_assessments=[{**finding(item), "role": item.role} for item in draft.assessments],
        confidence=draft.confidence,
        recovery_possible=draft.recovery_possible,
        guidance=guidance,
    )


def verify_diagnosis(diagnosis, packet):
    primary = diagnosis.failure_transition_id
    if diagnosis.affected_transitions:
        dependencies = nx.DiGraph((edge["source"], edge["target"]) for edge in packet["edges"])
        dependencies.add_nodes_from(node["transition_id"] for node in packet["nodes"])
        if not set(diagnosis.affected_transitions) <= nx.descendants(dependencies, primary):
            raise EvidenceError("Affected transitions must be observed descendants of the primary transition.")
    alternatives = [item.transition_id for item in diagnosis.alternative_hypotheses]
    if len(set(alternatives)) != len(alternatives) or primary in alternatives:
        raise EvidenceError("Ranked alternatives must be distinct from one another and the primary transition.")
    if any(item.role == "introduced_failure" and item.transition_id != primary for item in diagnosis.transition_assessments):
        raise EvidenceError("Only the primary transition can be assigned the role of introducing the failure.")
    for item in chain(diagnosis.alternative_hypotheses, diagnosis.transition_assessments):
        if not any(ref.transition_id == item.transition_id for ref in item.evidence):
            raise EvidenceError("A transition assessment or alternative must cite its own evidence.")


def abstain(summary):
    return Diagnosis(
        status="uncertain", responsible_agent=None, failure_transition_id=None, failure_category=None,
        root_cause=None, summary=summary, affected_transitions=[], evidence=[], alternative_hypotheses=[],
        transition_assessments=[], confidence=0, recovery_possible=None, guidance=[],
    )


def validation_issue(error, attempt, truncated):
    first = error.errors(include_input=False, include_context=False, include_url=False)[0]
    if first["type"] == "json_invalid":
        if truncated:
            return AttemptIssue(attempt=attempt, kind="output_limit", detail="Ollama reached the output token limit.")
        return AttemptIssue(attempt=attempt, kind="invalid_json", detail="The model returned an incomplete or non-JSON object.")

    loc = first["loc"]
    field = loc[0] if loc else None
    if first["type"] == "value_error" and not loc:
        detail = first["msg"]
    elif field in DiagnosisDraft.model_fields or field in Diagnosis.model_fields:
        detail = f"Field {field} failed validation ({first['type']})."
    else:
        detail = f"The response failed validation ({first['type']})."
    return AttemptIssue(attempt=attempt, kind="schema_validation", detail=detail)


def analyze_region(region, context, model, *, model_name, prompt_version=DEFAULT_PROMPT_VERSION):
    base_prompt = SYSTEM_PROMPTS[prompt_version]
    metadata = {
        "execution_id": region.execution_id, "trace_id": region.trace_id, "task_id": region.task_id,
        "seed_strategy": region.seed_strategy, "model": model_name, "prompt_version": prompt_version,
    }
    if not region.nodes:
        return AnalysisResult(
            **metadata, source="empty_region", attempts=0,
            diagnosis=abstain("Phase 9 selected no candidate transitions."),
        )

    packet = region.model_dump(mode="json", exclude={"execution_id", "trace_id", "task_id", "schema_version"})
    content, nodes, citations = prepare_prompt(packet, context)
    prompt = base_prompt
    issues = []
    for attempt, output_format in enumerate((DiagnosisDraft.model_json_schema(), "json"), start=1):
        reply = model.invoke([SystemMessage(content=prompt), HumanMessage(content=content)], format=output_format, stream=False)
        truncated = reply.response_metadata.get("done_reason") == "length"
        try:
            draft = DiagnosisDraft.model_validate_json(reply.text)
            diagnosis = resolve_diagnosis(draft, nodes, citations)
            verify_diagnosis(diagnosis, packet)
        except ValidationError as error:
            if not reply.text.strip() and not truncated:
                issue = AttemptIssue(attempt=attempt, kind="empty_output", detail="Ollama returned no answer text.")
            else:
                issue = validation_issue(error, attempt, truncated)
        except EvidenceError as error:
            issue = AttemptIssue(attempt=attempt, kind="evidence_validation", detail=str(error))
        else:
            return AnalysisResult(**metadata, source="model", attempts=attempt, diagnosis=diagnosis, attempt_issues=issues)
        issues.append(issue)
        prompt = (f"{base_prompt}\n\nPrevious attempt: {issue.detail} Return one compact JSON object. "
                  "Use uncertain with a brief summary if the evidence does not support a diagnosis.")

    return AnalysisResult(
        **metadata, source="invalid_model_output", attempts=len(issues), attempt_issues=issues,
        diagnosis=abstain("The model did not provide a valid evidence-grounded response after two attempts."),
    )
