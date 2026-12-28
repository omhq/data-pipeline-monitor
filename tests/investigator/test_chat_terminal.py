import fcntl
import os
import pty
import select
import signal
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from pathlib import Path


class ChatTerminalTests(unittest.TestCase):
    def test_worker_child_owns_foreground_and_reads_two_messages(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            child = (
                "import os\nimport sys\n"
                "assert os.tcgetpgrp(0) == os.getpgrp()\n"
                "sys.stdout.write('KEYBOARD_READY\\n')\n"
                "sys.stdout.flush()\n"
                "first = input()\nsecond = input()\n"
                "sys.stdout.write('READ:' + first + ':' + second + '\\n')\n"
                "sys.stdout.flush()\n"
            )
            code = (
                "from pathlib import Path\n"
                "from investigator.runtime import chat_worker\n"
                f"chat_worker.WORKERS = Path({directory!r}) / 'workers'\n"
                f"command = {[sys.executable, '-u', '-c', child]!r}\n"
                "raise SystemExit(chat_worker.run_command("
                "command, 'b' * 32, 5))\n"
            )

            master, slave = pty.openpty()

            def prepare() -> None:
                os.setsid()
                fcntl.ioctl(slave, termios.TIOCSCTTY, 0)

            process = subprocess.Popen(
                [sys.executable, "-c", code],
                cwd=Path(__file__).resolve().parents[2],
                stdin=slave,
                stdout=slave,
                stderr=slave,
                preexec_fn=prepare,
            )

            os.close(slave)

            output = bytearray()
            sent = False

            try:
                deadline = time.monotonic() + 8

                while time.monotonic() < deadline:
                    ready, _, _ = select.select([master], [], [], 0.1)

                    if ready:
                        try:
                            chunk = os.read(master, 65536)
                        except OSError:
                            break

                        output.extend(chunk)

                    if not sent and b"KEYBOARD_READY" in output:
                        os.write(master, b"first\nsecond\n")
                        sent = True

                    if process.poll() is not None:
                        break

                self.assertEqual(process.wait(timeout=3), 0, bytes(output))
                self.assertIn(b"READ:first:second", output)
                self.assertFalse(
                    list((Path(directory) / "workers").glob("*.pid"))
                )
            finally:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGTERM)
                    process.wait(timeout=7)

                os.close(master)


if __name__ == "__main__":
    unittest.main()
