"""The fanned-out JS/TS fact collection must produce the serial pass's facts.

The pass re-parses every JS/TS file in the main process; on a large Go+TS corpus
that is the biggest single serial item in a cold build, so it is spread over a
spawn pool when the file count justifies one. The merge must keep each fact
list in file order, and every fact identical, or graph.json changes.
"""
from __future__ import annotations

import os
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
    assert big == max(1, min(os.cpu_count() or 4, 20_000 // 250))


def test_parallel_facts_honour_language_overrides(tmp_path: Path, monkeypatch) -> None:
    # Spawned workers start with no overrides. A file that is TypeScript only
    # through .graphifyrc must still be walked there, as it is serially.
    from graphify.rcfile import get_language_overrides, set_language_overrides

    sources = {
        "util.tpl": "export function formatName(a: string) { return a; }\n",
        "main.tpl": (
            'import { formatName } from "./util.tpl";\n'
            'export function run() { return formatName("x"); }\n'
        ),
    }
    paths = []
    for name, body in sources.items():
        path = tmp_path / name
        path.write_text(body, encoding="utf-8")
        paths.append(path)

    previous = get_language_overrides()
    set_language_overrides({".tpl": ".ts"})
    try:
        monkeypatch.setenv("GRAPHIFY_JS_FACT_WORKERS", "1")
        serial = resolution._SymbolResolutionFacts()
        resolution._collect_js_symbol_resolution_facts(paths, serial)
        assert serial.imports and serial.uses, "override must make .tpl TypeScript"

        monkeypatch.setenv("GRAPHIFY_JS_FACT_WORKERS", "2")
        parallel = resolution._SymbolResolutionFacts()
        resolution._collect_js_symbol_resolution_facts(paths, parallel)
    finally:
        set_language_overrides(previous)

    assert _facts(parallel) == _facts(serial)


def test_parallel_facts_keep_member_uses_after_every_call_use(tmp_path: Path, monkeypatch) -> None:
    # The serial pass appends every file's class-member uses (extends/implements)
    # after all files' call uses; the merge must keep that order, or graph.json
    # writes the same edges in a different order.
    sources = {
        "base.ts": "export class Base {}\nexport function make() { return 1; }\n",
        "one.ts": (
            'import { Base, make } from "./base";\n'
            "export class One extends Base { run() { return make(); } }\n"
            "export function first() { return make(); }\n"
        ),
        "two.ts": (
            'import { Base, make } from "./base";\n'
            "export class Two extends Base { run() { return make(); } }\n"
            "export function second() { return make(); }\n"
        ),
    }
    paths = []
    for name, body in sources.items():
        path = tmp_path / name
        path.write_text(body, encoding="utf-8")
        paths.append(path)

    monkeypatch.setenv("GRAPHIFY_JS_FACT_WORKERS", "1")
    serial = resolution._SymbolResolutionFacts()
    resolution._collect_js_symbol_resolution_facts(paths, serial)
    relations = [use.relation for use in serial.uses]
    assert relations.count("inherits") == 2, relations
    assert relations.index("inherits") > max(
        i for i, rel in enumerate(relations) if rel != "inherits"
    ), "fixture must put member uses after every call use"

    monkeypatch.setenv("GRAPHIFY_JS_FACT_WORKERS", "2")
    parallel = resolution._SymbolResolutionFacts()
    resolution._collect_js_symbol_resolution_facts(paths, parallel)

    assert _facts(parallel) == _facts(serial)
