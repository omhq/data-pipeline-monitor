import builtins
import ctypes
import errno
import importlib
import json
import os
import platform
import resource
import struct
import sys
import types
import zoneinfo
from collections.abc import Iterator, Mapping, Sequence
from importlib.machinery import ModuleSpec
from typing import Any, NoReturn

MEMORY_BYTES = 512 * 1024 * 1024
CODE_NAME = "<python>"

# Loaded before the box closes, because nothing can be opened after that.
MODULES = (
    "base64",
    "binascii",
    "bisect",
    "calendar",
    "collections",
    "collections.abc",
    "contextlib",
    "copy",
    "csv",
    "dataclasses",
    "datetime",
    "decimal",
    "enum",
    "fractions",
    "functools",
    "gzip",
    "hashlib",
    "heapq",
    "hmac",
    "html",
    "html.parser",
    "io",
    "itertools",
    "json",
    "math",
    "operator",
    "random",
    "re",
    "statistics",
    "string",
    "textwrap",
    "time",
    "typing",
    "unicodedata",
    "urllib.parse",
    "uuid",
    "xml.etree.ElementTree",
    "zlib",
    "zoneinfo",
    # Used by datetime.strptime, which would load it only when called.
    "_strptime",
)

# All that running Python needs: use its own memory, wait, tell the time, end,
# and read and write what is already open. Anything else is refused, such as
# opening a file, connecting to a network, or starting or stopping a program.
# The numbers are from the kernel's headers for each processor.
ALLOWED_CALLS: dict[str, tuple[int, dict[str, int]]] = {
    "x86_64": (
        0xC000003E,
        {
            "read": 0,
            "write": 1,
            "close": 3,
            "lseek": 8,
            "mmap": 9,
            "mprotect": 10,
            "munmap": 11,
            "brk": 12,
            "rt_sigaction": 13,
            "rt_sigprocmask": 14,
            "rt_sigreturn": 15,
            "sched_yield": 24,
            "mremap": 25,
            "madvise": 28,
            "nanosleep": 35,
            "getpid": 39,
            "exit": 60,
            "gettimeofday": 96,
            "getrusage": 98,
            "sigaltstack": 131,
            "gettid": 186,
            "futex": 202,
            "restart_syscall": 219,
            "clock_gettime": 228,
            "clock_getres": 229,
            "clock_nanosleep": 230,
            "exit_group": 231,
            "getrandom": 318,
        },
    ),
    "aarch64": (
        0xC00000B7,
        {
            "close": 57,
            "lseek": 62,
            "read": 63,
            "write": 64,
            "exit": 93,
            "exit_group": 94,
            "futex": 98,
            "nanosleep": 101,
            "clock_gettime": 113,
            "clock_getres": 114,
            "clock_nanosleep": 115,
            "sched_yield": 124,
            "restart_syscall": 128,
            "sigaltstack": 132,
            "rt_sigaction": 134,
            "rt_sigprocmask": 135,
            "rt_sigreturn": 139,
            "getrusage": 165,
            "gettimeofday": 169,
            "getpid": 172,
            "gettid": 178,
            "brk": 214,
            "munmap": 215,
            "mremap": 216,
            "mmap": 222,
            "mprotect": 226,
            "madvise": 233,
            "getrandom": 278,
        },
    ),
}

# Linux constants for seccomp, which filters system calls.
NO_NEW_PRIVILEGES = 38
SET_SECCOMP = 22
FILTER_MODE = 2
LOAD_WORD = 0x20
JUMP_IF_EQUAL = 0x15
RETURN = 0x06
ALLOW = 0x7FFF0000
REFUSE = 0x00050000 | errno.EPERM
KILL = 0x80000000


class BoxError(Exception):
    """The box could not be closed, so nothing was run."""


class Program(ctypes.Structure):
    _fields_ = [("length", ctypes.c_ushort), ("steps", ctypes.c_void_p)]


def filter_steps(machine: str) -> list[bytes]:
    """Write the filter that the kernel runs for every system call."""
    if machine not in ALLOWED_CALLS:
        raise BoxError(f"No closed box for {machine}")

    architecture, calls = ALLOWED_CALLS[machine]

    def step(code: int, value: int, yes: int = 0, no: int = 0) -> bytes:
        return struct.pack("=HBBI", code, yes, no, value)

    steps = [
        step(LOAD_WORD, 4),
        step(JUMP_IF_EQUAL, architecture, yes=1),
        step(RETURN, KILL),
        step(LOAD_WORD, 0),
    ]

    for number in calls.values():
        steps += [step(JUMP_IF_EQUAL, number, no=1), step(RETURN, ALLOW)]

    return [*steps, step(RETURN, REFUSE)]


def close_box() -> None:
    """Give up everything this process could do, for good."""
    if sys.platform != "linux":
        raise BoxError("The closed box needs Linux")

    steps = b"".join(filter_steps(platform.machine()))
    held = ctypes.create_string_buffer(steps, len(steps))
    program = Program(len(steps) // 8, ctypes.addressof(held))
    prctl = ctypes.CDLL(None, use_errno=True).prctl
    prctl.argtypes = [ctypes.c_int] + [ctypes.c_ulong] * 4

    if prctl(NO_NEW_PRIVILEGES, 1, 0, 0, 0) or prctl(
        SET_SECCOMP, FILTER_MODE, ctypes.addressof(program), 0, 0
    ):
        raise BoxError("The kernel refused to close the box")

    check_closed()


def check_closed() -> None:
    """Make sure that it holds, every time, before running any code."""
    attempts = (
        lambda: os.open("/proc/self/environ", os.O_RDONLY),
        lambda: os.listdir("/"),
        lambda: os.pipe(),
        lambda: os.kill(os.getpid(), 0),
    )

    for attempt in attempts:
        try:
            attempt()
        except PermissionError:
            continue

        raise BoxError("The box is not closed")


class Exchange:
    """Messages to and from the reader that started this process."""

    def __init__(self) -> None:
        # Anything the code reads or prints must not mix with them.
        self.incoming = os.fdopen(os.dup(0))
        self.outgoing = os.fdopen(os.dup(1), "w")
        nothing = os.open(os.devnull, os.O_RDWR)

        for standard in (0, 1, 2):
            os.dup2(nothing, standard)

        os.close(nothing)

    def receive(self) -> Any:
        return json.loads(self.incoming.readline())

    def send(self, kind: str, value: object) -> None:
        self.outgoing.write(json.dumps([kind, value], allow_nan=False) + "\n")

    def ask(self, method: str, *arguments: object) -> Any:
        self.send("ask", [method, list(arguments)])
        self.outgoing.flush()
        return self.receive()


class Job:
    """What the code is given. It is the only way out of the box."""

    def __init__(self, request: Mapping[str, Any], exchange: Exchange) -> None:
        self.start_ms: int = request["start_ms"]
        self.end_ms: int = request["end_ms"]
        self.options: dict[str, Any] = request["options"]
        self._exchange = exchange

    def web(self, url: str) -> str:
        """Return the text of a page on an approved website."""
        return self._exchange.ask("web", url)

    def sql(
        self, query: str, values: Sequence[object] = ()
    ) -> list[dict[str, Any]]:
        """Ask the node's connector for the rows of a query."""
        return self._exchange.ask("sql", query, list(values))

    def command(self, text: str) -> dict[str, Any]:
        """Ask the node's connector to run an approved command."""
        return self._exchange.ask("command", text)


class OnlyLoaded:
    """Explain why a module can't be imported."""

    def find_spec(
        self, name: str, path: object = None, target: object = None
    ) -> ModuleSpec | None:
        available = ", ".join(
            item for item in MODULES if not item.startswith("_")
        )
        raise ImportError(
            f"{name} is not in the closed box. Use job.web(url) to read a "
            f"page. Available: {available}"
        )


def prepare() -> list[zoneinfo.ZoneInfo]:
    """Load what the code may use. Returns what must stay in memory."""
    for name in MODULES:
        importlib.import_module(name)

    zones = [
        zoneinfo.ZoneInfo(key)
        for key in sorted(zoneinfo.available_timezones())
    ]
    sys.meta_path[:] = [OnlyLoaded()]
    return zones


def refuse_open(*_: object, **__: object) -> NoReturn:
    raise PermissionError("Files can't be opened in the closed box")


def limit(kind: int, amount: int) -> None:
    resource.setrlimit(kind, (amount, amount))


def records(code: str, job: Job) -> Iterator[dict[str, Any]]:
    module = types.ModuleType("code")
    exec(compile(code, CODE_NAME, "exec"), module.__dict__)

    for record in module.__dict__["read"](job):
        if type(record) is not dict:
            raise TypeError("read must yield dictionaries")

        yield record


def explain(error: BaseException) -> str:
    line = None
    step = error.__traceback__

    while step is not None:
        if step.tb_frame.f_code.co_filename == CODE_NAME:
            line = step.tb_lineno

        step = step.tb_next

    place = f" on line {line}" if line else ""
    return f"{type(error).__name__}{place}: {str(error)[:600]}"


def main() -> None:
    """Close the box, then run the code. Started by the python reader."""
    exchange = Exchange()
    request = exchange.receive()

    try:
        kept = prepare()
        limit(resource.RLIMIT_CPU, request["seconds"])
        limit(resource.RLIMIT_FSIZE, 0)
        limit(resource.RLIMIT_CORE, 0)
        limit(resource.RLIMIT_AS, MEMORY_BYTES)
        close_box()
    except Exception as error:
        exchange.send("unsafe", explain(error))
        exchange.outgoing.flush()
        return

    builtins.open = refuse_open

    try:
        for record in records(request["code"], Job(request, exchange)):
            exchange.send("record", record)

        exchange.send("done", None)
    except Exception as error:
        exchange.send("error", explain(error))

    exchange.outgoing.flush()
    del kept


if __name__ == "__main__":
    main()
