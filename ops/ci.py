"""隔离测试全部执行。集中输出可核验计数，失败的细节仅在本机复现。"""
import contextlib
import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path


def verify(result, expected):
    return (expected > 0 and expected == result.testsRun and result.wasSuccessful()
            and not result.skipped and not result.expectedFailures
            and not result.unexpectedSuccesses)


def main():
    sha = subprocess.check_output(["git","rev-parse","HEAD"], text=True).strip()
    if not re.fullmatch("[0-9a-f]{40}", sha) or sha != os.environ.get("EXPECTED_HEAD"):
        return 2
    with open(os.devnull, "w") as out, contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        suite = unittest.defaultTestLoader.discover("tests")
        expected = suite.countTestCases()
        files = {Path(k.__file__).resolve() for k in tuple(sys.modules.values())
                 if getattr(k, "__file__", None) and Path(k.__file__).name.startswith("test_")}
        if any(p.resolve() not in files for p in Path("tests").rglob("test_*.py")):
            return 3
        result = unittest.TextTestRunner(stream=out).run(suite)
    print(json.dumps(dict(sha=sha, tests=result.testsRun, failures=len(result.failures),
                          errors=len(result.errors), skipped=len(result.skipped))))
    return 0 if verify(result, expected) else 1


if __name__ == "__main__":
    sys.exit(main())
