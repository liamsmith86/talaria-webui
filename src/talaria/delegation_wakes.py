"""Continue a session when the background subagents it dispatched report back.

Hermes saves a background subagent's result into an API session as a notice and leaves the next
turn to the client (``gateway/wake.py``). Its own apps take that turn: the parent carries on from
the result whether or not anyone is watching, and stops after three wakes in a row on failed
results (``gateway/session_completion_notes.py``). Talaria does the same from its server, so the
turn starts once however many devices have the session open, and with none.
"""

import asyncio
import contextlib
import json
import logging
import re
import time

from .hermes import APIError
from .session_state import StateUnavailable
from .transcripts import FOOTER, WAKE, is_wake, message_page, session_details

log = logging.getLogger(__name__)
# Subagents may work for hours. Check often at first, then rarely.
POLL_SECONDS = 10.0
SLOW_POLL_SECONDS = 60.0
SLOW_AFTER = 30 * 60.0
WAIT_SECONDS = 24 * 3600.0
RETRY_SECONDS = 30.0
# Hermes's UNATTENDED_WAKE_LIMIT: a parent that re-dispatches into the same failure would
# otherwise wake itself forever.
FAILED_WAKE_LIMIT = 3
RECENT_ROWS = 100
# What a wake turn repeats from the turn that dispatched the work.
RUN_OPTIONS = ("model", "provider", "model_options", "use_default_model", "live_interactions")


def wake_text(ids):
    return (
        f"{WAKE} — {', '.join(ids)}] The background work you dispatched has reported back above. "
        f"Continue from those results.\n\n{FOOTER}"
    )


# How Hermes heads a background result (tools/process_registry_notifications.py). Its messages
# API leaves out the row's display metadata, so the text is what names the delegation.
DELIVERED = re.compile(r"\A\[ASYNC DELEGATION BATCH COMPLETE — ([^\]\s]+)\]")
FAILED = ("\n--- ✗ TASK", "\n--- ERROR ---")


def delivery(row):
    """The delegation a saved background result reports, and whether any of its work failed."""
    content = row.get("content")
    if row.get("role") != "user" or row.get("display_kind") != "async_delegation_complete":
        return None
    match = DELIVERED.match(content) if isinstance(content, str) else None
    if not match:
        return None
    return {"delegation_id": match.group(1), "failed": any(mark in content for mark in FAILED)}


def dispatched(row):
    """The delegation IDs a background delegate_task result started."""
    content = row.get("content")
    if row.get("role") != "tool" or not isinstance(content, str) or '"dispatched"' not in content:
        return []
    try:
        result = json.loads(content)
    except ValueError:
        return []
    if not isinstance(result, dict) or result.get("status") != "dispatched":
        return []
    if result.get("mode") != "background":
        return []
    units = result.get("units")
    if isinstance(units, list):
        ids = [unit.get("delegation_id") for unit in units if isinstance(unit, dict)]
    else:
        ids = [result.get("delegation_id")]
    return [i for i in ids if isinstance(i, str) and i]


def failed(results):
    return any(result["failed"] for result in results)


def assess(rows):
    """("wake", results, row id) when results end the transcript, "wait" while a dispatch has
    none yet, else None. Rows are oldest first."""
    shown = [r for r in rows if r.get("role") != "session_meta"]
    tail = []
    while shown and delivery(shown[-1]):
        tail.insert(0, shown.pop())
    if tail:
        if failed([delivery(r) for r in tail]) and failed_wakes(shown) >= FAILED_WAKE_LIMIT:
            return None
        return "wake", [delivery(r) for r in tail], tail[-1].get("id")
    return "wait" if outstanding(rows) else None


def outstanding(rows):
    """Background work dispatched in rows that has not reported back, as the page shows it."""
    delivered = {delivery(r)["delegation_id"] for r in rows if delivery(r)}
    return [
        {"delegation_id": i, "since": r.get("timestamp")}
        for r in rows
        for i in dispatched(r)
        if i not in delivered
    ]


def failed_wakes(rows):
    """Wakes in a row on failed results since the person last wrote."""
    count = 0
    for index in range(len(rows) - 1, -1, -1):
        row = rows[index]
        if row.get("role") != "user":
            continue
        if delivery(row):
            continue
        if not is_wake(row):
            break
        before = []
        for earlier in reversed(rows[:index]):
            if not delivery(earlier):
                break
            before.append(delivery(earlier))
        count += failed(before)
    return count


class DelegationWakes:
    """Follow each session with background work to the turn that continues it."""

    def __init__(self, state, profiles):
        self.state, self.profiles = state, profiles
        self.tasks = {}
        self.stopping = False

    def follow(self, profile_id, sid, payload, channel=None, until=None):
        """After the run on channel ends, wait for the results of work it dispatched."""
        key = (profile_id, sid)
        if self.stopping:
            return
        # A newer turn replaces the wait, unless it is this wait's own wake.
        if (task := self.tasks.get(key)) and task is not asyncio.current_task():
            task.cancel()
        options = {k: payload[k] for k in RUN_OPTIONS if k in payload}
        until = until or time.time() + WAIT_SECONDS
        task = asyncio.get_running_loop().create_task(self.run(*key, options, channel, until))
        self.tasks[key] = task
        task.add_done_callback(lambda done: self.tasks.get(key) is done and self.tasks.pop(key))

    async def resume(self):
        try:
            waits = await asyncio.to_thread(self.state.background_waits)
        except StateUnavailable as exc:
            log.warning("Cannot resume waiting for background results: %s", exc)
            return
        for profile_id, sid, options, until in waits:
            if profile_id == "default" or profile_id in self.profiles.records:
                self.follow(profile_id, sid, options, until=until)

    async def close(self):
        self.stopping = True
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def run(self, profile_id, sid, options, channel, until):
        if channel is not None:
            async with channel.condition:
                await channel.condition.wait_for(lambda: channel.finished)
        started, seen, saved = time.monotonic(), None, False
        while time.time() < until:
            try:
                hermes = self.profiles.resolve(profile_id).state.hermes
                session = await session_details(hermes, sid)
                changes = (session.get("message_count"), session.get("last_active"))
                if changes != seen:
                    page = await message_page(hermes, sid, limit=RECENT_ROWS)
                    sid = page.get("session_id", sid)  # A compaction continues elsewhere.
                    outcome = assess(page["data"])
                    if outcome is None:
                        break
                    if outcome[0] == "wake":
                        await self.wake(profile_id, sid, options, *outcome[1:])
                        break
                    if not saved:
                        await asyncio.to_thread(
                            self.state.wait_for_background, profile_id, sid, options, until
                        )
                        saved = True
                    seen = changes
            except APIError as exc:
                if exc.code == "profile_missing" or exc.status == 404:
                    break
                await asyncio.sleep(RETRY_SECONDS)
                continue
            except StateUnavailable as exc:
                log.warning("Cannot save the wait for background results: %s", exc)
            slow = time.monotonic() - started > SLOW_AFTER
            await asyncio.sleep(SLOW_POLL_SECONDS if slow else POLL_SECONDS)
        with contextlib.suppress(StateUnavailable):
            await asyncio.to_thread(self.state.stop_waiting, profile_id, sid)

    async def wake(self, profile_id, sid, options, results, row_id):
        from .routes import submit_run

        state = self.profiles.resolve(profile_id).state
        ids = list(dict.fromkeys(r["delegation_id"] for r in results))
        payload = {**options, "session_id": sid, "input": wake_text(ids)}
        # The result row names the wake, so Hermes starts it once across retries and restarts.
        await submit_run(state, payload, f"talaria-wake-{row_id}-{sid}"[:128])
