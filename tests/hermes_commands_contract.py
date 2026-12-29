"""Exercise real Hermes compression, leases and SQLite; substitute only the summary LLM."""

import asyncio
import inspect
import json
import re
import subprocess
import sys
import threading
import uuid
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

from agent.context_compressor import ContextCompressor


def verify_lease_recovery(db):
    """An abruptly stopped command must not block the next turn until its lease expires."""
    sid = "compression-crash"
    db.create_session(sid, "api_server")
    db.append_message(sid, "user", "Preserve this synthetic transcript")
    before = db.get_messages(sid)
    script = """
import os, sys
from types import SimpleNamespace
sys.path.insert(0, sys.argv[3])
from hermes_fixtures import open_db, plugin_store
from talaria.hermes_plugin.compression import session_lease
store = plugin_store(open_db(sys.argv[1]))
agent = SimpleNamespace(session_id=sys.argv[2], _touch_activity=lambda _: None)
with session_lease(agent, store, sys.argv[2]):
    os._exit(0)  # Simulate process loss before the command's finally can release its lease.
"""
    home, tests = Path(db.db_path).parent, Path(__file__).parent
    subprocess.run(
        [sys.executable, "-c", script, str(home), sid, str(tests)], check=True, timeout=15
    )
    assert db.try_acquire_session_turn_lease(sid, "recovered-command"), (
        "A dead Talaria command still owns its unexpired native turn lease"
    )
    db.release_session_turn_lease(sid, "recovered-command")
    assert db.get_messages(sid) == before


def observe_compaction():
    """Deliver Hermes's post_compaction hook, on releases that have it, as a loaded plugin would."""
    from hermes_cli.plugins import VALID_HOOKS, get_plugin_manager
    from hermes_constants import get_hermes_home

    from talaria.hermes_plugin.observations import Observations

    if "post_compaction" in VALID_HOOKS:
        hooks = get_plugin_manager()._hooks.setdefault("post_compaction", [])
        hooks.append(Observations(get_hermes_home()).compacted)


async def verify_kept_turn(client, headers, db, canonical, reply, needle, report):
    """A turn compaction keeps is renumbered, not new: details, search and windows still find it."""
    from hermes_constants import get_hermes_home

    from talaria.hermes_plugin.observations import Observations

    kept = next(m for m in db.get_messages(canonical) if needle in str(m["content"]))
    assert kept["id"] != reply["id"], "Hermes no longer renumbers kept turns"
    if reply.get("message_uid"):
        assert kept["message_uid"] == reply["message_uid"]
        response = await client.get(
            f"/talaria/v1/sessions/{canonical}/response",
            headers=headers,
            params={"message_id": kept["id"]},
        )
        detail = await response.json()
        assert detail["model"] == "observed-model" and detail["message_id"] == kept["id"], detail
    response = await client.get("/talaria/v1/search", headers=headers, params={"q": needle})
    hits = (await response.json())["data"]
    assert [hit["id"] for hit in hits] == [kept["id"]], hits
    response = await client.get(
        f"/talaria/v1/sessions/{canonical}/around",
        headers=headers,
        params={"message_id": kept["id"]},
    )
    window = [row["id"] for row in (await response.json())["data"]]
    shown = [row["id"] for row in db.get_messages(canonical, include_compacted=True)]
    start = shown.index(window[0])
    assert kept["id"] in window and shown[start : start + len(window)] == window
    response = await client.get(f"/talaria/v1/sessions/{canonical}/context", headers=headers)
    context = (await response.json())["context"]
    # The indicator shows the request size the report printed, system prompt and tools included.
    reported = re.search(r"→ ~([\d,]+) tokens", report)
    assert reported and context["used"] == int(reported[1].replace(",", "")), (context, report)
    assert context["estimated"] is True, context
    assert context["maximum"] == 1000 and context["model"] == "observed-model", context
    stored = Observations(get_hermes_home()).read(reply["session_id"])
    assert stored, "Saved details vanished with the compaction"


def rotates():
    """Whether this Hermes can still move a compacted session to a new ID; 1.1.2 stopped."""
    return not (find_spec("agent.compaction") and find_spec("agent.compaction._in_place"))


async def verify_rotated_search(client, headers, db, canonical, needle):
    """Rotation copies kept turns to the new session: search finds each once, where it is shown."""
    response = await client.get("/talaria/v1/search", headers=headers, params={"q": needle})
    hits = [(hit["session_id"], hit["id"]) for hit in (await response.json())["data"]]
    if "include_ancestors" not in inspect.signature(db.get_messages).parameters:
        return
    assert len(hits) == 1, hits
    shown = db.get_messages(canonical, include_compacted=True, include_ancestors=True)
    assert hits == [(m["session_id"], m["id"]) for m in shown if needle in str(m["content"])], hits


async def verify_commands(client, db, model):
    await asyncio.to_thread(verify_lease_recovery, db)
    observe_compaction()
    headers = {"Authorization": "Bearer fixture-key"}
    assert (await client.get("/talaria/v1/commands")).status == 401
    response = await client.get("/talaria/v1/commands", headers=headers)
    catalog = (await response.json())["commands"]
    assert next(c for c in catalog if c["name"] == "compress")["mode"] == "native"
    assert next(c for c in catalog if c["name"] == "clear")["mode"] == "unavailable"

    async def command(sid, args, *, name="compress", request_id=None):
        key = request_id or uuid.uuid4().hex
        payload = {"command": name, "args": args, "session_id": sid, "request_id": key}
        response = await client.post("/talaria/v1/commands", headers=headers, json=payload)
        assert response.status == 202, await response.text()
        for _ in range(1000):
            result = await (await client.get(f"/talaria/v1/commands/{key}", headers=headers)).json()
            if result["status"] != "running":
                return result
            await asyncio.sleep(0.01)
        raise AssertionError("Command did not finish")

    assert (await command("", "", name="version"))["status"] == "completed"
    db.create_session("discord-command", "discord")
    assert "Branch" in (await command("discord-command", ""))["error"]
    cases = [(False, False), (True, False)]
    if rotates():
        cases.append((True, True))
    for partial, rotate in cases:
        sid = f"compression-{partial}-{rotate}"
        db.create_session(sid, "api_server", model=model)
        for i in range(40):
            db.append_message(
                sid, "user" if i % 2 == 0 else "assistant", f"Message {i}: " + "detail " * 2000
            )
        needle = f"keptneedle{partial}{rotate}".lower()
        db.append_message(sid, "user", "Keep going")
        db.append_message(sid, "assistant", " ".join([needle, *["detail"] * 200]))
        before = db.get_messages(sid)
        reply = before[-1]
        from hermes_constants import get_hermes_home

        from talaria.hermes_plugin.observations import Observations

        Observations(get_hermes_home()).save(
            sid,
            reply["id"],
            {"model": "observed-model", "context_max": 1000, "observed_at": 1.0},
            uid=reply.get("message_uid"),
        )
        before_conversation = db.get_messages_as_conversation(sid)
        preview = await command(sid, "here 2 --preview")
        assert preview["status"] == "completed" and preview["changed"] is False, preview
        assert db.get_messages(sid) == before
        assert db.get_session(sid)["ended_at"] is None
        assert db.try_acquire_session_turn_lease(sid, "test-busy")
        try:
            busy = await command(sid, "")
            assert busy["status"] == "failed" and "busy" in busy["error"], busy
            assert db.get_messages(sid) == before
        finally:
            db.release_session_turn_lease(sid, "test-busy")
        key = uuid.uuid4().hex
        from talaria.hermes_plugin.compression import create_agent

        def configured_agent(adapter, session, rotate=rotate):
            agent = create_agent(adapter, session)
            agent.compression_in_place = not rotate
            return agent

        with (
            patch("talaria.hermes_plugin.compression.create_agent", configured_agent),
            patch.object(
                ContextCompressor,
                "_call_summary_llm",
                return_value=(
                    "The user discussed detailed fixture messages. "
                    "Preserve the numbered conversation and continue the task."
                ),
            ) as summary,
        ):
            result = await command(sid, "here 2" if partial else "", request_id=key)
            assert result["status"] == "completed" and result["changed"] is True, result
            assert summary.call_count == 1, result
            again = await command(sid, "here 2" if partial else "", request_id=key)
            assert again == result and summary.call_count == 1
        canonical = result["session_id"]
        assert (canonical != sid) is rotate
        assert db.resolve_resume_session_id(sid) == canonical
        after = db.get_messages_as_conversation(canonical)
        assert len(json.dumps(after)) < len(json.dumps(before)) / 2, result
        assert db.get_session(canonical)["ended_at"] is None
        if partial:
            assert [m["content"] for m in after[-4:]] == [
                m["content"] for m in before_conversation[-4:]
            ]
        assert not any(m["content"].startswith("/compress") for m in after)
        if partial and not rotate:
            await verify_kept_turn(client, headers, db, canonical, reply, needle, result["text"])
        if partial and rotate:
            await verify_rotated_search(client, headers, db, canonical, needle)
        if "include_ancestors" in inspect.signature(db.get_messages).parameters:
            response = await client.get(
                f"/api/sessions/{canonical}/messages",
                headers=headers,
                params={"order": "oldest", "limit": 2, "include_compacted": "true"},
            )
            assert response.status == 200, await response.text()
            rows = (await response.json())["data"]
            assert [row["content"] for row in rows] == [row["content"] for row in before[:2]]
        assert db.try_acquire_session_turn_lease(canonical, "test-after")
        db.release_session_turn_lease(canonical, "test-after")
    await verify_admission(client, db)
    print("Native slash commands: preview, compression, partial tail, leases and replay passed")


async def verify_admission(client, db):
    headers = {"Authorization": "Bearer fixture-key"}
    release = threading.Event()

    def slow_command(adapter, database, sid, name, args):
        assert release.wait(10)
        return {"session_id": sid, "text": "Done"}

    from talaria.hermes_plugin.commands import CommandJobs

    # Exercise the real HTTP route/reservations while holding only the execution boundary.
    with patch("talaria.hermes_plugin.commands.execute", slow_command):
        try:
            for i in range(4):
                payload = {"command": "version", "request_id": f"concurrent-command-{i}"}
                response = await client.post("/talaria/v1/commands", json=payload, headers=headers)
                assert response.status == 202, await response.text()
            # Replay still succeeds when all slots are occupied; a changed payload does not.
            assert (
                await client.post("/talaria/v1/commands", json=payload, headers=headers)
            ).status == 202
            assert (
                await client.post(
                    "/talaria/v1/commands", json={**payload, "args": "changed"}, headers=headers
                )
            ).status == 409
            assert (
                await client.post(
                    "/talaria/v1/commands",
                    json={**payload, "request_id": "concurrent-command-5"},
                    headers=headers,
                )
            ).status == 429
        finally:
            release.set()
    # Finished records expire, but an active job must never be evicted.
    jobs = CommandJobs()
    jobs.jobs["finished"] = {"created": 0, "result": {"status": "completed"}}
    jobs.jobs["active"] = {"created": 0, "result": {"status": "running"}}
    # A fresh CI runner may have less than an hour of monotonic uptime.
    with patch("talaria.hermes_plugin.commands.time.monotonic", return_value=3601):
        jobs.prune()
    assert list(jobs.jobs) == ["active"]
    assert db.get_session("discord-command")["ended_at"] is None
