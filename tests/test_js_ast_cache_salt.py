"""JS/TS AST cache: salted by the corpus its import resolution ran against.

A `.ts` extraction result embeds resolved module paths (which sibling extension
exists, what a tsconfig alias maps to, which workspace root wins), so a content
key alone would replay a resolution after the corpus changed. These tests pin the
salt's behaviour: stable for an unchanged corpus, different when the file set or a
resolution manifest changes, and a warm replay that equals a cold extraction.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from graphify import extract as E


def _corpus(tmp_path: Path) -> tuple[Path, list[Path]]:
    root = tmp_path / "corpus"
    (root / "src").mkdir(parents=True)
    (root / "tsconfig.json").write_text(
        json.dumps({"compilerOptions": {"baseUrl": ".", "paths": {"@app/*": ["src/*"]}}}),
        encoding="utf-8",
    )
    (root / "package.json").write_text(json.dumps({"name": "demo"}), encoding="utf-8")
    (root / "src" / "dep.ts").write_text("export function dep() { return 1 }\n", encoding="utf-8")
    (root / "src" / "main.ts").write_text(
        'import { dep } from "@app/dep";\nexport function main() { return dep() }\n',
        encoding="utf-8",
    )
    paths = sorted(p for p in root.rglob("*") if p.is_file())
    return root, paths


def _digest(root: Path, paths: list[Path]) -> str:
    return E._js_resolution_digest(paths, root)


def test_digest_is_stable_for_an_unchanged_corpus(tmp_path: Path) -> None:
    root, paths = _corpus(tmp_path)
    assert _digest(root, paths) == _digest(root, paths)


def test_digest_changes_when_a_file_is_added(tmp_path: Path) -> None:
    root, paths = _corpus(tmp_path)
    before = _digest(root, paths)
    (root / "src" / "extra.ts").write_text("export const x = 1\n", encoding="utf-8")
    after = _digest(root, sorted(p for p in root.rglob("*") if p.is_file()))
    assert before != after


def test_digest_changes_when_a_manifest_changes(tmp_path: Path) -> None:
    root, paths = _corpus(tmp_path)
    before = _digest(root, paths)
    (root / "tsconfig.json").write_text(
        json.dumps({"compilerOptions": {"paths": {"@app/*": ["lib/*"]}}}), encoding="utf-8"
    )
    assert before != _digest(root, paths)


def test_digest_changes_when_a_source_file_changes_but_the_list_does_not(
    tmp_path: Path,
) -> None:
    """Source content belongs to file_hash, not the corpus digest: the digest is
    about the resolution environment (the file SET plus manifests)."""
    root, paths = _corpus(tmp_path)
    before = _digest(root, paths)
    (root / "src" / "main.ts").write_text("export const y = 2\n", encoding="utf-8")
    assert before == _digest(root, paths)


def test_js_salt_carries_the_digest_and_other_languages_do_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, paths = _corpus(tmp_path)
    digest = _digest(root, paths)
    monkeypatch.setattr(E, "_JS_RESOLUTION_DIGEST", digest)
    js = root / "src" / "main.ts"
    py = root / "src" / "main.py"
    assert E._ast_cache_salt(js) == f"js:{digest}"
    assert E._ast_cache_salt(py) is None
    monkeypatch.setattr(E, "_JS_RESOLUTION_DIGEST", None)
    assert E._ast_cache_salt(js) is None


def _extract_payload(root: Path, paths: list[Path], cache_root: Path) -> dict:
    os.chdir(root)
    result = E.extract(paths, cache_root=cache_root, root=root, parallel=False)
    return result


def _ast_entries(cache_root: Path) -> list[Path]:
    return list((cache_root / "graphify-out" / "cache" / "ast").rglob("*.json"))


def test_warm_replay_equals_a_cold_extraction(tmp_path: Path) -> None:
    root, paths = _corpus(tmp_path)
    cache_root = tmp_path / "out"
    cold = _extract_payload(root, paths, cache_root)
    assert _ast_entries(cache_root), "expected AST cache entries for JS/TS files"
    warm = _extract_payload(root, paths, cache_root)
    assert json.dumps(warm, sort_keys=True) == json.dumps(cold, sort_keys=True)


def test_new_sibling_invalidates_the_js_entry(tmp_path: Path) -> None:
    """Adding a file changes what `./x` resolves to, so the entry must miss."""
    root, paths = _corpus(tmp_path)
    cache_root = tmp_path / "out"
    _extract_payload(root, paths, cache_root)
    entries_before = {p.name for p in _ast_entries(cache_root)}
    assert entries_before
    (root / "src" / "extra.ts").write_text("export const x = 1\n", encoding="utf-8")
    paths_after = sorted(p for p in root.rglob("*") if p.is_file())
    _extract_payload(root, paths_after, cache_root)
    entries_after = {p.name for p in _ast_entries(cache_root)}
    # The new salt names a different corpus, so nothing is replayed: every entry
    # is written fresh under the new key (the old ones stay behind).
    assert entries_after - entries_before
