import json
import signal
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

from investigator.runtime import chat
from investigator.runtime.locking import investigation_lock
from investigator.runtime.sessions import (
    InvestigationSession,
    SessionUnavailable,
)


class ChatSessionTests(unittest.TestCase):
    def opened(self) -> dict[str, Any]:
        return {
            "ok": True,
            "context_id": "a" * 64,
            "session_id": "b" * 32,
            "expires_at_ms": 1000000,
        }

    def test_context_closes_after_success_or_failure_without_reset(
        self,
    ) -> None:
        for fail in (False, True):
            request = Mock(
                side_effect=[
                    self.opened(),
                    {"ok": True, "active": True},
                    {"ok": True},
                ]
            )
            session = InvestigationSession({"profile": "lab"}, request=request)

            try:
                with session:
                    session.check()
                    self.assertNotIn("a" * 64, repr(session))

                    if fail:
                        raise ValueError("model failure")
            except ValueError:
                pass

            self.assertEqual(request.call_count, 3)
            self.assertEqual(request.call_args.args[1]["operation"], "close")
            self.assertEqual(session.token, "")

    def test_context_loss_is_not_reopened(self) -> None:
        request = Mock(
            side_effect=[
                self.opened(),
                {"ok": False, "error": "unknown_context"},
                {"ok": False},
            ]
        )

        with self.assertRaises(SessionUnavailable):
            with InvestigationSession(
                {"profile": "lab"}, request=request
            ) as session:
                session.check()

        operations = [
            call.args[1]["operation"] for call in request.call_args_list
        ]

        self.assertEqual(operations, ["open", "check", "close"])

    def test_disconnect_unwinds_scope_and_restores_signal_handlers(
        self,
    ) -> None:
        original = signal.getsignal(signal.SIGHUP)
        request = Mock(side_effect=[self.opened(), {"ok": True}])

        with self.assertRaisesRegex(SessionUnavailable, "connection closed"):
            with chat.stop_on_disconnect():
                with InvestigationSession({"profile": "lab"}, request=request):
                    handler = signal.getsignal(signal.SIGHUP)

                    if not callable(handler):
                        self.fail("Disconnect handler was not installed")

                    handler(signal.SIGHUP, None)

        self.assertEqual(signal.getsignal(signal.SIGHUP), original)
        self.assertEqual(
            [call.args[1]["operation"] for call in request.call_args_list],
            ["open", "close"],
        )

    def test_investigations_exclude_each_other_and_release_the_lease(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / "lease"

            with investigation_lock(path) as first:
                self.assertTrue(first)

                with investigation_lock(path) as second:
                    self.assertFalse(second)

            with investigation_lock(path) as after:
                self.assertTrue(after)

    def test_model_command_keeps_token_out_of_arguments_and_has_only_aws_tools(
        self,
    ) -> None:
        session = InvestigationSession({"profile": "lab"})
        session.token = "a" * 64
        session.session_id = "b" * 32

        command = chat.worker_command(session, 1800)

        self.assertNotIn(session.token, json.dumps(command))
        self.assertIn("-t", command)
        self.assertNotIn("control.sock", json.dumps(command))
        self.assertIn("HERMES_LAB_CONTEXT_ID", command)

    def test_executor_failure_stops_remote_worker_and_waits_for_client(
        self,
    ) -> None:
        session = Mock(token="a" * 64, session_id="b" * 32)
        session.check.side_effect = SessionUnavailable("lost")
        process = Mock()
        process.poll.return_value = None

        with (
            patch.object(
                chat.subprocess, "Popen", return_value=process
            ) as start,
            patch.object(chat.subprocess, "run") as stop,
        ):
            with self.assertRaises(SessionUnavailable):
                chat.run_chat(session, 1800, "question")

        self.assertIn("stop", stop.call_args.args[0])
        process.wait.assert_called_once_with(timeout=10)

        command = start.call_args.args[0]

        self.assertNotIn(session.token, json.dumps(command))
        self.assertEqual(
            start.call_args.kwargs["env"]["HERMES_LAB_CONTEXT_ID"],
            session.token,
        )


if __name__ == "__main__":
    unittest.main()
