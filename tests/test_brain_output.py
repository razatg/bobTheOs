"""Every recorded brain output (tests/brain_output/, from `python -m server.brain_record`) read the way Bob reads a
live turn: Bob must get the session, the step, the answer and the usage. A brain upgrade that changes its format
fails here, not in a chat."""

import asyncio
import json
import unittest
from pathlib import Path

from server.agent_runner import AgentRunner
from server.brain_events import ClaudeEvents, CodexEvents

RECORDINGS = sorted((Path(__file__).parent / "brain_output").glob("*.jsonl"))
TRANSLATORS = {"codex": CodexEvents, "claude": ClaudeEvents}


def read(recording: Path):
    events, translate = [], TRANSLATORS[recording.name.split("-")[0]]()

    async def emit(event):
        events.append(event)

    async def run():
        stream = asyncio.StreamReader()
        stream.feed_data(recording.read_bytes())
        stream.feed_eof()
        return await AgentRunner._read_jsonl(stream, 10_000_000, emit, None, translate)

    thread_id, final = asyncio.run(run())
    return thread_id, final, events, translate


class RecordedOutputTests(unittest.TestCase):
    def test_there_is_a_recording_of_codex(self):
        self.assertTrue(any(path.name.startswith("codex-") for path in RECORDINGS))

    def test_bob_reads_the_session_step_answer_and_usage_from_every_recording(self):
        for recording in RECORDINGS:
            with self.subTest(recording.name):
                thread_id, final, events, translate = read(recording)
                self.assertTrue(thread_id)
                self.assertEqual(final.strip(), "DONE")
                self.assertFalse(translate.failed, translate.reasons)
                commands = [e["item"] for e in events if e["type"] == "item.completed"
                            and e["item"].get("type") == "command_execution"]
                self.assertEqual([(c["exit_code"], "bob-check" in c["aggregated_output"]) for c in commands], [(0, True)])
                usage = [e["usage"] for e in events if e["type"] == "turn.completed"]
                self.assertGreater(usage[-1]["input_tokens"], 0)
                self.assertEqual(set(usage[-1]), {"input_tokens", "cached_input_tokens", "output_tokens"})

    def test_only_bobs_events_leave_a_translator(self):
        bob = {"thread.started", "turn.started", "item.started", "item.updated", "item.completed", "turn.completed",
               "result", "error", "bob.error"}
        for recording in RECORDINGS:
            with self.subTest(recording.name):
                self.assertLessEqual({e["type"] for e in read(recording)[2]}, bob)

    def test_an_unknown_event_from_a_newer_brain_is_ignored_and_a_turn_with_no_answer_says_why(self):
        translate = CodexEvents()
        self.assertEqual(translate({"type": "something.new", "data": 1}), [])
        self.assertEqual(translate({"type": "turn.completed"}), [{"type": "turn.completed"}])   # usage is optional
        self.assertEqual(translate({"type": "error", "message": json.dumps({"error": {"message": "Reconnecting 1/5"}})}),
                         [{"type": "error", "message": "Reconnecting 1/5"}])
        self.assertFalse(translate.failed)      # a retried connection is not a failed turn


if __name__ == "__main__":
    unittest.main()
