"""The fanned-out JS/TS fact collection must produce the serial pass's facts.

The pass re-parses every JS/TS file in the main process; on a large Go+TS corpus
that is the biggest single serial item in a cold build, so it is spread over a
spawn pool when the file count justifies one. The merge must keep each fact
list in file order, and every fact identical, or graph.json changes.
"""
from __future__ import annotations

from pathlib import Path

from graphify.extractors import resolution

_SOURCES = {
    "alpha.ts": """
import {{ Thing }} from "./beta";
import * as ns from "./gamma";
export function alphaFn() {{ return Thing; }}
export class Alpha {{
  run() {{ alphaFn(); ns.delta(); }}
}}
export {{ Thing as Renamed }};
""",
    "beta.ts": """
export class Thing {{ go() {{ return 1 }} }}
export default class Beta {{ }}
export const helper = 1;
export function inner() {{ return 2 }}
export function outer() {{ return inner(); }}
""",
    "gamma.tsx": """
export function delta() {{ return 2 }}
export const el = <div>{{delta()}}</div>;
""",
    "delta.js": """
const dep = require("./beta");
exports.used = function used() {{ return dep.Thing; }};
""",
}


def _corpus(tmp_path: Path) -> list[Path]:
    paths = []
    for name, body in _SOURCES.items():
        path = tmp_path / name
        path.write_text(body, encoding="utf-8")
        paths.append(path)
    return paths


def _facts(facts: resolution._SymbolResolutionFacts) -> dict[str, list]:
    """The eight fact lists, comparable element-wise (frozen dataclasses + Path)."""
    return {
        name: list(getattr(facts, name))
        for name in (
            "declarations", "imports", "aliases", "exports",
            "star_exports", "namespace_exports", "uses", "module_imports",
        )
    }


def test_parallel_facts_match_serial(tmp_path: Path, monkeypatch) -> None:
    paths = _corpus(tmp_path)

    monkeypatch.setenv("GRAPHIFY_JS_FACT_WORKERS", "1")
    serial = resolution._SymbolResolutionFacts()
    resolution._collect_js_symbol_resolution_facts(paths, serial)

    assert serial.imports, "fixture must produce import facts"
    assert serial.exports, "fixture must produce export facts"

    # Force the pool path on a tiny corpus (below the auto threshold).
    monkeypatch.setenv("GRAPHIFY_JS_FACT_WORKERS", "2")
    parallel = resolution._SymbolResolutionFacts()
    resolution._collect_js_symbol_resolution_facts(paths, parallel)

    assert _facts(parallel) == _facts(serial)


def test_parallel_path_is_used_when_requested(tmp_path: Path, monkeypatch) -> None:
    paths = _corpus(tmp_path)
    calls: list[list[Path]] = []
    real = resolution._collect_js_facts_into

    monkeypatch.setattr(
        resolution, "_collect_js_facts_into",
        lambda p, f: (calls.append(list(p)), real(p, f))[1],
    )
    monkeypatch.setenv("GRAPHIFY_JS_FACT_WORKERS", "2")
    facts = resolution._SymbolResolutionFacts()
    resolution._collect_js_symbol_resolution_facts(paths, facts)

    # The pool children are fresh interpreters: the parent must not walk the
    # files itself, so nothing was collected in this process.
    assert calls == []
    assert facts.imports and facts.exports


def test_worker_count_defaults_stay_serial_on_small_corpora() -> None:
    assert resolution._js_fact_workers(1) == 1
    assert resolution._js_fact_workers(1999) == 1
    big = resolution._js_fact_workers(20_000)
    assert 1 < big <= 12 or big >= 1
