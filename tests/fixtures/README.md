# Hermes stream fixtures

These JSON files were recorded from Hermes using
[`hermes_context_contract.py`](../hermes_context_contract.py), temporary sessions
and a local model simulator. All messages are synthetic. The fixtures cover
completed replies, tool calls, interruption and provider errors. Variable IDs
and timings are removed or normalized.

| Fixtures | Hermes release they match |
| --- | --- |
| `hermes-completed.json`, `hermes-failure.json` | 0.23.5 to 1.1.2 |
| `hermes-tools.json`, `hermes-interrupted.json`, `turn-limit.json` | [0.23.5](https://github.com/NousResearch/hermes-agent/commit/a428f5344f777ccafe389c79d5b09384abef1437) |
| `-ids` variants, whose tool events carry `tool_call_id` | [1.1.2](https://github.com/NousResearch/hermes-agent/commit/d8778557d325ba4ad5c7da02ec9717c7e7b72e66) |

Native tests compare fresh captures with these files. Browser tests replay each
variant with fragmented and batched delivery, then reload and continue the
session. See [native checks](../test_extended_access.py) and
[browser replay tests](../test_response_turns.py).

The interruption fixtures preserve `display_kind` for the empty assistant
row that closes an interrupted tool sequence. Hermes uses that row to keep model
history valid while omitting the synthetic interruption banner from the display.

When Hermes changes its event format, inspect the difference before updating a
fixture. Delete a variant once no supported release produces it. Keep recordings
synthetic and limit them to fields the tests need; never copy a real conversation
into this directory.
