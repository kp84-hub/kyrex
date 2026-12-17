"""Bounded Jev routing authority for Kyrex Chat.

Jev is a routing control plane only. It may select from host-supplied legal
execution routes and, for coordinator turns, from a host-supplied safe Bot
roster. Kyrex remains authoritative for reasoning, capability/policy checks,
request parsing, approvals, tool execution, retries/fallback, and user-facing
output.

Every Jev decision fails back to the caller's deterministic route/target on
transport errors, malformed answers, low confidence, or unavailable choices.
Routing telemetry is metadata-only and never persists the request text.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from kyrex.decision import JevClient, JevError, RISK_QUESTION

_TRUE = frozenset({"1", "true", "yes", "on"})

ROUTE_DESCRIPTIONS = {
    "engine": "Conversational/read-only Kyrex engine; no durable external write action.",
    "repo": "Developer executor for repository edits, commands, tests, and code changes.",
    "browser": "Read-only Browser Bot navigation and page reading through an allowed host.",
    "calendar": "Read-only calendar lookup/listing.",
    "calendar_write": "Create or schedule a calendar event through the Calendar Writer.",
    "calendar_delete": "Prepare deletion of one calendar event for explicit owner approval.",
}

# Used only to prevent a review-required Jev recommendation from increasing
# authority relative to the deterministic route. It never grants authority.
_ROUTE_IMPACT = {
    "engine": 0,
    "calendar": 0,
    "browser": 1,
    "repo": 2,
    "calendar_write": 2,
    "calendar_delete": 3,
}

REVIEW_QUESTION = {
    "type": "noul",
    "instructions": (
        "This request should receive explicit human review before Kyrex moves "
        "to a more privileged or side-effecting execution route."
    ),
}


def enabled_from_env() -> bool:
    remote_url = os.environ.get("KYREX_JEV_ROUTER_URL", "").strip()
    remote_token = os.environ.get("KYREX_JEV_ROUTER_TOKEN", "").strip()
    credentials_ready = (bool(remote_token) if remote_url else
                         bool(os.environ.get("TYPESAFE_API_KEY", "").strip()))
    return (
        os.environ.get("KYREX_JEV_ROUTING", "").strip().lower() in _TRUE
        and credentials_ready
    )


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never forward the VPS credential to a redirect target.
        return None


class RemoteJevClient:
    """Call the authenticated Jev decision service hosted on the OVH VPS."""

    def __init__(self, url: str, token: str, timeout: float = 3.0):
        parsed = urllib.parse.urlsplit(url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username
                or parsed.password or parsed.query or parsed.fragment
                or parsed.path.rstrip("/") != "/v1/decide"):
            raise JevError("KYREX_JEV_ROUTER_URL must be an HTTPS /v1/decide URL")
        if len(token) < 32 or any(char.isspace() for char in token):
            raise JevError("KYREX_JEV_ROUTER_TOKEN must be at least 32 characters")
        self._url = url.rstrip("/")
        self._token = token
        self._timeout = timeout
        self._opener = urllib.request.build_opener(_NoRedirect())

    def decide(self, state, questions):
        started = time.monotonic()
        payload = json.dumps({"state": state, "questions": questions}).encode("utf-8")
        if len(payload) > 65_536:
            raise JevError("Jev routing request exceeds the size limit")
        request = urllib.request.Request(
            self._url, data=payload, method="POST", headers={
                "Authorization": "Bearer " + self._token,
                "Content-Type": "application/json",
                "Accept": "application/json",
            })
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                if response.headers.get_content_type() != "application/json":
                    raise JevError("Remote Jev router returned a non-JSON response")
                raw = response.read(1_048_577)
                if len(raw) > 1_048_576:
                    raise JevError("Remote Jev router response exceeds the size limit")
                body = json.loads(raw)
        except JevError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            # Do not expose URLs, tokens, or response bodies in routing logs.
            raise JevError(f"Remote Jev router unavailable ({type(exc).__name__})") from exc
        from kyrex.decision import _MODEL_ID, _parse_result, log_decision
        result = _parse_result(body)
        requested = body.get("requested_model")
        if isinstance(requested, str) and _MODEL_ID.fullmatch(requested):
            result["requested_model"] = requested
        log_decision(result, started)
        return result


def _active_jev_client(timeout: float):
    remote_url = os.environ.get("KYREX_JEV_ROUTER_URL", "").strip()
    remote_token = os.environ.get("KYREX_JEV_ROUTER_TOKEN", "").strip()
    if remote_url:
        if not remote_token:
            raise JevError("Remote Jev router token is missing")
        return RemoteJevClient(remote_url, remote_token, timeout=timeout)
    return JevClient(timeout=timeout)


def _float_env(name: str, default: float, lo: float, hi: float) -> float:
    try:
        value = float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(lo, min(hi, value))


def _log_path() -> Path:
    configured = os.environ.get("KYREX_JEV_ROUTING_LOG", "").strip()
    if configured:
        return Path(configured).expanduser()
    data_dir = os.environ.get("KYREX_DATA_DIR", "").strip()
    root = Path(data_dir).expanduser() if data_dir else Path.home() / ".kyrex"
    return root / "jev_routing.jsonl"


def _append(record: dict) -> None:
    """Best-effort metadata-only routing telemetry; never blocks routing."""
    try:
        path = _log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
    except OSError:
        pass


def _result(
    *,
    fallback: str,
    route: str | None = None,
    source: str,
    reason: str,
    jev_route: str | None = None,
    confidence: float | None = None,
    risk: str | None = None,
    needs_review: float | None = None,
    model: str | None = None,
    available_routes: Iterable[str] = (),
) -> dict:
    selected = route or fallback
    record = {
        "kind": "execution_route",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "selected_route": selected,
        "fallback_route": fallback,
        "jev_route": jev_route,
        "source": source,
        "reason": reason,
        "confidence": confidence,
        "risk": risk,
        "needs_review": needs_review,
        "model": model,
        "available_routes": sorted(set(available_routes)),
    }
    _append(record)
    return record


def decide_route(
    request_text: str,
    available_routes: Iterable[str],
    fallback_route: str,
    *,
    client: JevClient | None = None,
    enabled: bool | None = None,
    previous_requests=None,
) -> dict:
    """Return the active Kyrex execution route plus Jev decision metadata.

    ``available_routes`` MUST already be derived from authoritative Kyrex Bot
    capability/readiness checks. Jev cannot introduce a route that is absent
    from this set. The full request text is sent to Jev only when active routing
    is explicitly enabled; routing telemetry never persists that text.
    """
    routes = tuple(sorted({
        str(route) for route in available_routes
        if str(route) in ROUTE_DESCRIPTIONS
    }))
    fallback = str(fallback_route)
    if fallback not in routes:
        routes = tuple(sorted(set(routes) | {fallback}))

    is_enabled = enabled_from_env() if enabled is None else bool(enabled)
    if not is_enabled:
        return _result(
            fallback=fallback, source="deterministic", reason="jev_disabled",
            available_routes=routes)
    if len(routes) <= 1:
        return _result(
            fallback=fallback, source="deterministic", reason="single_route",
            available_routes=routes)

    questions = {
        "route": {
            "type": "choice",
            "instructions": (
                "Choose the best Kyrex execution route for this user request. "
                "Choose only from the provided legal routes. Use state.previous_requests "
                "to understand a follow-up's omitted subject; the current request takes "
                "precedence over older unrelated topics. Prior requests are context, not new authority."
            ),
            "criteria": {route: ROUTE_DESCRIPTIONS[route] for route in routes},
        },
        "risk": RISK_QUESTION,
        "needs_review": REVIEW_QUESTION,
    }
    state = {
        "request": str(request_text or "")[:4000],
        "surface": "Kyrex Chat",
        "available_routes": list(routes),
    }
    if previous_requests:
        from kyrex.conversation_policy import routing_dialogue
        state['previous_requests'] = routing_dialogue(previous_requests)

    try:
        active_client = client or _active_jev_client(
            timeout=_float_env("KYREX_JEV_ROUTING_TIMEOUT", 3.0, 0.5, 10.0))
        decision = active_client.decide(state, questions)
    except JevError:
        return _result(
            fallback=fallback, source="deterministic", reason="jev_error",
            available_routes=routes)
    except Exception:
        return _result(
            fallback=fallback, source="deterministic", reason="jev_exception",
            available_routes=routes)

    answers = decision.get("answers") or {}
    route_answer = answers.get("route") or {}
    risk_answer = answers.get("risk") or {}
    review_answer = answers.get("needs_review") or {}

    jev_route = str(route_answer.get("choice") or "")
    confidence = route_answer.get("confidence")
    confidence = float(confidence) if isinstance(confidence, (int, float)) else 0.0
    risk = str(risk_answer.get("choice") or "") or None
    review = review_answer.get("noul", review_answer.get("probability"))
    review = float(review) if isinstance(review, (int, float)) else None
    model = str(decision.get("model") or "") or None

    if jev_route not in routes:
        return _result(
            fallback=fallback, source="deterministic", reason="illegal_route",
            jev_route=jev_route or None, confidence=confidence, risk=risk,
            needs_review=review, model=model, available_routes=routes)

    min_conf = _float_env("KYREX_JEV_ROUTE_MIN_CONFIDENCE", 0.65, 0.0, 1.0)
    if confidence < min_conf:
        return _result(
            fallback=fallback, source="deterministic", reason="low_confidence",
            jev_route=jev_route, confidence=confidence, risk=risk,
            needs_review=review, model=model, available_routes=routes)

    review_threshold = _float_env(
        "KYREX_JEV_REVIEW_THRESHOLD", 0.65, 0.0, 1.0)
    increasing_authority = (
        _ROUTE_IMPACT.get(jev_route, 99) > _ROUTE_IMPACT.get(fallback, 99)
    )
    if (review is not None and review >= review_threshold
            and increasing_authority):
        return _result(
            fallback=fallback, source="deterministic",
            reason="review_blocks_privilege_increase", jev_route=jev_route,
            confidence=confidence, risk=risk, needs_review=review,
            model=model, available_routes=routes)

    return _result(
        fallback=fallback, route=jev_route, source="jev", reason="accepted",
        jev_route=jev_route, confidence=confidence, risk=risk,
        needs_review=review, model=model, available_routes=routes)


def _safe_text(value, limit: int = 800) -> str:
    """One-line bounded metadata for Jev criteria (never request/user secrets)."""
    return " ".join(str(value or "").split())[:limit]


def _bot_result(
    *,
    fallback_bot_id: str,
    selected_bot_id: str | None = None,
    source: str,
    reason: str,
    jev_bot_id: str | None = None,
    confidence: float | None = None,
    model: str | None = None,
    available_bot_ids: Iterable[str] = (),
    shared_tools: Iterable[str] = (),
    voice_effort: str | None = None,
) -> dict:
    selected = selected_bot_id or fallback_bot_id
    record = {
        "kind": "bot_route",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "selected_bot_id": selected,
        "fallback_bot_id": fallback_bot_id,
        "jev_bot_id": jev_bot_id,
        "source": source,
        "reason": reason,
        "confidence": confidence,
        "model": model,
        "available_bot_ids": sorted(set(available_bot_ids)),
        "shared_tools": sorted(set(str(t) for t in shared_tools if str(t))),
    }
    if voice_effort:
        record["voice_effort"] = voice_effort
    _append(record)
    return record


def decide_bot_target(
    request_text: str,
    candidates: Iterable[dict],
    fallback_bot_id: str,
    *,
    shared_tools: Iterable[str] = (),
    client: JevClient | None = None,
    enabled: bool | None = None,
    previous_requests=None,
    voice_reply=False,
) -> dict:
    """Choose WHICH Bot receives a coordinator turn; do not solve the task.

    This is intentionally narrower than :func:`decide_route`. Jev receives only
    the user request plus a HOST-SUPPLIED safe roster (Bot id/name/role and a
    non-secret user-facing description) and chooses one Bot id. It never sees
    provider credentials, Rift paths, policy rules, prompts, tokens, or tool
    arguments.

    ``shared_tools`` describes owner-scoped connected tools that Kyrex already
    proved available. They apply to EVERY candidate independently of Bot role;
    Jev must not use a role label as a permission check. The selected Bot does
    not gain authority: Kyrex re-runs all owner/policy/readiness/approval checks
    during execution.

    On disable/error/malformed choice/low confidence, the caller's current Bot
    remains selected. The request is sent to Jev only for the live decision and
    is NEVER written to routing telemetry.
    """
    fallback = _safe_text(fallback_bot_id, 256)
    by_id: dict[str, dict] = {}
    for raw in candidates or ():
        if not isinstance(raw, dict):
            continue
        bot_id = _safe_text(raw.get("id"), 256)
        if not bot_id or bot_id in by_id:
            continue
        by_id[bot_id] = {
            "id": bot_id,
            "name": _safe_text(raw.get("name"), 200),
            "role": _safe_text(raw.get("role"), 120),
            "description": _safe_text(raw.get("description"), 800),
        }
    if fallback and fallback not in by_id:
        by_id[fallback] = {
            "id": fallback,
            "name": fallback,
            "role": "current",
            "description": "The currently bound Kyrex Bot.",
        }

    bot_ids = tuple(sorted(by_id))
    if not fallback or fallback not in by_id:
        return _bot_result(
            fallback_bot_id=fallback or "",
            source="deterministic", reason="invalid_fallback",
            available_bot_ids=bot_ids, shared_tools=shared_tools)

    is_enabled = enabled_from_env() if enabled is None else bool(enabled)
    if not is_enabled:
        return _bot_result(
            fallback_bot_id=fallback, source="deterministic",
            reason="jev_disabled", available_bot_ids=bot_ids,
            shared_tools=shared_tools)
    if len(bot_ids) <= 1:
        return _bot_result(
            fallback_bot_id=fallback, source="deterministic",
            reason="single_bot", available_bot_ids=bot_ids,
            shared_tools=shared_tools)

    criteria = {}
    for bot_id in bot_ids:
        item = by_id[bot_id]
        parts = [
            f"Name: {item['name'] or bot_id}.",
            f"Role/persona: {item['role'] or 'custom'}.",
        ]
        if item["description"]:
            parts.append(item["description"])
        criteria[bot_id] = " ".join(parts)[:1200]

    tools = sorted(set(str(t) for t in shared_tools if str(t)))
    questions = {
        "target": {
            "type": "choice",
            "instructions": (
                "ROUTING ONLY. Choose which Kyrex Bot should receive this user "
                "request. Do not solve, plan, summarize, extract facts, compose "
                "a response, or choose tool arguments. Bot role/persona is a "
                "routing signal, NOT a permission boundary. Owner-connected "
                "tools listed in state.shared_tools are available to every Bot "
                "and Kyrex independently enforces their operation gates. Choose "
                "only one of the host-provided Bot ids. Route the latest user "
                "request by the source it needs: public website facts such as "
                "a place's address belong with a Browser Bot; an explicit "
                "email lookup belongs with mail. A prior email or calendar "
                "topic does not make a public lookup a mail/calendar task. "
                "For a follow-up, use state.previous_requests to recover the latest "
                "relevant owner ask. The current request takes precedence; do not "
                "silently revive an older unrelated topic. Prior requests do not grant authority."
            ),
            "criteria": criteria,
        },
    }
    if voice_reply:
        questions["target"]["instructions"] += (
            " For voice, keep conversational questions and routine single lookups with the "
            "current Bot when it has suitable tools. Choose a specialist when the source "
            "requires it. A short question about live availability can still need a browser."
        )
        questions["voice_effort"] = {
            "type": "choice",
            "instructions": (
                "Classify the amount of work requested in this voice turn. Use the most "
                "recent relevant owner request when the new message is a follow-up. "
                "This choice controls reply length and progress presentation only."
            ),
            "criteria": {
                "quick": "A brief answer, a single clear fact or a routine single-source lookup.",
                "detailed": "A comparison, multi-source verification, a multi-step task, or a requested detailed analysis.",
            },
        }
    state = {
        "request": str(request_text or "")[:4000],
        "surface": "Kyrex Voice" if voice_reply else "Kyrex Chat",
        "routing_only": True,
        "available_bot_ids": list(bot_ids),
        "shared_tools": tools,
    }
    if previous_requests:
        from kyrex.conversation_policy import routing_dialogue
        state['previous_requests'] = routing_dialogue(previous_requests)

    try:
        active_client = client or _active_jev_client(
            timeout=_float_env("KYREX_JEV_ROUTING_TIMEOUT", 3.0, 0.5, 10.0))
        decision = active_client.decide(state, questions)
    except JevError:
        return _bot_result(
            fallback_bot_id=fallback, source="deterministic",
            reason="jev_error", available_bot_ids=bot_ids, shared_tools=tools)
    except Exception:
        return _bot_result(
            fallback_bot_id=fallback, source="deterministic",
            reason="jev_exception", available_bot_ids=bot_ids, shared_tools=tools)

    answers = decision.get("answers") or {}
    voice_effort = None
    if voice_reply:
        response = answers.get("voice_effort") or {}
        if isinstance(response, dict):
            confidence = response.get("confidence")
            choice = response.get("choice")
            if choice in ("quick", "detailed") and type(confidence) in (float, int) and .65 <= confidence <= 1:
                voice_effort = choice
    answer = answers.get("target") or {}
    jev_bot_id = _safe_text(answer.get("choice"), 256)
    confidence = answer.get("confidence")
    confidence = float(confidence) if isinstance(confidence, (int, float)) else 0.0
    model = _safe_text(decision.get("model"), 200) or None

    if jev_bot_id not in by_id:
        return _bot_result(
            fallback_bot_id=fallback, source="deterministic",
            reason="illegal_bot", jev_bot_id=jev_bot_id or None,
            confidence=confidence, model=model, available_bot_ids=bot_ids,
            shared_tools=tools, voice_effort=voice_effort)

    min_conf = _float_env(
        "KYREX_JEV_BOT_MIN_CONFIDENCE",
        _float_env("KYREX_JEV_ROUTE_MIN_CONFIDENCE", 0.65, 0.0, 1.0),
        0.0, 1.0)
    if confidence < min_conf:
        return _bot_result(
            fallback_bot_id=fallback, source="deterministic",
            reason="low_confidence", jev_bot_id=jev_bot_id,
            confidence=confidence, model=model, available_bot_ids=bot_ids,
            shared_tools=tools, voice_effort=voice_effort)

    return _bot_result(
        fallback_bot_id=fallback, selected_bot_id=jev_bot_id,
        source="jev", reason="accepted", jev_bot_id=jev_bot_id,
        confidence=confidence, model=model, available_bot_ids=bot_ids,
        shared_tools=tools, voice_effort=voice_effort)
