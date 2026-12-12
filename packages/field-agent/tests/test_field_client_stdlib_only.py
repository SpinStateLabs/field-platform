"""C-W7-09 (ADR-0180 P1): ``field_client.py`` imports the standard library only, so a consumer can vendor the one file
(ADR-0179 S4). Two proofs, and a proof that the first one can fail:

1. static: every import in the file (at any depth, including inside functions) names a standard-library module; a
   relative import, a star import, ``__import__`` and ``importlib`` are refused;
2. dynamic: the file, loaded by path with ``-I -S`` (no site-packages, no user site, no working-directory path), imports
   and builds a client. A third-party import would raise ModuleNotFoundError there.
3. the static checker is run on sources that DO import something else, and must report each."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

from field_agent import field_client as fc_mod

FILE = Path(fc_mod.__file__)


def non_stdlib_imports(source: str) -> list[str]:
    """Names of everything in ``source`` that is not a plain standard-library import; empty when the file is clean."""
    bad: list[str] = []
    allowed = set(sys.stdlib_module_names) | {"__future__"}
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            bad += [a.name for a in node.names if a.name.split(".")[0] not in allowed]
        elif isinstance(node, ast.ImportFrom):
            if node.level != 0 or not node.module:
                bad.append("." * node.level + (node.module or ""))
            elif node.module.split(".")[0] not in allowed:
                bad.append(node.module)
            elif any(a.name == "*" for a in node.names):
                bad.append(f"{node.module}.*")
        elif isinstance(node, ast.Name) and node.id in ("__import__", "importlib"):
            bad.append(node.id)
        elif isinstance(node, ast.Attribute) and node.attr in ("import_module", "__import__"):
            bad.append(node.attr)
    return bad


def test_the_module_imports_only_the_standard_library():
    assert non_stdlib_imports(FILE.read_text(encoding="utf-8")) == []


def test_the_module_loads_with_no_site_packages_and_builds_a_client():
    code = (
        "import importlib.util, sys\n"
        f"spec = importlib.util.spec_from_file_location('fc_standalone', {str(FILE)!r})\n"
        "m = importlib.util.module_from_spec(spec); sys.modules['fc_standalone'] = m; spec.loader.exec_module(m)\n"
        "c = m.FieldClient('https://estate.invalid', 'a', 't')\n"
        "assert c.check('x').decision == 'BLOCK'\n"      # no network: unreachable is a BLOCK
        "print('ok')\n"
    )
    out = subprocess.run([sys.executable, "-I", "-S", "-c", code], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0 and out.stdout.strip() == "ok", out.stderr[-600:]


@pytest.mark.parametrize("source,expect", [
    ("import httpx\n", ["httpx"]),
    ("import os, requests\n", ["requests"]),
    ("from field_core.hosts import is_internal_host\n", ["field_core.hosts"]),
    ("from . import x\n", ["."]),
    ("from .usage import parse_ts\n", [".usage"]),
    ("from os import *\n", ["os.*"]),
    ("def f():\n    import yaml\n", ["yaml"]),
    ("x = __import__('httpx')\n", ["__import__"]),
    ("import importlib\nimportlib.import_module('httpx')\n", ["importlib", "import_module"]),
    ("import json\nfrom datetime import datetime\n", []),
])
def test_the_checker_reports_what_it_should(source, expect):
    got = non_stdlib_imports(source)
    assert sorted(set(got)) == sorted(set(expect)), got
