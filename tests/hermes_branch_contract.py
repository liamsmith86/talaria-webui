"""Real native fork/resume behavior, temporary storage and synthetic messages only."""

import asyncio
import inspect
import json
import sys
import threading
from pathlib import Path
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from gateway.config import PlatformConfig
from gateway.platforms.api_server import APIServerAdapter
from hermes_fixtures import native, open_db

from talaria.hermes_plugin.bridge import wire

home = Path(sys.argv[1])
assert home.is_dir() and str(home).startswith("/tmp/")
(home / "config.yaml").write_text(json.dumps({"plugins": {"enabled": ["talaria-webui"]}}))


async def main():
    db = open_db(home)
    adapter = APIServerAdapter(PlatformConfig(enabled=True, extra={"key": "fixture-key"}))
    adapter._session_db = native(db)
    app = web.Application()
    app.router.add_post("/api/sessions/{session_id}/fork", adapter._handle_fork_session)
    app.router.add_get("/api/sessions/{session_id}/messages", adapter._handle_session_messages)
    wire(app, adapter)
    headers = {"Authorization": "Bearer fixture-key"}
    async with TestClient(TestServer(app)) as client:
        for prefix, sid in (("/api", "native-original"), ("/talaria/v1", "plugin-original")):
            db.create_session(sid, "discord")
            db.append_message(sid, "user", "Original question")
            db.append_message(sid, "assistant", "Original answer")
            response = await client.post(
                f"{prefix}/sessions/{sid}/fork", headers=headers, json={"title": sid + " branch"}
            )
            assert response.status == 201, await response.text()
            fork = (await response.json())["session"]
            history = await (
                await client.get(
                    f"/api/sessions/{sid}/messages",
                    headers=headers,
                )
            ).json()
            if prefix == "/api":
                # Capture the upstream defect without inventing a browser scenario.
                redirected = history["session_id"] == fork["id"]
                print("Native API redirects original to clone:", redirected)
            else:
                assert fork["source"] == "api_server"
                assert fork["parent_session_id"] == sid
                assert history["session_id"] == sid, history["session_id"]
                assert db.resolve_resume_session_id(fork["id"]) == fork["id"]
                assert db.get_session_model_config_value(fork["id"], "_branched_from") == sid
                # Another app's session is copied: ending it would make Discord start over.
                assert db.get_session(sid)["end_reason"] is None
                db.end_session(sid, "gateway_shutdown")
                assert db.resolve_resume_session_id(sid) == sid
                assert [m["content"] for m in db.get_messages(sid)] == [
                    m["content"] for m in db.get_messages(fork["id"])
                ]
        # Genuine compression continuations must keep resolving to their tip.
        db.create_session("compressed-original", "discord")
        db.end_session("compressed-original", "compression")
        db.create_session("compressed-tip", "discord", parent_session_id="compressed-original")
        db.append_message("compressed-tip", "assistant", "New context")
        assert db.resolve_resume_session_id("compressed-original") == "compressed-tip"
        # Messages a compaction joined for the model have no originals to show in the branch. A task
        # it restated for the model still isn't a message.
        joined = {"model_only": True}
        restated = {**joined, "compaction_inflight_task_restatement": True}
        db.create_session("joined", "api_server")
        db.append_message("joined", "user", "First\n\nSecond", display_metadata=joined)
        db.append_message("joined", "assistant", "Third\nFourth", display_metadata=joined)
        db.append_message("joined", "user", "Restated task", display_metadata=restated)
        response = await client.post("/talaria/v1/sessions/joined/fork", headers=headers, json={})
        assert response.status == 201, await response.text()
        fork = (await response.json())["session"]
        shown = db.get_messages(fork["id"], include_compacted=True)
        assert [m["content"] for m in shown] == ["First\n\nSecond", "Third\nFourth"]
        # Default branch names belong to Hermes; no client-generated fixed suffix.
        db.create_session("named-original", "api_server")
        db.set_session_title("named-original", "Named original")
        for number in (2, 3):
            response = await client.post(
                "/talaria/v1/sessions/named-original/fork", headers=headers, json={}
            )
            assert response.status == 201, await response.text()
            fork = (await response.json())["session"]
            assert fork["title"] == f"Named original #{number}"
            assert db.resolve_resume_session_id("named-original") == "named-original"
            # The API's own sessions keep native fork semantics.
            assert db.get_session("named-original")["end_reason"] == "branched"
        # A rejected custom title must not create an unnamed, unmarked child.
        before = db.session_count()
        for title in ("Named original #2", "x" * 1000):
            response = await client.post(
                "/talaria/v1/sessions/named-original/fork", headers=headers, json={"title": title}
            )
            assert response.status == 400, await response.text()
            assert db.session_count() == before
            assert db.resolve_resume_session_id("named-original") == "named-original"
        await verify_failed_branches(client, adapter, db, headers)
        await verify_failed_copy(client, db, headers)
        await verify_command_heads(client, headers)
        await verify_empty_sessions(client, db, headers)
    await adapter.disconnect()
    db.close()


async def verify_failed_branches(client, adapter, db, headers):
    # Default naming must be validated before closing or copying the source.
    db.create_session("long-title", "discord")
    db.set_session_title("long-title", "X" * db.MAX_TITLE_LENGTH)
    before = db.get_session("long-title")
    count = db.session_count()
    response = await client.post("/talaria/v1/sessions/long-title/fork", headers=headers, json={})
    assert response.status == 400, await response.text()
    assert db.get_session("long-title") == before
    assert db.session_count() == count

    # Synchronize only title preflight reads, reproducing two real clients that
    # both saw the same available title before either submitted the final write.
    db.create_session("racing-parent", "discord")
    db.append_message("racing-parent", "user", "Synthetic original")
    db.append_message("racing-parent", "assistant", "Synthetic reply")
    barrier = threading.Barrier(2)
    sessions = db.handle.sessions
    lookup, create = sessions.get_by_title, sessions.create
    created = []

    def simultaneous_lookup(title):
        result = lookup(title)
        if title == "Contended branch title":
            barrier.wait(timeout=5)
        return result

    def observed_create(*args, **kwargs):
        result = create(*args, **kwargs)
        session_id, parent = args[0].session_id, args[0].parent_session_id
        if parent == "racing-parent":
            # The native INSERT itself must mark the child, not a later patch.
            assert (
                db.get_session_model_config_value(session_id, "_branched_from") == "racing-parent"
            )
            assert db.resolve_resume_session_id("racing-parent") == "racing-parent"
            created.append(session_id)
        return result

    async def branch():
        response = await client.post(
            "/talaria/v1/sessions/racing-parent/fork",
            headers=headers,
            json={"title": "Contended branch title"},
        )
        return response.status, await response.json()

    with (
        patch.object(sessions, "get_by_title", simultaneous_lookup),
        patch.object(sessions, "create", observed_create),
    ):
        results = await asyncio.gather(branch(), branch())
    assert sorted(status for status, _ in results) == [201, 400], results
    assert len(created) == 2
    surviving = [sid for sid in created if db.get_session(sid)]
    assert len(surviving) == 1  # The rejected operation's child was rolled back.
    assert db.resolve_resume_session_id("racing-parent") == "racing-parent"
    assert adapter._session_db is native(db)
    assert sessions.get_by_title == lookup and sessions.create == create
    assert db.get_session("racing-parent")["end_reason"] is None


async def verify_failed_copy(client, db, headers):
    db.create_session("copy-failure-parent", "discord")
    db.append_message("copy-failure-parent", "user", "Keep this source untouched")
    source = db.get_session("copy-failure-parent")
    count = db.session_count()
    with patch.object(
        db.handle.messages, "replace_transcript", side_effect=ValueError("Synthetic copy failure")
    ):
        response = await client.post(
            "/talaria/v1/sessions/copy-failure-parent/fork",
            headers=headers,
            json={"title": "Copy failure fixture"},
        )
    assert response.status == 400
    assert db.get_session("copy-failure-parent") == source
    assert db.session_count() == count
    assert db.resolve_resume_session_id("copy-failure-parent") == "copy-failure-parent"

    # The plugin chooses a branch's ID: a caller's could name an existing session.
    db.create_session("existing-session", "api_server")
    db.append_message("existing-session", "user", "Keep this unrelated session")
    existing = db.get_session("existing-session")
    response = await client.post(
        "/talaria/v1/sessions/copy-failure-parent/fork",
        headers=headers,
        json={"id": "existing-session", "title": "Collision fixture"},
    )
    assert response.status == 400
    assert db.get_session("existing-session") == existing
    assert db.get_session("copy-failure-parent") == source


async def verify_empty_sessions(client, db, headers):
    async def transcript(sid):
        response = await client.get(
            f"/api/sessions/{sid}/messages",
            headers=headers,
            params={"order": "latest", "limit": "100", "include_compacted": "true"},
        )
        assert response.status == 200, await response.text()
        return await response.json()

    # A launch stub is Talaria's "no chat history": a session, and truly nothing in it.
    db.create_session("launch-stub", "tui")
    db.end_session("launch-stub", "tui_close")
    assert db.get_session("launch-stub")["message_count"] == 0
    stub = await transcript("launch-stub")
    assert stub["session_id"] == "launch-stub" and stub["data"] == []

    # The count cannot decide that: a compaction continuation counts none of its
    # parent's rows, and it still has a transcript to show.
    db.create_session("counted-root", "tui")
    db.append_message("counted-root", "user", "Before compaction")
    db.end_session("counted-root", "compression")
    db.create_session("counted-tip", "tui", parent_session_id="counted-root")
    assert db.get_session("counted-tip")["message_count"] == 0
    # Older API servers return only a session's own rows.
    if "include_ancestors" in inspect.signature(db.get_messages).parameters:
        tip = await transcript("counted-tip")
        assert [row["content"] for row in tip["data"]] == ["Before compaction"]


async def verify_command_heads(client, headers):
    from talaria.hermes_plugin import commands

    called = []

    def execute(*args):
        called.append(args)
        return {"text": "Unexpected HEAD execution"}

    with patch.object(commands, "execute", execute):
        for path, status in (
            ("/talaria/v1/commands", 200),
            ("/talaria/v1/commands/missing-command", 404),
        ):
            response = await client.head(
                path,
                headers=headers,
                json={
                    "request_id": "head-must-not-run-1234",
                    "command": "version",
                },
            )
            assert response.status == status
        await asyncio.sleep(0)
        assert not called


asyncio.run(main())
