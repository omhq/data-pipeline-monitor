import json
import os
import resource
import runpy
import sys
import traceback

MEMORY_BYTES = 512 * 1024 * 1024
FILE_BYTES = 64 * 1024 * 1024 + 1


def limit(kind: int, amount: int) -> None:
    resource.setrlimit(kind, (amount, amount))


def main() -> None:
    """Run one file and write its records. Started by the python node."""
    request = json.loads(sys.stdin.read())
    limit(resource.RLIMIT_CPU, request["seconds"])
    limit(resource.RLIMIT_FSIZE, FILE_BYTES)
    limit(resource.RLIMIT_AS, MEMORY_BYTES)

    # Anything the file prints must not mix with the records.
    output = os.fdopen(os.dup(1), "w")
    os.dup2(2, 1)

    def write(kind: str, value: object) -> None:
        output.write(json.dumps([kind, value]) + "\n")

    try:
        read = runpy.run_path(request["file"])["read"]

        for record in read(
            request["start_ms"], request["end_ms"], request["options"]
        ):
            if type(record) is not dict:
                raise TypeError("read must yield dictionaries")

            write("record", record)

        write("done", None)
    except Exception as error:
        write("error", explain(error, request["file"]))

    output.flush()


def explain(error: Exception, file: str) -> str:
    lines = [
        frame.lineno
        for frame in traceback.extract_tb(error.__traceback__)
        if frame.filename == file
    ]
    place = f" on line {lines[-1]}" if lines else ""
    return f"{type(error).__name__}{place}: {str(error)[:300]}"


if __name__ == "__main__":
    main()
