"""JS/TS fact cache: content-keyed, salted by the corpus digest, path-free.

The fact pass re-parses every `.ts/.tsx` on every build unless its facts are
cached. A cached fact carries RESOLVED module targets, so the entry is only valid
for the corpus state it was computed against — that is what the digest salt names.
These tests pin the payload round-trip, the hit, the invalidation, and the
no-cache path for relative inputs.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from graphify import extract as E
from graphify.extractors import resolution as R


def _corpus(tmp_path: Path) -> tuple[Path, list[Path]]:
    root = tmp_path / "corpus"
    (root / "src").mkdir(parents=True)
    (root / "tsconfig.json").write_text(
        json.dumps({"compilerOptions": {"baseUrl": ".", "paths": {"@app/*": ["src/*"]}}}),
        encoding="utf-8",
    )
    (root / "src" / "dep.ts").write_text("export function dep() { return 1 }\n", encoding="utf-8")
    (root / "src" / "main.ts").write_text(
        'import { dep } from "@app/dep";\nexport function main() { return dep() }\n',
        encoding="utf-8",
    )
    return root, sorted(p for p in root.rglob("*") if p.is_file())


def _facts_for(paths: list[Path], root: Path) -> R._SymbolResolutionFacts:
    facts = R._SymbolResolutionFacts()
    for path in paths:
        if path.suffix != ".ts":
            continue
        R._extend_js_facts(facts, R._js_facts_one(path))
    return facts


def test_payload_round_trip(tmp_path: Path) -> None:
    root, paths = _corpus(tmp_path)
    R.set_js_facts_cache_context(root, tmp_path / "out", "digest")
    try:
        facts = _facts_for(paths, root)
        assert facts.imports and facts.exports
    finally:
        R.set_js_facts_cache_context(root, tmp_path / "out", None)
    payload = R._js_facts_payload(facts, root)
    # The stored form names no absolute path (portable across checkouts).
    assert str(root).replace("\\", "/") not in json.dumps(payload)
    restored = R._js_facts_from_payload(payload, root)
    assert restored is not None
    for name in ("declarations", "imports", "aliases", "exports",
                 "star_exports", "namespace_exports", "uses"):
        assert getattr(restored, name) == getattr(facts, name), name


def test_second_run_reads_the_cache(tmp_path: Path) -> None:
    root, paths = _corpus(tmp_path)
    cache_root = tmp_path / "out"
    first = _facts_for(paths, root)  # no context: nothing cached
    R.set_js_facts_cache_context(root, cache_root, "digest-1")
    try:
        computed = _facts_for(paths, root)
        served = _facts_for(paths, root)
    finally:
        R.set_js_facts_cache_context(root, cache_root, None)
    assert json.dumps(R._js_facts_payload(computed, root), sort_keys=True) == json.dumps(
        R._js_facts_payload(first, root), sort_keys=True
    )
    assert json.dumps(R._js_facts_payload(served, root), sort_keys=True) == json.dumps(
        R._js_facts_payload(computed, root), sort_keys=True
    )
    entries = list((cache_root / "graphify-out" / "cache" / "jsfacts").rglob("*.json"))
    assert entries, "expected jsfacts entries"


def test_another_digest_is_a_miss(tmp_path: Path) -> None:
    root, paths = _corpus(tmp_path)
    cache_root = tmp_path / "out"
    R.set_js_facts_cache_context(root, cache_root, "digest-A")
    try:
        _facts_for(paths, root)
    finally:
        R.set_js_facts_cache_context(root, cache_root, None)
    before = {p.name for p in (cache_root / "graphify-out" / "cache" / "jsfacts").rglob("*.json")}
    R.set_js_facts_cache_context(root, cache_root, "digest-B")
    try:
        _facts_for(paths, root)
    finally:
        R.set_js_facts_cache_context(root, cache_root, None)
    after = {p.name for p in (cache_root / "graphify-out" / "cache" / "jsfacts").rglob("*.json")}
    assert after - before, "a different corpus digest must write new entries"


def test_no_context_means_no_cache_entries(tmp_path: Path) -> None:
    root, paths = _corpus(tmp_path)
    cache_root = tmp_path / "out"
    R.set_js_facts_cache_context(root, cache_root, None)
    _facts_for(paths, root)
    assert not (cache_root / "graphify-out" / "cache" / "jsfacts").exists()


def test_warm_extraction_matches_cold_with_fact_cache(tmp_path: Path) -> None:
    root, paths = _corpus(tmp_path)
    cache_root = tmp_path / "out"
    os.chdir(root)
    cold = E.extract(paths, cache_root=cache_root, root=root, parallel=False)
    warm = E.extract(paths, cache_root=cache_root, root=root, parallel=False)
    assert json.dumps(warm, sort_keys=True) == json.dumps(cold, sort_keys=True)
    assert list((cache_root / "graphify-out" / "cache" / "jsfacts").rglob("*.json"))
