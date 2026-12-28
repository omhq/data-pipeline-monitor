import sys

if sys.version_info[:2] != (3, 14):
    raise RuntimeError("pipeline-monitor requires Python 3.14")
