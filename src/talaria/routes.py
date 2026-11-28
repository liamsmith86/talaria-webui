"""Validated browser routes over the public Hermes API."""

import asyncio
import contextlib
import secrets
from dataclasses import replace

from starlette._utils import get_route_path
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse

from . import __version__, auth
from .content import MAX_CHAT_BODY, REASONING, image_inputs
from .delegation_wakes import outstanding
from .extensions import (
    PREFIX,
    Extensions,
    change_session,
    detailed_health,
    discover,
    hermes_release,
    numeric,
)
from .hermes import (
    IDENTIFIER,
    APIError,
    Hermes,
    decode_json,
    identifier,
    object_result,
    valid_api_key,
)
from .local_hermes import local_plugin
from .metadata import agent_identity
from .profiles import connection_url
from .relay import Relay
from .session_preferences import saved_choice
from .session_state import StateUnavailable
from .transcripts import message_page, session_details

EXTERNAL_BRANCH = "Update the Talaria plugin in Hermes to branch a conversation from another app."
NO_HISTORY_BRANCH = "This session has no chat history to branch."


async def body(request: Request, limit=1024 * 1024) -> dict:
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > limit:
            raise APIError(
                "This request is too large. Reduce the text or attachments.", 413, "too_large"
            )
    try:
        value = decode_json(raw)
        if not isinstance(value, dict):
            raise ValueError
        return value
    except (ValueError, RecursionError) as exc:
        raise APIError("Invalid request.", 400, "invalid_request") from exc


def text_field(data: dict, key: str, limit: int, default: str = "") -> str:
    value = data.get(key, default)
    if not isinstance(value, str) or len(value) > limit or "\x00" in value:
        raise APIError(f"Invalid {key.replace('_', ' ')}.", 400, "invalid_request")
    return value


async def bootstrap(request: Request):
    logged_in = auth.authenticated(request)
    return JSONResponse(
        {
            "version": __version__,
            "environment": "development" if request.app.state.development else "production",
            "authenticated": logged_in,
            "csrf": auth.csrf_token(request) if logged_in else None,
            "connected": bool(request.app.state.hermes_key) if logged_in else False,
            "agent": agent_identity(
                request.app.state.capabilities, request.app.state.extensions.features
            )
            if logged_in
            else None,
            "profile": request.app.state.profiles.describe(request.app.state.profile_id)
            if logged_in
            else None,
            "profiles": request.app.state.profiles.public()["profiles"] if logged_in else [],
        }
    )


async def login(request: Request):
    data = await body(request)
    state = request.app.state
    address = state.limiter.address(request)
    if not state.limiter.allow(address):
        raise APIError("Too many attempts. Please try again in an hour.", 429)
    password = text_field(data, "password", 1024)
    if not await asyncio.to_thread(auth.verify_password, password, state.settings.password_hash):
        raise APIError("That password didn’t match. Please try again.", 401, "login_failed")
    state.limiter.success(address)
    cookie = auth.issue_cookie(state.settings)
    response = JSONResponse({"ok": True})
    response.set_cookie(
        state.cookie_name,
        cookie,
        max_age=auth.TTL,
        httponly=True,
        secure=state.settings.secure,
        samesite="strict",
        path=state.settings.base_path + "/",
    )
    return response


async def logout(request: Request):
    state = request.app.state
    await state.profiles.finish_mutation(
        state.revocations.revoke(request.cookies[state.cookie_name], auth.TTL)
    )
    response = JSONResponse({"ok": True})
    response.delete_cookie(
        request.app.state.cookie_name, path=request.app.state.settings.base_path + "/"
    )
    return response


def connection_key(request, data, url):
    state = request.app.state
    key = text_field(data, "api_key", 4096)
    if (
        not key
        and url == state.settings.hermes_url
        and get_route_path(request.scope) != "/api/profiles/test"
    ):
        key = state.hermes_key
    if (
        state.key_from_env
        and get_route_path(request.scope) != "/api/profiles/test"
        and (url != state.settings.hermes_url or data.get("api_key"))
    ):
        raise APIError(
            "This connection uses TALARIA_HERMES_API_KEY. Change it in the server environment.",
            409,
        )
    if not valid_api_key(key):
        raise APIError("Enter the API key from your Hermes API server.", 400)
    if request.method == "PUT" and state.hermes_key and url != state.settings.hermes_url:
        raise APIError("Add a profile to connect to another Hermes address or profile.", 409)
    return key


async def connection(request: Request):
    state = request.app.state
    if request.method in {"GET", "HEAD"}:
        return JSONResponse(
            {
                "url": state.settings.hermes_url,
                "key_set": bool(state.hermes_key),
                "key_from_env": state.key_from_env,
                **state.profiles.describe(state.profile_id),
            }
        )
    data = await body(request)
    try:
        text_field(data, "url", 2048)
        url = connection_url(data)
    except (ValueError, TypeError, AttributeError) as exc:
        raise APIError(str(exc), 400, "invalid_url") from exc
    key = connection_key(request, data, url)
    client = Hermes(url, key, transport=state.profiles.transport)
    try:
        caps = object_result(await client.request("GET", "/v1/capabilities"))
        if caps.get("platform") != "hermes-agent" and not caps.get("features"):
            raise APIError("This address did not return Hermes capabilities.", 400)
        if request.method == "PUT":
            async with state.connection_lock:
                check_connection_idle(state)
                state.profiles.changing.add(state.profile_id)
                try:

                    async def save_connection():
                        nonlocal client
                        settings = replace(
                            state.settings,
                            hermes_url=url,
                            api_key=state.settings.api_key if state.key_from_env else key,
                        )
                        await state.profiles.save_settings(state.profile_id, settings)
                        old_relay, old_client = state.relay, state.hermes
                        state.settings, state.hermes = settings, client
                        state.hermes_key = key
                        state.relay = Relay(client)
                        state.capabilities, state.extensions = caps, Extensions()
                        client = None
                        await old_relay.close()
                        await old_client.close()

                    await state.profiles.finish_mutation(save_connection())
                finally:
                    state.profiles.changing.discard(state.profile_id)
        return JSONResponse({"ok": True, "capabilities": caps})
    finally:
        if client:
            await client.close()


async def capabilities(request: Request):
    state = request.app.state
    tasks = [
        asyncio.create_task(state.hermes.request("GET", "/v1/capabilities")),
        asyncio.create_task(discover(state.hermes)),
        asyncio.create_task(detailed_health(state.hermes)),
    ]
    try:
        caps, extended, health = await asyncio.gather(*tasks)
    finally:
        # Keep both reads inside this request's connection lifetime, including
        # when required discovery fails or the browser disconnects.
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    caps = object_result(caps)
    state.capabilities = caps
    extended = state.extensions.adopt(extended)
    local = await asyncio.to_thread(
        local_plugin, state.settings.hermes_url, health.get("pid"), state.development
    )
    return JSONResponse(
        {
            **caps,
            "talaria_agent": agent_identity(caps, extended),
            "talaria_extensions": extended,
            "talaria_hermes": hermes_release(health),
            "talaria_local_plugin": local,
        }
    )


async def model_options(request: Request):
    state = request.app.state
    params = {"refresh": "1"} if request.query_params.get("refresh") == "1" else {}
    if (await state.extensions.check(state.hermes)).get("model_details"):
        try:
            result = await state.hermes.request("GET", f"{PREFIX}/models", params=params)
            if isinstance(result, dict) and isinstance(result.get("providers"), list):
                return JSONResponse(result)
        except APIError:
            pass  # Optional enrichment never makes the standard picker unavailable.
    return JSONResponse(await state.hermes.request("GET", "/api/model/options", params=params))


async def sessions(request: Request):
    client = request.app.state.hermes
    if request.method in {"GET", "HEAD"}:
        try:
            offset = min(max(int(request.query_params.get("offset", "0")), 0), 1_000_000)
        except ValueError as exc:
            raise APIError("Invalid page.", 400) from exc
        return JSONResponse(
            await client.request(
                "GET",
                "/api/sessions",
                params={"limit": 100, "offset": offset, "include_children": "false"},
            )
        )
    data = await body(request)
    payload = {"source": "api_server"}
    if "title" in data:
        payload["title"] = text_field(data, "title", 160)
    for attempt in range(6):
        try:
            result = await client.request("POST", "/api/sessions", json=payload)
            return JSONResponse(object_result(result).get("session", result), status_code=201)
        except APIError as exc:
            if exc.code != "invalid_title":
                raise
            base = text_field(data, "title", 160, "New session")[:140]
            payload["title"] = f"{base} ({attempt + 2})"
    payload.pop("title", None)
    result = await client.request("POST", "/api/sessions", json=payload)
    return JSONResponse(object_result(result).get("session", result), status_code=201)


async def session(request: Request):
    sid = identifier(request.path_params["session_id"])
    payload = {}
    if request.method == "PATCH":
        data = await body(request)
        if not data or set(data) - {"title", "pinned"}:
            raise APIError("Choose a name or pin this session.", 400)
        fields = {}
        if "title" in data:
            title = text_field(data, "title", 160).strip()
            if not title:
                raise APIError("Give this session a name.", 400)
            fields["title"] = title
        if "pinned" in data:
            if type(data["pinned"]) is not bool:
                raise APIError("Invalid pin state.", 400)
            fields["pinned"] = data["pinned"]
        payload["json"] = fields
    result = await request.app.state.hermes.request(
        "GET" if request.method == "HEAD" else request.method,
        f"/api/sessions/{sid}",
        **payload,
    )
    state = request.app.state
    if request.method in {"GET", "HEAD"} and isinstance(result, dict):
        await add_talaria_details(
            state, sid, result, request.query_params.get("usage") == "conversation"
        )
    elif request.method == "DELETE":
        # Hermes deleted the session. If Talaria cannot forget it now, its rows age out.
        with contextlib.suppress(StateUnavailable):
            await asyncio.to_thread(state.session_state.forget_session, state.profile_id, sid)
    return JSONResponse(result)


async def add_talaria_details(state, sid, result, conversation_totals):
    """Add what Talaria records about a session to Hermes's details of it."""
    details = result.get("session", result)
    if not isinstance(details, dict):
        return
    choice = await saved_choice(state, sid, details.get("parent_session_id"))
    if choice is not None:
        result["talaria_preferences"] = choice
    if conversation_totals and (totals := await conversation_usage(state.hermes, details)):
        details["talaria_conversation_usage"] = totals


USAGE = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
    "api_call_count",
    "estimated_cost_usd",
    "actual_cost_usd",
)


async def resumes_in(client, sid):
    """The session Hermes continues when asked for this one."""
    return (await message_page(client, sid, limit=1)).get("session_id", sid)


async def conversation_usage(client, session):
    """Usage of one conversation that rotating compaction split into sessions.

    Hermes counts each session separately, so a continuation reports only its
    own share. In-place compaction keeps one session and needs nothing here.
    A compacted parent belongs to this conversation only when Hermes continues
    it here: a branch or subagent started from it is a conversation of its own.
    """
    segments, parent = [session], session.get("parent_session_id")
    seen, here = {session.get("id")}, None
    while isinstance(parent, str) and IDENTIFIER.fullmatch(parent) and parent not in seen:
        if len(segments) >= 32:
            return None
        try:
            earlier = await session_details(client, parent)
            if earlier.get("end_reason") != "compression":
                break
            here = here or await resumes_in(client, session["id"])
            if await resumes_in(client, parent) != here:
                break
        except (APIError, KeyError):
            return None  # A partial sum would be wrong in a way nobody could see.
        segments.append(earlier)
        seen.add(parent)
        parent = earlier.get("parent_session_id")
    if len(segments) == 1:
        return None
    totals = {}
    for key in USAGE:
        values = [numeric(segment.get(key)) for segment in segments]
        known = [value for value in values if value is not None]
        totals[key] = sum(known) if known else None
    return totals


async def messages(request: Request):
    sid = identifier(request.path_params["session_id"])
    try:
        offset = max(0, min(int(request.query_params.get("offset", "0")), 1_000_000))
        limit = max(1, min(int(request.query_params.get("limit", "100")), 500))
    except ValueError as exc:
        raise APIError("Invalid message page.", 400) from exc
    state = request.app.state
    page = await message_page(state.hermes, sid, offset, limit=limit)
    if not offset:
        page["background"] = outstanding(page["data"])
    if (await state.extensions.check(state.hermes)).get("rewind"):
        from .branching import mark_branch_points

        page["data"] = await mark_branch_points(
            state.hermes, page.get("session_id", sid), page["data"]
        )
    return JSONResponse(page)


async def has_no_messages(client, sid):
    try:
        return not (await message_page(client, sid, limit=1))["data"]
    except APIError as exc:
        if exc.code == "response_too_large":
            return False  # A row too large to read is still a row.
        raise


async def fork(request: Request):
    sid = identifier(request.path_params["session_id"])
    data = await body(request)
    # Omitted titles use Hermes's own lineage naming (including uniqueness).
    payload = {"title": text_field(data, "title", 160)} if "title" in data else {}
    client = request.app.state.hermes
    if "message_id" in data:
        from .branching import branch_from_response

        mid = data["message_id"]
        if type(mid) is not int or not 0 < mid < 2**63:
            raise APIError("Choose a saved message.", 400)
        result = await branch_from_response(client, sid, mid, payload)
        return JSONResponse(result, status_code=201)
    # A menu can offer this before the session is opened. Copying nothing would only
    # leave an empty session behind, under Hermes's fallback name "fork".
    if await has_no_messages(client, sid):
        raise APIError(NO_HISTORY_BRANCH, 409)
    try:
        result = await change_session(client, sid, "fork", payload)
    except APIError as exc:
        if exc.status != 404:
            raise  # An ambiguous failure must never create a second copy.
        # Native forks end the original, which restarts a CLI or messaging session.
        if (await session_details(client, sid)).get("source", "api_server") != "api_server":
            raise APIError(EXTERNAL_BRANCH, 409) from None
        result = await client.request("POST", f"/api/sessions/{sid}/fork", json=payload)
    return JSONResponse(object_result(result).get("session", result), status_code=201)


async def start_run(request: Request):
    data = await body(request, MAX_CHAT_BODY)
    sid = identifier(text_field(data, "session_id", 256))
    prompt = text_field(data, "input", 800_000).strip()
    images = image_inputs(data.get("images", []))
    if not prompt and not images:
        raise APIError("Write a message first.", 400)
    payload = {"session_id": sid, "input": prompt}
    if data.get("live_interactions") is True:
        payload["live_interactions"] = True
    if data.get("use_default_model") is True:
        payload["use_default_model"] = True
    if images:
        content = ([{"type": "text", "text": prompt}] if prompt else []) + images
        payload["input"] = [{"role": "user", "content": content}]
    run_model_options(data, payload)
    idem = text_field(data, "request_id", 128) or secrets.token_hex(16)
    identifier(idem)
    return JSONResponse(await submit_run(request.app.state, payload, idem), status_code=202)


async def submit_run(state, payload, idem):
    """Start a run in Hermes and follow it, then wait for any background work it starts."""
    # ProfileRouter keeps this connection in flight until the request completes;
    # connection replacement/removal already refuses while that count is nonzero.
    with state.profiles.reserve_run():
        options = {
            "json": payload,
            "headers": {
                "Idempotency-Key": idem,
                "X-Hermes-Session-Key": f"talaria:{payload['session_id']}",
            },
        }
        try:
            # Probe at admission: an open tab can submit before discovery finishes
            # after a Talaria restart. Hermes checks support before accepting a run.
            result = await state.hermes.request("POST", f"{PREFIX}/runs", **options)
        except APIError as exc:
            if exc.status != 404:
                raise
            # An absent extension cannot have admitted a run. Other failures stay
            # on the same recovery path; never retry an ambiguous dispatch elsewhere.
            result = await state.hermes.request("POST", "/v1/runs", **options)
        try:
            run_id = identifier(object_result(result).get("run_id", ""))
        except APIError as exc:
            raise APIError("Hermes did not return a readable run identifier.") from exc
        channel = state.profiles.attach(state, run_id)
    state.delegation_wakes.follow(state.profile_id, payload["session_id"], payload, channel)
    return result


async def run(request: Request):
    rid = identifier(request.path_params["run_id"])
    return JSONResponse(await request.app.state.hermes.request("GET", f"/v1/runs/{rid}"))


def prompt_answer(data, field, value):
    """Hermes's session authority settles prompts by ID and execution generation."""
    generation = data["execution_generation"]
    if type(generation) is not int or generation < 0:
        raise APIError("Invalid session or run identifier.", 400, "invalid_id")
    request_id = identifier(text_field(data, "request_id", 256))
    return {"request_id": request_id, "execution_generation": generation, field: value}


async def control(request: Request):
    rid, action = identifier(request.path_params["run_id"]), request.path_params["action"]
    data = await body(request)
    native = "execution_generation" in data
    if action == "clarification":
        if "answer" not in data:
            raise APIError("Provide an answer or explicitly skip the question.", 400)
        answer = text_field(data, "answer", 16000)
        if native:
            path, payload = f"/v1/runs/{rid}/clarify", prompt_answer(data, "answer", answer)
        else:
            path = f"{PREFIX}/runs/{rid}/clarification"
            payload = {
                "request_id": identifier(text_field(data, "request_id", 256)),
                "answer": answer,
            }
        return JSONResponse(await request.app.state.hermes.request("POST", path, json=payload))
    if action == "stop":
        payload = {}
    elif action == "steer":
        payload = {"input": text_field(data, "input", 50_000).strip()}
        if not payload["input"]:
            raise APIError("Write your guidance first.", 400)
    elif action == "approval":
        choice = data.get("choice")
        if not isinstance(choice, str) or choice not in {"once", "session", "always", "deny"}:
            raise APIError("Choose one of the available approval options.", 400)
        payload = prompt_answer(data, "choice", choice) if native else {"choice": choice}
        if not native and data.get("request_id"):
            payload["request_id"] = text_field(data, "request_id", 256)
    else:
        raise APIError("Unknown action.", 404)
    return JSONResponse(
        await request.app.state.hermes.request("POST", f"/v1/runs/{rid}/{action}", json=payload)
    )


async def discard(request: Request):
    """Acknowledge a turn lost in a Hermes restart. Hermes never runs it again."""
    rid, hermes = identifier(request.path_params["run_id"]), request.app.state.hermes
    status = object_result(await hermes.request("GET", f"/v1/runs/{rid}"))
    if status.get("status") == "unknown":
        admission, generation = status.get("admission_id"), status.get("execution_generation")
        if not isinstance(admission, str) or type(generation) is not int:
            raise APIError("Hermes did not identify the interrupted response.")
        payload = {"admission_id": admission, "execution_generation": generation}
        try:
            await hermes.request("POST", f"/v1/runs/{rid}/resolve-unknown", json=payload)
        except APIError as exc:
            # Another client already decided; report the run as Hermes now has it.
            if exc.status != 409:
                raise
        status = object_result(await hermes.request("GET", f"/v1/runs/{rid}"))
    return JSONResponse(status)


async def events(request: Request):
    rid = identifier(request.path_params["run_id"])
    # A browser reconnecting sends Last-Event-ID; a page resuming a parked run sends after.
    resume = request.headers.get("last-event-id") or request.query_params.get("after") or "0"
    try:
        cursor = max(0, int(resume))
    except ValueError as exc:
        raise APIError("Invalid event cursor.", 400) from exc
    state = request.app.state
    channel = state.profiles.attach(state, rid)
    return StreamingResponse(
        request.app.state.relay.stream(channel, cursor),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


def run_model_options(data, payload):
    reasoning = data.get("reasoning", "auto")
    if reasoning != "auto":
        if not isinstance(reasoning, str) or reasoning not in REASONING:
            raise APIError("Choose a supported reasoning level.", 400, "invalid_reasoning")
        payload["model_options"] = {"reasoning": {"enabled": reasoning != "none"}}
        if reasoning != "none":
            payload["model_options"]["reasoning"]["effort"] = reasoning
    for key in ("model", "provider"):
        value = text_field(data, key, 256)
        if value:
            payload[key] = value


def check_connection_idle(state):
    if state.profiles.inflight.get(state.profile_id, 0) > 1 or any(
        not c.finished for c in state.relay.channels.values()
    ):
        raise APIError(
            "Wait for active requests and responses to finish before changing Hermes.",
            409,
        )
