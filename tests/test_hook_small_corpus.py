"""On a small corpus the hook guard says to grep and read directly.

On a small project, grep and plain reads cost fewer tokens than the graph
queries the reminder points to, so the reminder is swapped for a note saying so.
"""
import io
import json
import sys

import pytest

from graphify import __main__ as m


def _project(tmp_path, monkeypatch, files):
    monkeypatch.setattr("graphify.paths.GRAPHIFY_OUT", "graphify-out")
    monkeypatch.setattr("graphify.paths.GRAPHIFY_OUT_NAME", "graphify-out")
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    monkeypatch.delenv("GRAPHIFY_SMALL_CORPUS_TOKENS", raising=False)
    monkeypatch.delenv("GRAPHIFY_HOOK_STRICT", raising=False)
    monkeypatch.chdir(tmp_path)
    out = tmp_path / "graphify-out"
    out.mkdir()
    (out / "graph.json").write_text("{}", encoding="utf-8")
    manifest = {}
    for name, size in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * size)
        manifest[name] = {"mtime": 0, "ast_hash": "", "semantic_hash": ""}
    (out / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def _guard(kind, payload, monkeypatch, strict=False):
    class _Stdin:
        buffer = io.BytesIO(json.dumps(payload).encode("utf-8"))

    monkeypatch.setattr(sys, "stdin", _Stdin())
    buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buf)
    m._run_hook_guard(kind, strict=strict)
    return buf.getvalue()


GREP = {"session_id": "s", "tool_name": "Grep", "tool_input": {"pattern": "foo"}}
READ = {"session_id": "s", "tool_name": "Read", "tool_input": {"file_path": "a.py"}}


def _note(out, event="PreToolUse"):
    hook = json.loads(out)["hookSpecificOutput"]
    assert hook["hookEventName"] == event
    assert "permissionDecision" not in hook
    return hook["additionalContext"]


@pytest.mark.parametrize("kind,payload", [("search", GREP), ("read", READ)])
def test_small_corpus_gets_the_note(kind, payload, tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch, {"a.py": 4_000, "b.py": 4_000})
    note = _note(_guard(kind, payload, monkeypatch))
    assert "~2,000 tokens" in note
    assert "directly" in note
    assert "does not apply" in note


def test_note_keeps_the_reminder_budget(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch, {"a.py": 4_000})
    outs = [_guard("search", GREP, monkeypatch) for _ in range(7)]
    assert sum(1 for o in outs if o) == 5


def test_compact_gets_the_note_as_session_start(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch, {"a.py": 4_000})
    payload = {"hook_event_name": "SessionStart", "source": "compact", "session_id": "s"}
    assert "directly" in _note(_guard("compact", payload, monkeypatch), "SessionStart")


@pytest.mark.parametrize("kind,payload", [("search", GREP), ("read", READ)])
def test_large_corpus_keeps_reminder(kind, payload, tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch, {"a.py": 150_000, "b.py": 150_000})
    assert "graphify query" in _guard(kind, payload, monkeypatch)


def test_strict_block_becomes_the_note_on_small_corpus(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch, {"a.py": 4_000})
    assert "directly" in _note(_guard("read", READ, monkeypatch, strict=True))


def test_images_do_not_count_toward_size(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch, {"a.py": 4_000, "logo.png": 5_000_000})
    assert "directly" in _note(_guard("search", GREP, monkeypatch))


def test_threshold_env_overrides_default(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch, {"a.py": 4_000})
    monkeypatch.setenv("GRAPHIFY_SMALL_CORPUS_TOKENS", "500")
    assert "graphify query" in _guard("search", GREP, monkeypatch)


def test_zero_threshold_turns_bypass_off(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch, {"a.py": 10})
    monkeypatch.setenv("GRAPHIFY_SMALL_CORPUS_TOKENS", "0")
    assert "graphify query" in _guard("search", GREP, monkeypatch)


def test_missing_manifest_keeps_reminder(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch, {"a.py": 10})
    (tmp_path / "graphify-out" / "manifest.json").unlink()
    assert "graphify query" in _guard("search", GREP, monkeypatch)


@pytest.mark.parametrize("pattern", [
    "Session", "class Session", r"def load_config\(", r"\bparse_url\b", "http.client",
    "^class Foo$", "Foo::bar", r"class\s+Session",
])
def test_name_lookup_skips_reminder_when_enabled(pattern, tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch, {"a.py": 300_000})
    payload = {"session_id": "s", "tool_name": "Grep", "tool_input": {"pattern": pattern}}
    assert "graphify query" in _guard("search", payload, monkeypatch)
    monkeypatch.setenv("GRAPHIFY_HOOK_SKIP_LOOKUPS", "1")
    assert _guard("search", {**payload, "session_id": "t"}, monkeypatch) == ""


@pytest.mark.parametrize("command", ["grep -rn Session src", "rg 'class Session' ."])
def test_bash_name_lookup_skips_reminder_when_enabled(command, tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch, {"a.py": 300_000})
    monkeypatch.setenv("GRAPHIFY_HOOK_SKIP_LOOKUPS", "1")
    payload = {"session_id": "s", "tool_name": "Bash", "tool_input": {"command": command}}
    assert _guard("search", payload, monkeypatch) == ""


@pytest.mark.parametrize("pattern", [
    "foo|bar", "load.*config", "TODO fix", "def", r"class Session\(Base", r"raise ValueError\(",
])
def test_broader_search_keeps_reminder_with_lookups_skipped(pattern, tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch, {"a.py": 300_000})
    monkeypatch.setenv("GRAPHIFY_HOOK_SKIP_LOOKUPS", "1")
    payload = {"session_id": "s", "tool_name": "Grep", "tool_input": {"pattern": pattern}}
    assert "graphify query" in _guard("search", payload, monkeypatch)


def test_gemini_still_allows_on_small_corpus(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch, {"a.py": 4_000})
    out = json.loads(_guard("gemini", {}, monkeypatch))
    assert out["decision"] == "allow"
    assert "directly" in out["additionalContext"]


START = {"hook_event_name": "SessionStart", "source": "startup", "session_id": "s"}


def test_session_start_gives_small_corpus_the_note(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch, {"a.py": 4_000})
    assert "does not apply" in _note(_guard("start", START, monkeypatch), "SessionStart")


def test_session_start_is_silent_on_large_corpus(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch, {"a.py": 300_000})
    assert _guard("start", START, monkeypatch) == ""


def test_session_start_is_silent_without_a_graph(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch, {"a.py": 4_000})
    (tmp_path / "graphify-out" / "graph.json").unlink()
    assert _guard("start", START, monkeypatch) == ""


def test_session_start_is_silent_when_bypass_is_off(tmp_path, monkeypatch):
    _project(tmp_path, monkeypatch, {"a.py": 4_000})
    monkeypatch.setenv("GRAPHIFY_SMALL_CORPUS_TOKENS", "0")
    assert _guard("start", START, monkeypatch) == ""
