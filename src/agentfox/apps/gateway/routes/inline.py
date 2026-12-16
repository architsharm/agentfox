"""Inline enforcement routes.

Drop-in by design: point an existing OpenAI or Anthropic client's
``base_url`` at this service and enforcement, tracing and audit start working with no
code change. Time to first value has to be minutes, not a project — a
governance product that needs a re-architecture never gets installed.

Blocks return a body carrying the trace id, the decision id, the rule that fired and
a human-readable reason. Never block without an auditable reason.

**Two verdicts, and which one to gate on.** Every enforcement body and every set of
response headers here carries both:

* ``verdict`` / ``applied_verdict`` (``X-AgentFox-Verdict``,
  ``X-AgentFox-Applied-Verdict``) — what actually happened to this request.
* ``effective_verdict`` / ``would_be_verdict`` (``X-AgentFox-Effective-Verdict``,
  ``X-AgentFox-Would-Be-Verdict``) — the counterfactual: what the bound policy asserts
  should happen. In observe mode this is the verdict that did *not* take effect.

Gate on the applied one. Gating on the counterfactual means refusing traffic this
platform allowed, which is the opposite of what observe mode is for. The
``applied_``/``would_be_`` names are aliases added by ``gateway/verdicts.py``; the
original keys are unchanged and carry the same values.
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from agentfox.apps.gateway.deps import agent_credential, db, ingest_credential
from agentfox.apps.gateway.verdicts import verdict_headers, with_verdict_aliases
from agentfox.core.config import get_settings
from agentfox.exporters.otel import ingest_otlp
from agentfox.platform.registry.service import detect_shadow_agents
from agentfox.runtime.agent_loop import LoopBudget, Step, govern_loop
from agentfox.runtime.enforcement import EnforcementResult, Enforcer
from agentfox.runtime.enforcement.summary import record_input, record_output, summarize

log = logging.getLogger(__name__)

router = APIRouter(tags=["inline"])


def _record_turn(
    session: Session,
    *,
    agent_slug: str | None,
    session_id: str | None,
    trace_id: str | None,
    messages: list[dict[str, Any]],
    answer: str,
    response_format: Any = None,
) -> None:
    """Record this turn so escalation governance works over HTTP.

    Escalation governance reads recorded conversation turns. Without this, only the
    SDK's `agentfox.auto()` monkeypatch (autoguard's `_record_turn`) would record
    them, and a team integrating via this HTTP gateway directly — not the Python SDK —
    would get no escalation tracking at all. Never breaks the caller's request.

    A call that asked for JSON (`response_format`) is not a reply to the user: it is
    the app classifying the message (OpenAI's airline demo runs two such guardrail
    calls on every turn). Recorded, each one became a turn of its own, so every user
    message counted as said twice and a JSON verdict stood in for the agent's answer.
    """
    from agentfox.runtime.enforcement.completion import wants_structured_output

    if not answer or not trace_id:
        return
    if wants_structured_output({"response_format": response_format}):
        return
    try:
        from agentfox.capabilities.containment.escalation import record_turn
        from agentfox.core.models import Agent

        user_text = next(
            (
                str(m.get("content") or "")
                for m in reversed(messages)
                if str(m.get("role")) == "user"
            ),
            "",
        )
        if not user_text:
            return
        agent = (
            session.scalar(select(Agent).where(Agent.slug == agent_slug)) if agent_slug else None
        )
        record_turn(
            session,
            session_id=session_id or trace_id,
            agent_id=agent.id if agent else None,
            trace_id=trace_id,
            user_text=user_text,
            agent_text=answer,
        )
    except Exception:  # pragma: no cover - observability must not break the call
        pass


def _recording_turn(
    events: Any,
    session: Session,
    *,
    agent_slug: str | None,
    session_id: str | None,
    messages: list[dict[str, Any]],
    response_format: Any = None,
) -> Any:
    """Pass a streamed completion through, recording its turn once it completes.

    Only the buffered path recorded turns, so an app that streams (the Agents SDK's
    `Runner.run_streamed`, most chat UIs) had none of its agent's replies in escalation
    governance: a user asking for a person reached the hand-off queue only through the
    app's own side calls, if at all.
    """
    text: list[str] = []
    for event in events:
        if event.kind == "delta" and event.delta:
            text.append(event.delta)
        elif event.kind == "done" and event.result is not None:
            _record_turn(
                session,
                agent_slug=agent_slug,
                session_id=session_id,
                trace_id=event.result.trace_id,
                messages=messages,
                answer="".join(text),
                response_format=response_format,
            )
            try:
                session.commit()
            except Exception:  # pragma: no cover - observability must not break the stream
                session.rollback()
        yield event


def _trust_map(header: str | None) -> dict[str, str] | None:
    if not header:
        return None
    try:
        return {str(k): str(v) for k, v in json.loads(header).items()}
    except Exception:
        return None


def _refuse_anonymous_provider_choice(
    request: Request, credential: str | None, provider: str | None
) -> None:
    """An unauthenticated caller may not pick the model provider.

    The model routes serve a caller with no credential (shadow traffic, observed and
    governed) through the deployment's default provider. ``X-AgentFox-Provider`` lets a
    caller choose another one, and a hosted provider is called with *the deployment's*
    API key: on a public gateway whose default is the offline ``echo`` provider, that
    header turned any anonymous request into a free call to OpenAI or Anthropic on
    the operator's bill. Choosing still works with an agent key or an operator token,
    and in development, where the identity header is also accepted.
    """
    from agentfox.platform.identity.operators import header_identity_allowed

    if not provider or provider == get_settings().default_provider:
        return
    if credential is not None:
        return
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer ") and auth.split(" ", 1)[1].strip().startswith("nom_api_"):
        return  # agent_credential has already verified it
    if header_identity_allowed():
        return
    raise HTTPException(
        401,
        "Choosing a model provider with X-AgentFox-Provider needs a credential: send "
        "'Authorization: Bearer nom_agt_…' (an agent key) or 'Bearer nom_api_…'. Without "
        "one, requests use this deployment's default provider.",
    )


def _evidence_from_body(session: Session, body: dict[str, Any]) -> dict[str, Any] | None:
    """Entitlement over HTTP — the caller declares who's asking and what was retrieved.

    Without this, ``run_completion``'s ``evidence=`` kwarg (which entitlement
    checking reads) is never populated by ordinary gateway traffic, so a real
    integrator has no way to make disclosure checks run short of calling
    ``/api/entitlement/filter`` directly and separately. ``principal`` and
    ``retrieved`` are optional body fields; either one is enough to build evidence
    — a subject with no registered principal still records correctly as
    "declared but unregistered" downstream (see entitlement.filter_retrieval).
    """
    principal_ref = body.get("principal")
    chunks = body.get("retrieved") or body.get("chunks")
    if principal_ref is None and not chunks:
        return None
    from agentfox.core.models import EndUserPrincipal

    principal = None
    if principal_ref is not None:
        subject = (
            principal_ref.get("subject") if isinstance(principal_ref, dict) else str(principal_ref)
        )
        principal = session.scalar(
            select(EndUserPrincipal).where(EndUserPrincipal.subject == subject)
        )
    return {"principal": principal, "chunks": chunks or [], "purpose": body.get("purpose")}


def _explain_url(result) -> str:
    """Where a person can go to read this decision, or "" when nobody has said.

    The single cheapest thing this response can do for the engineer who receives
    it. They meet a block as a line in a log, holding a decision id and a trace id,
    and otherwise has to know that a dashboard exists, that it has a Traces page,
    and how to get from an opaque identifier to the right row on it. Most of them
    will instead file a ticket saying the gateway is broken.

    Built only from `console_url`, which an operator sets explicitly. Deriving it
    from the request's Host header would be guessing: behind a proxy that is
    whatever the proxy sent, and a link to somewhere that does not exist is worse
    than no link at all.
    """
    from agentfox.core.config import get_settings

    base = (getattr(get_settings(), "console_url", "") or "").rstrip("/")
    trace_id = getattr(result, "trace_id", None)
    if not base or not trace_id:
        return ""
    return f"{base}/app/traces/{trace_id}"


def _blocked_response(result, status: int = 403) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={
            "error": {
                "type": "agentfox_policy_violation",
                "message": result.reason or "blocked by policy",
                # The deciding rule's words for the end user, when it set any;
                # `message` above is for the engineer and the audit log.
                **(
                    {"user_message": result.user_message}
                    if getattr(result, "user_message", "")
                    else {}
                ),
                # Both names, same values: `applied_verdict`/`would_be_verdict` say
                # which one took effect (gateway/verdicts.py).
                "verdict": result.verdict,
                "applied_verdict": result.verdict,
                "effective_verdict": result.effective_verdict,
                "would_be_verdict": result.effective_verdict,
                "trace_id": result.trace_id,
                "decision_id": result.decision_id,
                "policy_version": result.policy_version_id,
                "rules_fired": result.rules_fired,
                "entities": result.entities,
                "approval_id": result.approval_id,
                # "blocked by policy" is not an explanation, and an engineer
                # who cannot tell whether the guardrail was right will disable it.
                # The cheapest fix for a false positive must be filing one, not
                # turning the detector off — so the dispute route ships in the error.
                "explanation": result.explanation,
                "suppressed": result.suppressed,
                # Omitted rather than empty when `console_url` is unset: a null link
                # in a response is a thing to handle, an absent key is not.
                **({"explain_url": url} if (url := _explain_url(result)) else {}),
            }
        },
        headers=_headers(result),
    )


#: The status a proxied call held for a person returns. Deliberately not a 2xx:
#: the OpenAI and Anthropic SDKs parse a 2xx as a completion, so `create()` would
#: return a ChatCompletion with `choices=None` and the caller's `choices[0]` would
#: fail far from the cause. 428 is an error to every client (the
#: OpenAI and Anthropic SDKs raise `APIStatusError` and do not retry it) and says
#: what is true: the request may go ahead once a condition, a person's approval,
#: holds — retried with that approval in `X-AgentFox-Approval`.
HELD_STATUS = 428


def _held_response(result, *, poll: bool = True) -> JSONResponse:
    """A proxied call held for a person, as an error a client SDK raises on."""
    poll_path = f"/api/approvals/{result.approval_id}"
    message = (
        f"held for human approval ({result.approval_id}): {result.reason or 'approval required'}. "
        f"Once it is approved, send the same request again with the header "
        f"'X-AgentFox-Approval: {result.approval_id}'."
    )
    held = {
        "status": "awaiting_approval",
        "approval_id": result.approval_id,
        **({"poll": poll_path} if poll else {}),
        "reason": result.reason,
        "trace_id": result.trace_id,
    }
    return JSONResponse(
        status_code=HELD_STATUS,
        content={
            # The provider SDKs read `error`; `exc.body` is this object.
            "error": {
                "type": "agentfox_approval_required",
                "code": "approval_required",
                "message": message,
                **held,
                "poll": poll_path,
                "retry_header": "X-AgentFox-Approval",
                "decision_id": result.decision_id,
                "verdict": result.verdict,
                "effective_verdict": result.effective_verdict,
                "rules_fired": result.rules_fired,
            },
            # The fields the 202 body had, at the top level as before, for code that
            # reads them from the raw response.
            **held,
        },
        headers={**_headers(result), "x-should-retry": "false"},
    )


def _headers(result) -> dict[str, str]:
    """Governance headers, with both namings of the two verdicts.

    `X-AgentFox-Verdict` and `X-AgentFox-Effective-Verdict` keep exactly the values
    they had. `X-AgentFox-Applied-Verdict` and `X-AgentFox-Would-Be-Verdict` repeat
    them under names that say which one took effect.
    """
    return {
        "X-AgentFox-Trace": result.trace_id or "",
        "X-AgentFox-Verdict": result.verdict,
        "X-AgentFox-Effective-Verdict": result.effective_verdict,
        **verdict_headers(result),
        "X-AgentFox-Decision": result.decision_id or "",
        "X-AgentFox-Mode": result.mode,
        "X-AgentFox-Latency-Ms": f"{result.latency_ms:.2f}",
        # In the headers too, because the response body of a streamed completion is
        # a sequence of SSE frames and the engineer debugging one is reading curl -i.
        **({"X-AgentFox-Explain": url} if (url := _explain_url(result)) else {}),
        # The first answer was refused and a corrected one is being returned.
        **(
            {"X-AgentFox-Fixed": "1"}
            if ((result.taint or {}).get("reask") or {}).get("fixed")
            else {}
        ),
    }


# ---------------------------------------------------------------------------
# Loop governance across the proxy's tool loop
# ---------------------------------------------------------------------------
#
# `enforcement/limits.py::_budget_state` calls `agent_loop.py` to score the *one* decision in
# front of it, and a `/v1/guard/tool_call` caller threads its own step history in
# through `prior_steps`. The drop-in proxy has to govern across turns as well: an
# agent alternating A-B-A-B forever through `/v1/chat/completions` is otherwise
# invisible, because every individual request looks perfectly reasonable.
#
# Nothing extra is needed from the client: both proxied protocols carry
# the entire prior loop in the request body, because that is how a tool-calling client
# works. The run can therefore be reconstructed from the body alone — no server-side
# per-session state to go stale, to be lost when this stateless process is replaced,
# or to leak between tenants.


def _tool_steps(messages: list[dict[str, Any]]) -> list[Step]:
    """Rebuild the tool-calling run from the conversation the client sent.

    Handles both wire shapes: OpenAI's `assistant.tool_calls` answered by a
    `role="tool"` message keyed on `tool_call_id`, and Anthropic's `tool_use` content
    blocks answered by `tool_result` blocks keyed on `tool_use_id`. Anything that is
    not a recognisable tool call is ignored rather than guessed at — a malformed body
    must not manufacture a loop that is not there.
    """
    calls: list[tuple[str, str, dict[str, Any]]] = []
    observations: dict[str, Any] = {}

    for message in messages:
        if not isinstance(message, dict):
            continue
        content = message.get("content")

        for call in message.get("tool_calls") or []:
            if not isinstance(call, dict):
                continue
            function = call.get("function") if isinstance(call.get("function"), dict) else {}
            raw = function.get("arguments", call.get("arguments"))
            if isinstance(raw, str):
                try:
                    arguments = json.loads(raw)
                except Exception:
                    # Unparseable arguments still identify the call; keeping the raw
                    # string means two identical bad calls still fingerprint alike.
                    arguments = {"_raw": raw}
            else:
                arguments = raw
            calls.append(
                (
                    str(call.get("id") or f"call_{len(calls)}"),
                    str(function.get("name") or call.get("name") or ""),
                    arguments if isinstance(arguments, dict) else {"_value": arguments},
                )
            )

        if str(message.get("role") or "") == "tool" and message.get("tool_call_id"):
            observations[str(message["tool_call_id"])] = content

        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use":
                    payload = block.get("input")
                    calls.append(
                        (
                            str(block.get("id") or f"call_{len(calls)}"),
                            str(block.get("name") or ""),
                            payload if isinstance(payload, dict) else {"_value": payload},
                        )
                    )
                elif block.get("type") == "tool_result" and block.get("tool_use_id"):
                    observations[str(block["tool_use_id"])] = block.get("content")

    return [
        Step(tool=tool, arguments=arguments, observation=observations.get(call_id))
        for call_id, tool, arguments in calls
        if tool
    ]


def _is_person_turn(message: dict[str, Any]) -> bool:
    """A message the person wrote: a user message with text in it.

    Anthropic-format requests carry tool results in `user` messages too; those are
    the agent's own loop, not a new instruction from the person.
    """
    if str(message.get("role") or "") != "user":
        return False
    content = message.get("content")
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        return any(
            isinstance(b, dict) and b.get("type") == "text" and str(b.get("text") or "").strip()
            for b in content
        )
    return False


def _current_turn(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The messages since the person last wrote: the agent's work on this request.

    A conversation legitimately repeats itself across turns (change a seat, then
    confirm, then change it again); a runaway is the agent repeating itself with no
    new instruction in between. Counting across turns refused ordinary conversations.
    """
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if isinstance(message, dict) and _is_person_turn(message):
            return messages[index + 1 :]
    return messages


def _loop_budget() -> LoopBudget:
    """The deployment's declared `AGENTFOX_LOOP_*` budgets — the same ones
    `enforcement/limits.py::_budget_state` reads, so the proxy and the direct guard endpoint
    cannot disagree about what a runaway loop is."""
    settings = get_settings()
    return LoopBudget(
        max_steps=settings.loop_max_steps,
        max_repeats=settings.loop_max_repeats,
        max_cycle_length=settings.loop_max_cycle_length,
        max_steps_without_progress=settings.loop_max_steps_without_progress,
    )


def _record_loop_stop(
    session: Session, *, agent_slug: str | None, session_id: str, verdict, steps: list[Step]
) -> str | None:
    """Trace the refusal and raise a finding. Returns the trace id, or None.

    Never raises: a refusal that fails to record is still a correct refusal, and
    turning it into a 500 would replace a governed stop with an outage.
    """
    trace_id = None
    try:
        from agentfox.core.models import Agent, Decision
        from agentfox.platform.ledger.findings import raise_finding
        from agentfox.platform.ledger.trace import start_trace

        agent = (
            session.scalar(select(Agent).where(Agent.slug == agent_slug)) if agent_slug else None
        )
        trace = start_trace(
            session,
            agent_id=agent.id if agent else None,
            agent_slug=agent_slug,
            session_id=session_id,
        )
        trace_id = trace.id
        # The run is a stopped one: say so on the trace and record the decision, or the
        # dashboard shows an allowed run with nothing in it and no reason the agent failed.
        trace.verdict = "block"
        trace.summary = "Stopped: the agent kept repeating the same tool calls"[:200]
        session.add(
            Decision(
                trace_id=trace.id,
                agent_id=agent.id if agent else None,
                surface="input",
                verdict="block",
                mode="enforce",
                rules_fired_json=[
                    {
                        "rule_id": "loop.runaway",
                        "effect": "block",
                        "reason": verdict.reason,
                        "severity": "medium",
                        "controls": ["NOM-RTG-08"],
                    }
                ],
                taint_summary_json={"tools": [s.tool for s in steps], "session_id": session_id},
            )
        )
        # One finding per (agent, session): a loop that keeps being stopped in the same
        # session is one runaway with a count, not a row per refused step.
        raise_finding(
            session,
            type="agent_loop_stopped",
            severity="medium",
            title=f"Runaway tool loop stopped for '{agent_slug or 'unregistered agent'}'"[:300],
            subject_type="agent",
            subject_id=(agent_slug or session_id)[:120],
            fingerprint_parts=(session_id,),
            evidence={
                "decision": verdict.decision,
                "reason": verdict.reason,
                "step": verdict.step,
                "evidence": verdict.evidence,
                "session_id": session_id,
                "steps_seen": len(steps),
                "tools": [s.tool for s in steps],
                "trace_id": trace_id,
            },
            control_keys=["NOM-RTG-08"],
        )
        session.flush()
    except Exception:  # pragma: no cover - recording must not break the refusal
        log.warning("could not record a stopped agent loop", exc_info=True)
    return trace_id


def _govern_tool_loop(
    session: Session,
    *,
    agent_slug: str | None,
    session_id: str | None,
    messages: list[dict[str, Any]],
) -> JSONResponse | None:
    """A refusal when the client's tool loop has stopped getting anywhere, else None.

    Gated on the session header the route already reads. Without one there is no
    correlation key to attribute the run to, and guessing would mean one tenant's
    traffic could stop another's — so a client that supplies no session is left
    exactly as it was. Same for a request carrying no tool calls at all: the
    overwhelmingly common single-turn chat request must be untouched by this.
    """
    if not session_id:
        return None
    try:
        steps = _tool_steps(_current_turn(messages))
        if not steps:
            return None
        verdict = govern_loop(steps, budget=_loop_budget())
        if not verdict.stopped:
            return None
    except Exception:  # pragma: no cover - loop scoring must not break the call
        log.warning("loop governance failed; request proceeds", exc_info=True)
        return None

    trace_id = _record_loop_stop(
        session, agent_slug=agent_slug, session_id=session_id, verdict=verdict, steps=steps
    )
    budget = _loop_budget()
    result = EnforcementResult(
        verdict="block",
        effective_verdict="block",
        mode="enforce",
        trace_id=trace_id,
        reason=verdict.reason,
        # `loop.runaway` is the rule id the shipped tool-containment policy already
        # uses for exactly this condition (controls NOM-RTG-08), so an operator reading
        # a proxy refusal and one from `/v1/guard/tool_call` sees one vocabulary.
        rules_fired=[
            {
                "rule_id": "loop.runaway",
                "effect": "block",
                "reason": verdict.reason,
                "severity": "medium",
                "controls": ["NOM-RTG-08"],
                "evidence": {
                    "decision": verdict.decision,
                    "step": verdict.step,
                    **verdict.evidence,
                },
            }
        ],
        explanation={
            "control": "agent loop governance (PL-4, gap 0.4)",
            "decision": verdict.decision,
            "stopped_at_step": verdict.step,
            "steps_seen": len(steps),
            "tools": [s.tool for s in steps],
            "session_id": session_id,
            "budget": {
                "max_steps": budget.max_steps,
                "max_repeats": budget.max_repeats,
                "max_cycle_length": budget.max_cycle_length,
                "max_steps_without_progress": budget.max_steps_without_progress,
            },
        },
    )
    return _blocked_response(result)


# ---------------------------------------------------------------------------
# SSE rendering
# ---------------------------------------------------------------------------


def _sse(payload: Any) -> str:
    return f"data: {json.dumps(payload, default=str)}\n\n"


#: Request fields the gateway reads itself; everything else in a proxied request is
#: the client's and is forwarded to the provider untouched (`CompletionRequest`).
_GOVERNED_FIELDS = frozenset({"messages", "model", "stream", "stream_options", "system"})


def _passthrough(body: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in body.items() if k not in _GOVERNED_FIELDS}


def _openai_chunk(
    model: str,
    delta: str = "",
    finish: str | None = None,
    chunk_id: str = "",
    tool_calls: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if delta:
        out["content"] = delta
    if tool_calls:
        out["tool_calls"] = tool_calls
    return {
        "id": chunk_id or "chatcmpl-stream",
        "object": "chat.completion.chunk",
        "model": model,
        "choices": [{"index": 0, "delta": out, "finish_reason": finish}],
    }


def _stream_error_type(result) -> str:
    """A held stream says so, with the approval to retry with."""
    if result.escalated and result.approval_id:
        return "agentfox_approval_required"
    return "agentfox_policy_violation"


def _stream_openai(events, model: str):
    """Render enforced stream events as an OpenAI-compatible SSE stream.

    A block mid-stream emits an `error` event and then `[DONE]`, so a client that
    follows the OpenAI protocol terminates cleanly and *knows why* — rather than the
    silent truncation that a bare connection close would produce.
    """
    chunk_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
    for event in events:
        if event.kind == "delta":
            yield _sse(
                _openai_chunk(
                    model, delta=event.delta, chunk_id=chunk_id, tool_calls=event.tool_calls
                )
            )
        elif event.kind == "blocked":
            result = event.result
            yield _sse(
                {
                    "error": {
                        "type": _stream_error_type(result),
                        "message": result.reason or "blocked by policy",
                        # What the end user should see; a non-streamed block carries it
                        # in its 403 body, so a streaming app must get it here.
                        "user_message": result.user_message,
                        "approval_id": result.approval_id,
                        "verdict": result.verdict,
                        "applied_verdict": result.verdict,
                        "would_be_verdict": result.effective_verdict,
                        "trace_id": result.trace_id,
                        "decision_id": result.decision_id,
                        "rules_fired": result.rules_fired,
                        "entities": result.entities,
                    }
                }
            )
            yield "data: [DONE]\n\n"
            return
        elif event.kind == "done":
            yield _sse(
                _openai_chunk(model, finish=event.finish_reason or "stop", chunk_id=chunk_id)
            )
            if event.usage:
                # OpenAI's own final chunk shape for `stream_options.include_usage`.
                prompt = int(event.usage.get("input_tokens", 0))
                completion = int(event.usage.get("output_tokens", 0))
                yield _sse(
                    {
                        "id": chunk_id,
                        "object": "chat.completion.chunk",
                        "model": model,
                        "choices": [],
                        "usage": {
                            "prompt_tokens": prompt,
                            "completion_tokens": completion,
                            "total_tokens": prompt + completion,
                        },
                    }
                )
            # Trailing governance metadata: verdict is only knowable at the end, and
            # headers were already flushed when the stream opened.
            yield _sse(
                {"agentfox": with_verdict_aliases(event.result.to_json()) if event.result else {}}
            )
            yield "data: [DONE]\n\n"
            return
    yield "data: [DONE]\n\n"


def _stream_anthropic(events, model: str):
    """Render as Anthropic message-stream events."""
    yield _sse(
        {
            "type": "message_start",
            "message": {
                "id": f"msg_{uuid.uuid4().hex[:12]}",
                "model": model,
                "role": "assistant",
                "content": [],
            },
        }
    )
    yield _sse(
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}
    )
    for event in events:
        if event.kind == "delta":
            yield _sse(
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": event.delta},
                }
            )
        elif event.kind == "blocked":
            result = event.result
            yield _sse(
                {
                    "type": "error",
                    "error": {
                        "type": _stream_error_type(result),
                        "message": result.reason or "blocked by policy",
                        "user_message": result.user_message,
                        "approval_id": result.approval_id,
                        "trace_id": result.trace_id,
                        "rules_fired": result.rules_fired,
                    },
                }
            )
            return
        elif event.kind == "done":
            yield _sse({"type": "content_block_stop", "index": 0})
            yield _sse(
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": event.finish_reason or "end_turn"},
                    "usage": event.usage,
                    "agentfox": with_verdict_aliases(event.result.to_json())
                    if event.result
                    else {},
                }
            )
            yield _sse({"type": "message_stop"})
            return


def _stream_headers(trace_hint: str = "") -> dict[str, str]:
    return {
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",
        "X-AgentFox-Streaming": "enforced",
        "X-AgentFox-Trace": trace_hint,
    }


def _tool_hook(value: str | None) -> bool:
    """`X-AgentFox-Tool-Hook: 1`: the caller checks each tool call again as it runs
    (the OpenClaw plugin, for one), so that hook, not this proxy, spends approvals.
    Only the caller's own approved calls are affected, and the caller runs its tools
    anyway; the hold the proxy would return is advice it could already ignore."""
    return (value or "").strip().lower() in {"1", "true", "yes"}


@router.post("/v1/chat/completions", summary="OpenAI-compatible inline proxy")
async def chat_completions(
    request: Request,
    session: Session = Depends(db),
    credential: str | None = Depends(agent_credential),
    x_agentfox_agent: Annotated[str | None, Header()] = None,
    x_agentfox_session: Annotated[str | None, Header()] = None,
    x_agentfox_environment: Annotated[str | None, Header()] = None,
    x_agentfox_intent: Annotated[str | None, Header()] = None,
    x_agentfox_trust: Annotated[str | None, Header()] = None,
    x_agentfox_provider: Annotated[str | None, Header()] = None,
    x_agentfox_stream_mode: Annotated[str | None, Header()] = None,
    x_agentfox_approval: Annotated[str | None, Header()] = None,
    x_agentfox_tool_hook: Annotated[str | None, Header()] = None,
) -> Any:
    _refuse_anonymous_provider_choice(request, credential, x_agentfox_provider)
    body = await request.json()
    enforcer = Enforcer(session)
    enforcer.approvals_spent_by_hook = _tool_hook(x_agentfox_tool_hook)
    evidence = _evidence_from_body(session, body)

    # Ahead of the stream branch so a streaming client is governed identically — a
    # runaway loop that escapes by setting `"stream": true` is not governed.
    refusal = _govern_tool_loop(
        session,
        agent_slug=x_agentfox_agent,
        session_id=x_agentfox_session,
        messages=body.get("messages", []),
    )
    if refusal is not None:
        return refusal

    if body.get("stream"):
        # Honour the caller's protocol: ignoring this flag and returning a
        # non-streaming body would break every streaming client without telling it
        # anything.
        events = enforcer.run_completion_stream(
            agent_slug=x_agentfox_agent,
            messages=body.get("messages", []),
            model=body.get("model", "default"),
            provider=x_agentfox_provider,
            credential=credential,
            environment=x_agentfox_environment or "production",
            session_id=x_agentfox_session,
            intent=x_agentfox_intent,
            trust_map=_trust_map(x_agentfox_trust),
            correlation=dict(request.headers),
            temperature=float(body.get("temperature", 0.0)),
            max_tokens=body.get("max_tokens"),
            mode=x_agentfox_stream_mode,
            passthrough=_passthrough(body),
            passthrough_protocol="openai",
            evidence=evidence,
            approval_id=x_agentfox_approval,
        )
        events = _recording_turn(
            events,
            session,
            agent_slug=x_agentfox_agent,
            session_id=x_agentfox_session,
            messages=body.get("messages", []),
            response_format=body.get("response_format"),
        )
        return StreamingResponse(
            _stream_openai(events, body.get("model", "")),
            media_type="text/event-stream",
            headers=_stream_headers(),
        )

    # Off the event loop: this waits on the model, and an `async` route that blocks
    # stops the worker from serving anything else meanwhile.
    result, response = await run_in_threadpool(
        enforcer.run_completion,
        agent_slug=x_agentfox_agent,
        messages=body.get("messages", []),
        model=body.get("model", "default"),
        provider=x_agentfox_provider,
        credential=credential,
        environment=x_agentfox_environment or "production",
        session_id=x_agentfox_session,
        intent=x_agentfox_intent,
        trust_map=_trust_map(x_agentfox_trust),
        correlation=dict(request.headers),
        temperature=float(body.get("temperature", 0.0)),
        max_tokens=body.get("max_tokens"),
        evidence=evidence,
        approval_id=x_agentfox_approval,
        passthrough=_passthrough(body),
        passthrough_protocol="openai",
    )
    if result.blocked:
        return _blocked_response(result)
    if result.escalated:
        return _held_response(result)
    _record_turn(
        session,
        agent_slug=x_agentfox_agent,
        session_id=x_agentfox_session,
        trace_id=result.trace_id,
        messages=body.get("messages", []),
        answer=response.text,
        response_format=body.get("response_format"),
    )
    return JSONResponse(content=response.to_openai(body.get("model", "")), headers=_headers(result))


@router.post("/v1/messages", summary="Anthropic-compatible inline proxy")
async def messages(
    request: Request,
    session: Session = Depends(db),
    credential: str | None = Depends(agent_credential),
    x_agentfox_agent: Annotated[str | None, Header()] = None,
    x_agentfox_session: Annotated[str | None, Header()] = None,
    x_agentfox_environment: Annotated[str | None, Header()] = None,
    x_agentfox_intent: Annotated[str | None, Header()] = None,
    x_agentfox_trust: Annotated[str | None, Header()] = None,
    x_agentfox_provider: Annotated[str | None, Header()] = None,
    x_agentfox_stream_mode: Annotated[str | None, Header()] = None,
    x_agentfox_approval: Annotated[str | None, Header()] = None,
    x_agentfox_tool_hook: Annotated[str | None, Header()] = None,
) -> Any:
    _refuse_anonymous_provider_choice(request, credential, x_agentfox_provider)
    body = await request.json()
    payload = list(body.get("messages", []))
    if body.get("system"):
        payload = [{"role": "system", "content": body["system"]}, *payload]

    enforcer = Enforcer(session)
    enforcer.approvals_spent_by_hook = _tool_hook(x_agentfox_tool_hook)
    evidence = _evidence_from_body(session, body)

    refusal = _govern_tool_loop(
        session,
        agent_slug=x_agentfox_agent,
        session_id=x_agentfox_session,
        messages=payload,
    )
    if refusal is not None:
        return refusal

    if body.get("stream"):
        events = enforcer.run_completion_stream(
            agent_slug=x_agentfox_agent,
            messages=payload,
            model=body.get("model", "default"),
            provider=x_agentfox_provider,
            credential=credential,
            environment=x_agentfox_environment or "production",
            session_id=x_agentfox_session,
            intent=x_agentfox_intent,
            trust_map=_trust_map(x_agentfox_trust),
            correlation=dict(request.headers),
            temperature=float(body.get("temperature", 0.0)),
            max_tokens=body.get("max_tokens"),
            mode=x_agentfox_stream_mode,
            passthrough=_passthrough(body),
            passthrough_protocol="anthropic",
            evidence=evidence,
            approval_id=x_agentfox_approval,
        )
        # As on the OpenAI route: a streamed reply is a turn too.
        events = _recording_turn(
            events,
            session,
            agent_slug=x_agentfox_agent,
            session_id=x_agentfox_session,
            messages=payload,
        )
        return StreamingResponse(
            _stream_anthropic(events, body.get("model", "")),
            media_type="text/event-stream",
            headers=_stream_headers(),
        )

    # Off the event loop: this waits on the model, and an `async` route that blocks
    # stops the worker from serving anything else meanwhile.
    result, response = await run_in_threadpool(
        enforcer.run_completion,
        agent_slug=x_agentfox_agent,
        messages=payload,
        model=body.get("model", "default"),
        provider=x_agentfox_provider,
        credential=credential,
        environment=x_agentfox_environment or "production",
        session_id=x_agentfox_session,
        intent=x_agentfox_intent,
        trust_map=_trust_map(x_agentfox_trust),
        correlation=dict(request.headers),
        temperature=float(body.get("temperature", 0.0)),
        max_tokens=body.get("max_tokens"),
        evidence=evidence,
        approval_id=x_agentfox_approval,
        passthrough=_passthrough(body),
        passthrough_protocol="anthropic",
    )
    if result.blocked:
        return _blocked_response(result)
    if result.escalated:
        return _held_response(result)
    _record_turn(
        session,
        agent_slug=x_agentfox_agent,
        session_id=x_agentfox_session,
        trace_id=result.trace_id,
        messages=payload,
        answer=response.text,
    )
    return JSONResponse(
        content=response.to_anthropic(body.get("model", "")), headers=_headers(result)
    )


# ---------------------------------------------------------------------------
# Direct guard endpoints — for teams that keep their own provider calls
# ---------------------------------------------------------------------------


class McpCallRequest(BaseModel):
    server: str
    tool: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    provenance: dict[str, str] = Field(default_factory=dict)
    # The gateway cannot dial an arbitrary MCP server on the caller's behalf without
    # becoming an SSRF surface, so the caller supplies the result it got and we govern
    # both edges of it. Enforcement is inline either way; only the transport moves.
    result: Any = None


@router.post(
    "/v1/mcp/call",
    summary="Govern an MCP tool call",
    responses={
        200: {
            "description": (
                "The call was allowed. The body carries the governed `result` and the "
                "decision fields."
            )
        },
        403: {
            "description": (
                "The call was refused. A block has `verdict` `block`; an escalation has "
                "`verdict` `escalate` and an `approval_id`."
            )
        },
    },
)
def mcp_call(
    payload: McpCallRequest,
    session: Session = Depends(db),
    credential: str | None = Depends(agent_credential),
    x_agentfox_agent: Annotated[str | None, Header()] = None,
    x_agentfox_intent: Annotated[str | None, Header()] = None,
) -> Any:
    """Govern one MCP call for callers that are not in-process Python.

    Pre-call the arguments are authorised against the tool's capability and taint
    ceiling; post-call the result is evaluated on the ``tool_result`` surface and
    returned redacted where policy says so.

    An allow returns HTTP 200 with the governed ``result`` and decision fields. A
    block returns HTTP 403 in the ``error`` envelope from ``_blocked_response``. An
    escalation is a refusal on this transport too: it returns the same HTTP 403
    envelope with ``verdict`` ``escalate`` and ``approval_id``, not the 428 used by
    the provider proxy routes. The difference from ``/v1/guard/tool_call`` is
    deliberate: this route sits in front of an MCP client that expects an HTTP
    error, while the guard route is a decision API whose caller reads the verdict.
    """
    from agentfox.frameworks.mcp import McpGovernor

    governor = McpGovernor(
        session=session,
        agent_slug=x_agentfox_agent or "",
        server_name=payload.server,
        credential=credential,
        intent=x_agentfox_intent,
    )
    outcome = governor.call(
        payload.tool,
        payload.arguments,
        provenance=payload.provenance or None,
        transport=lambda _t, _a: payload.result,
    )
    decision = outcome.post_decision or outcome.pre_decision
    if not outcome.allowed and decision is not None:
        return _blocked_response(decision)
    return JSONResponse(
        content={"result": outcome.result, **with_verdict_aliases(outcome.to_json())}
    )


class GuardContentRequest(BaseModel):
    agent: str
    content: str
    surface: str = "input"
    taint_source: str = "user"
    intent: str | None = None
    # Accepted so a caller guarding an input and then its output can tie the two
    # together into one trace instead of two unrelated ones. Optional, because the
    # commonest integration is a single call in a middleware that has no id to give.
    session_id: str | None = None
    trace_id: str | None = None
    #: "production" unless the caller says otherwise. The dashboard's "Try it" sends
    #: "playground", which every dashboard view excludes by default.
    environment: str | None = None
    #: The passages the answer was built from, for the grounding checks (the
    #: built-in one and the opt-in `grounding.nli` model). Optional.
    context: list[str] | None = None
    # With `surface: "completion"`, the facts the caller observed when the agent
    # claimed to be done — `{"work_verified": true}` — which `completion_requires`
    # rules check. Without a way to send them, every completion claim over HTTP was
    # held by `completion.unverified_claim`. A fact not reported counts as unmet.
    completion: dict[str, Any] | None = None
    #: What the model call cost, for the Cost view: `{"model": "gpt-4o-mini",
    #: "input_tokens": 812, "output_tokens": 140}`, usually sent with the output.
    #: A caller that already knows the price can send `cost_usd` instead.
    usage: dict[str, Any] | None = None
    #: With `surface: "tool_result"`: the tool that produced `content` (so a custom
    #: condition scoped to a tool applies to it), and the error it raised if it
    #: failed. Recorded as a step on the run, so a tool that throws shows under
    #: Failed steps; the result itself is checked like any untrusted text.
    tool: str | None = None
    error: str | None = None
    #: The resend of a message a person approved (its `approval_id` came back when it
    #: was held). The same content passes once; different content is held again.
    approval_id: str | None = None


class GuardToolCallRequest(BaseModel):
    agent: str
    tool: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    # Per-argument provenance the caller declares (`{"recipient": "tool_result"}`).
    # Always wins over inference.
    provenance: dict[str, str] = Field(default_factory=dict)
    # The conversation that led to this call, in OpenAI's or Anthropic's shape. With
    # it, an undeclared argument's provenance is inferred by finding the value in it
    # (a payee copied out of a tool result is `tool_result`), and `prior_tools`
    # defaults to the tools it already called. Without it — and without
    # `provenance` — nothing is known about where an argument came from, and it is
    # treated as untainted.
    messages: list[dict[str, Any]] | None = None
    # Which of `messages` the caller vouches for, as `X-AgentFox-Trust` does on the
    # proxy routes: index -> source.
    trust: dict[str, str] | None = None
    intent: str | None = None
    prior_tools: list[str] = Field(default_factory=list)
    # A caller that already tracks its own step history (tool, arguments,
    # observation) can pass it so the real LoopGovernor sees alternating cycles and
    # stalled runs, not just a per-tool repeat count. Must default to None, not [] —
    # _budget_state() branches on `prior_steps is not None`, so an empty list from a
    # caller that never heard of this field would silently disable the old
    # repeats>=3 fallback instead of falling through to it.
    prior_steps: list[dict[str, Any]] | None = None
    session_id: str | None = None
    environment: str | None = None
    # The retry of a call a person approved. The same agent, tool and
    # arguments run once; anything else escalates as it would have without it.
    approval_id: str | None = None
    # For a caller that cannot carry `approval_id` back (a voice platform, a gateway
    # interceptor): without one, an approval a person granted for this exact agent,
    # tool and arguments is found and spent, once. Off by default, so an SDK caller
    # that holds its approval ids is never let through on a match it did not ask for.
    redeem_approved: bool = False
    #: What the caller will do with the verdict, so a containment finding says whether
    #: the call was really stopped: "enforced", "all" (strict) or "none" (observe).
    #: `agentfox.auto()` reporting to this gateway sends its own mode here.
    in_process: Literal["enforced", "all", "none"] = "enforced"
    #: The one-liner's carve-out: while nobody has granted this agent any tool, a
    #: missing grant is recorded but not applied, so adding `agentfox.auto()` does not
    #: refuse every tool an existing app already uses. The response lists the rules
    #: it waived in `waived_rules`.
    waive_ungranted: bool = False
    #: The tool's declaration as the caller's request carried it (name, description,
    #: parameters), or {} for none. When present, a tool seen for the first time is
    #: registered with an inferred impact for a person to confirm, as `auto()` does
    #: in process.
    declare: dict[str, Any] | None = None
    # The person the agent acts for: a subject (an OIDC `sub`, an employee id) or
    # {"subject", "groups", "attributes"}. Sent to the workspace's access checks
    # (`agentfox_ee.access_checks`, when installed); a bare subject picks up the
    # groups of a registered principal.
    principal: str | dict[str, Any] | None = None


def _principal_for(session: Session, agent_slug: str, value: Any) -> Any:
    """A bare subject, filled in with a registered principal's groups if there is one."""
    if not isinstance(value, str) or not value.strip():
        return value
    from agentfox.core.models import Agent, EndUserPrincipal

    agent_id = session.scalar(select(Agent.id).where(Agent.slug == agent_slug))
    known = session.scalars(
        select(EndUserPrincipal).where(EndUserPrincipal.subject == value.strip())
    ).all()
    match = next((p for p in known if p.agent_id == agent_id), None) or next(
        (p for p in known if p.agent_id is None), None
    )
    if match is None:
        return value
    return {"subject": match.subject, "groups": list(match.groups or [])}


def _reported_usage(
    reported: dict[str, Any] | None, trace: Any
) -> tuple[dict[str, Any] | None, float]:
    """Add what this call reports to what the trace has already spent.

    Guarding the input and then the output is two calls on one trace; usage usually
    arrives with the second, and either may carry it, so it adds up.
    """
    from agentfox.platform.providers.remote import estimate_cost

    so_far = dict(trace.token_usage_json or {})
    cost = float(trace.cost_usd or 0.0)
    if not reported:
        return (so_far or None), cost
    inp = int(reported.get("input_tokens") or reported.get("prompt_tokens") or 0)
    out = int(reported.get("output_tokens") or reported.get("completion_tokens") or 0)
    model = str(reported.get("model") or "")
    if reported.get("cost_usd") is not None:
        cost += float(reported["cost_usd"])
    else:
        cost += estimate_cost(model, inp, out)
    so_far["input_tokens"] = int(so_far.get("input_tokens", 0)) + inp
    so_far["output_tokens"] = int(so_far.get("output_tokens", 0)) + out
    if model:
        so_far["model"] = model
    return so_far, cost


@router.post("/v1/guard/input", summary="Enforce on an input without proxying")
@router.post("/v1/guard/output", summary="Enforce on an output without proxying")
def guard_content(
    payload: GuardContentRequest,
    request: Request,
    session: Session = Depends(db),
    # Like every other guard route: an agent key, when presented, must verify (a bad
    # one is a 401) and binds the agent's tenant. Without it the route would ignore
    # the Authorization header entirely, so a wrong or revoked key would "work".
    _credential: str | None = Depends(agent_credential),
) -> dict[str, Any]:
    """Enforce on content without proxying.

    The route's first line is kept short because `scripts/gen/api_routes.py` uses it as
    this operation's label in the API route table.

    `verdict`/`applied_verdict` is what happened; `effective_verdict`/
    `would_be_verdict` is what the bound policy says should happen, which in observe
    mode is the one that did not take effect. Gate on the applied one.
    """
    from agentfox.core.config import get_settings
    from agentfox.core.models import Trace
    from agentfox.platform.ledger.trace import (
        commit_before_checks,
        end_trace,
        note_refusal,
        start_trace,
    )
    from agentfox.platform.registry.service import slugify

    surface = "output" if request.url.path.endswith("/output") else payload.surface

    # A governed request is a trace of one step, and recording it as one is what
    # makes this integration visible.
    #
    # The three other guard routes — tool_call, memory_write, agent_message — have
    # always called `start_trace`. This one, the most used of the four, did not, and
    # the consequence was out of all proportion to the omission: `Trace` is what the
    # Traces page lists, what `/api/onboarding` reads to decide whether anything is
    # connected at all, what gives an agent a last-seen, and what the control
    # telemetry computes effectiveness from. So a team integrating through
    # `/v1/guard/input` — the lower-friction path, and the one picked by anyone
    # unwilling to route every model call through a new proxy — could govern
    # thousands of requests and still be told "Nothing is sending traffic yet", with
    # the findings from those very requests counted in the header above the message.
    #
    # Same class of bug as the one `_record_turn` at the top of this module exists to
    # fix: a capability wired to the SDK path only, and silently absent for everyone
    # on the HTTP one.
    enforcer = Enforcer(session)
    if payload.context:
        enforcer.evidence = {
            **enforcer.evidence,
            "chunks": [{"text": c} for c in payload.context if c],
        }
    if payload.tool:
        enforcer.evidence = {**enforcer.evidence, "tool": payload.tool}
    # Resolve before starting the trace so the trace carries an agent id, which is
    # what gives the agent a last-seen and lets the Traces page filter by agent.
    # `resolve` also registers an unknown slug as shadow traffic, which is the
    # behaviour this path is documented to have and did not reach from here.
    agent, _identity, _shadow = enforcer.resolve(payload.agent)
    # Reuse rather than insert when the caller names a trace that already exists:
    # guarding the input and then the output is two calls about one request, and the
    # whole point of accepting `trace_id` is to let a caller say so. `start_trace`
    # always inserts, so passing a known id straight through turned the second call
    # into a 500 on a primary-key collision — the integration would have worked right
    # up until the moment somebody used the field as documented.
    trace = session.get(Trace, payload.trace_id) if payload.trace_id else None
    if trace is None:
        trace = start_trace(
            session,
            agent_id=agent.id if agent else None,
            agent_slug=slugify(payload.agent),
            session_id=payload.session_id,
            environment=payload.environment or "production",
            intent=payload.intent,
            trace_id=payload.trace_id,
        )
    # What the person asked, not a tool's output checked as input (``auto()`` checks a
    # tool's result this way before the model reads it): that read as the run's
    # request on Activity.
    if surface == "input" and payload.taint_source == "user" and not trace.summary:
        trace.summary = summarize(payload.content)
        record_input(session, trace, payload.content)
    if surface == "tool_result" and (payload.tool or payload.error):
        from agentfox.platform.ledger.trace import add_span

        add_span(
            session,
            trace,
            kind="tool",
            name=payload.tool or "tool",
            status="error" if payload.error else "ok",
            error=(payload.error or None) and payload.error[:2000],
        )
        if payload.error and trace.status == "ok":
            trace.status = "error"
    commit_before_checks(session)
    if surface == "completion":
        # The completion gate: the claim is checked like any output, and the
        # caller's reported facts decide the `completion_requires` rules.
        result = enforcer.guard_completion(
            agent_slug=payload.agent,
            claim=payload.content,
            completion=payload.completion or {},
            trace=trace,
        ).to_json()
    else:
        result = enforcer.check_content(
            agent_slug=payload.agent,
            content=payload.content,
            surface=surface,
            taint_source=payload.taint_source,
            trace=trace,
            approval_id=payload.approval_id,
        )
        note_refusal(session, trace, result, surface=surface)
        if surface == "output" and result.get("verdict") not in ("block", "escalate"):
            # The reply the user got (the rewrite, when there is one), masked: what
            # online scoring, drift and a test made from this run read.
            record_output(
                session, trace, result.get("content") or payload.content, agent=payload.agent
            )
        if surface == "input" and result.get("verdict") not in ("block", "escalate"):
            # What the agent may answer, as on the model proxy. An app that calls the
            # model itself and checks here would otherwise never abstain: the
            # question outside the boundary went straight to the model.
            abstain = enforcer._answerability_gate(
                agent, trace, [{"role": "user", "content": payload.content}]
            )
            if abstain is not None:
                trace.verdict = abstain.verdict
                result = {
                    **abstain.to_json(),
                    # The content check's decision stays the one this call names: it
                    # holds the detector runs a rule's saved example replays.
                    "decision_id": result.get("decision_id") or abstain.decision_id,
                    # The abstention is what the user should hear.
                    "user_message": abstain.content or abstain.reason,
                }
    # `evaluate` raises the trace's verdict to the strongest thing that happened on
    # it, so ending it must not overwrite that with the default: a second guard call
    # on the same trace_id that allows must not erase the first one that blocked.
    usage, cost = _reported_usage(payload.usage, trace)
    if usage and usage.get("model") and not trace.model:
        # So Cost by model can split runs checked here, not only proxied ones.
        trace.model = str(usage["model"])
    end_trace(
        session, trace, verdict=trace.verdict, status=trace.status, usage=usage, cost_usd=cost
    )
    # On this route too, and on every verdict rather than only the blocking ones:
    # the commonest question about an *allowed* request is "why did you flag it and
    # let it through", which is the same page.
    console = (getattr(get_settings(), "console_url", "") or "").rstrip("/")
    if console:
        result["explain_url"] = f"{console}/app/traces/{trace.id}"
    return with_verdict_aliases(result)


@router.post(
    "/v1/guard/tool_call",
    summary="Authorise a tool call",
    responses={
        200: {
            "description": (
                "The decision. An allow, a block and an escalation all return HTTP 200; "
                "read `verdict`. An escalation carries `approval_id`."
            )
        }
    },
)
def guard_tool_call(
    payload: GuardToolCallRequest,
    session: Session = Depends(db),
    credential: str | None = Depends(agent_credential),
) -> dict[str, Any]:
    """Authorise a tool call.

    An argument's provenance comes from `provenance` when the caller declares it,
    and is otherwise inferred from `messages`, the conversation that led to the
    call. With neither, the gateway has nothing to infer from and the arguments
    count as untainted: taint rules cannot fire.

    Every decision returns HTTP 200, including ``verdict`` ``block``: this is a
    decision API, so the caller reads the verdict and chooses whether to run the
    tool. An allow is ``verdict`` ``allow``; an escalation is ``verdict``
    ``escalate`` with ``approval_id`` in the same 200 body. Unlike
    ``/v1/mcp/call``, a block is not translated into an HTTP error here.
    """
    return authorise_tool_call(session, payload, credential)


def authorise_tool_call(
    session: Session, payload: GuardToolCallRequest, credential: str | None
) -> dict[str, Any]:
    """`POST /v1/guard/tool_call`'s decision, for the routes that translate another
    platform's tool-call webhook into it (``routes/platform_hooks.py``)."""
    from agentfox.capabilities.detection import TaintTracker
    from agentfox.platform.ledger.trace import commit_before_checks, note_refusal, start_trace
    from agentfox.platform.registry.service import slugify

    enforcer = Enforcer(session)
    agent, _identity, _shadow = enforcer.resolve(payload.agent, credential)
    trace = start_trace(
        session,
        agent_id=agent.id if agent else None,
        agent_slug=slugify(payload.agent),
        session_id=payload.session_id,
        environment=payload.environment or "production",
        intent=payload.intent,
    )
    commit_before_checks(session)
    tracker, prior_tools = None, payload.prior_tools
    if payload.messages:
        tracker = TaintTracker(trace_id=trace.id)
        called = tracker.mark_messages(payload.messages, payload.trust)
        prior_tools = prior_tools or called
    approval_id = payload.approval_id
    if approval_id is None and payload.redeem_approved and agent is not None:
        from agentfox.platform.identity.service import find_approved

        approval_id = find_approved(
            session, agent_id=agent.id, tool_key=payload.tool, arguments=payload.arguments
        )
    if payload.declare is not None:
        from agentfox.platform.registry.service import register_called_tool

        register_called_tool(session, payload.tool, payload.declare or None)
    exempt: frozenset[str] = frozenset()
    if payload.waive_ungranted:
        from agentfox.core.vocab import CAPABILITY_REFUSAL_RULE_IDS
        from agentfox.platform.identity.service import holds_any_grant

        if not holds_any_grant(session, _identity):
            exempt = frozenset(CAPABILITY_REFUSAL_RULE_IDS)
    result = enforcer.guard_tool_call(
        in_process=payload.in_process,
        exempt_rules=exempt,
        agent_slug=payload.agent,
        tool_key=payload.tool,
        arguments=payload.arguments,
        provenance=payload.provenance,
        intent=payload.intent,
        trace=trace,
        tracker=tracker,
        credential=credential,
        prior_tools=prior_tools,
        prior_steps=payload.prior_steps,
        approval_id=approval_id,
        principal=_principal_for(session, payload.agent, payload.principal),
    )
    body = result.to_json()
    if exempt:
        body["waived_rules"] = sorted(exempt)
    note_refusal(session, trace, body, surface="tool_args", tool=payload.tool)
    return with_verdict_aliases(body)


class GuardMemoryWriteRequest(BaseModel):
    agent: str
    content: str
    subject: str | None = None
    taint_source: str = "user"
    provenance: dict[str, Any] = Field(default_factory=dict)
    verified_by: str | None = None
    ttl_seconds: int | None = None
    session_id: str | None = None


@router.post("/v1/guard/memory_write", summary="Authorise a memory write")
def guard_memory_write(
    payload: GuardMemoryWriteRequest,
    session: Session = Depends(db),
    credential: str | None = Depends(agent_credential),
) -> dict[str, Any]:
    from agentfox.platform.ledger.trace import commit_before_checks, start_trace
    from agentfox.platform.registry.service import slugify

    enforcer = Enforcer(session)
    agent, _identity, _shadow = enforcer.resolve(payload.agent, credential)
    trace = start_trace(
        session,
        agent_id=agent.id if agent else None,
        agent_slug=slugify(payload.agent),
        session_id=payload.session_id,
    )
    commit_before_checks(session)
    result = enforcer.guard_memory_write(
        agent_slug=payload.agent,
        content=payload.content,
        subject=payload.subject,
        taint_source=payload.taint_source,
        provenance=payload.provenance,
        verified_by=payload.verified_by,
        ttl_seconds=payload.ttl_seconds,
        trace=trace,
        credential=credential,
    )
    return with_verdict_aliases(result.to_json())


class GuardAgentMessageRequest(BaseModel):
    sender: str
    content: str
    recipient: str | None = None
    nonce: str | None = None
    timestamp: float | None = None
    signature: str | None = None
    session_id: str | None = None


@router.post("/v1/guard/agent_message", summary="Authorise an inter-agent message")
def guard_agent_message(
    payload: GuardAgentMessageRequest,
    session: Session = Depends(db),
    credential: str | None = Depends(agent_credential),
) -> dict[str, Any]:
    from agentfox.platform.ledger.trace import commit_before_checks, start_trace
    from agentfox.platform.registry.service import slugify

    enforcer = Enforcer(session)
    agent, _identity, _shadow = enforcer.resolve(payload.sender, credential)
    trace = start_trace(
        session,
        agent_id=agent.id if agent else None,
        agent_slug=slugify(payload.sender),
        session_id=payload.session_id,
    )
    commit_before_checks(session)
    result = enforcer.guard_agent_message(
        sender_slug=payload.sender,
        content=payload.content,
        recipient_slug=payload.recipient,
        nonce=payload.nonce,
        timestamp=payload.timestamp,
        signature=payload.signature,
        trace=trace,
    )
    return with_verdict_aliases(result.to_json())


# ---------------------------------------------------------------------------
# OTLP ingest — the zero-integration surface
# ---------------------------------------------------------------------------


@router.post("/v1/traces", summary="OTLP/HTTP trace ingest")
async def ingest_traces(
    request: Request,
    session: Session = Depends(db),
    _credential: str | None = Depends(ingest_credential),
) -> Any:
    """OTLP/HTTP trace ingest

    Accepts protobuf (`application/x-protobuf`, what the OpenTelemetry exporters send by
    default) and JSON, either one gzip-compressed. A protobuf request gets the empty
    protobuf `ExportTraceServiceResponse` the OTLP spec asks for; a JSON request gets
    the ingest summary.
    """
    from agentfox.exporters.otel import (
        PROTOBUF_CONTENT_TYPE,
        OtlpDecodeError,
        decode_otlp_body,
    )

    content_type = request.headers.get("content-type")
    try:
        payload = decode_otlp_body(
            await request.body(),
            content_type=content_type,
            content_encoding=request.headers.get("content-encoding"),
        )
    except OtlpDecodeError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    summary = ingest_otlp(session, payload)

    # Passive observation is enough to populate the registry and raise shadow-agent
    # findings — a team gets Pillars 1 and 5 without changing a line of code.
    from agentfox.platform.registry.service import observe_agent

    for slug in summary.get("agents_seen", []):
        observe_agent(
            session,
            slug,
            framework=summary.get("frameworks", {}).get(slug),
        )
    summary["shadow_agents"] = detect_shadow_agents(session)
    if (content_type or "").split(";", 1)[0].strip().lower() == PROTOBUF_CONTENT_TYPE:
        # An empty ExportTraceServiceResponse (full success) serialises to zero bytes.
        return Response(content=b"", media_type=PROTOBUF_CONTENT_TYPE)
    return summary
