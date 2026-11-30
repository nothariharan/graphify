"""Tests for the terse graph projections (def/callers/callees/outline/importers/tests)."""

from __future__ import annotations

import json

import pytest

from graphify import terse


def _node(nid, label, path="", line="", **extra):
    node = {"id": nid, "label": label, "source_file": path, "file_type": "code"}
    if line:
        node["source_location"] = f"L{line}"
    node.update(extra)
    return node


def _link(source, target, relation, path="", line="", **extra):
    link = {"source": source, "target": target, "relation": relation}
    if path:
        link["source_file"] = path
    if line:
        link["source_location"] = f"L{line}"
    link.update(extra)
    return link


@pytest.fixture
def graph():
    nodes = [
        _node("f_models", "models.py", "pkg/models.py", 1),
        _node("f_adapters", "adapters.py", "pkg/adapters.py", 1),
        _node("f_init", "__init__.py", "pkg/__init__.py", 1),
        _node("f_api", "api.py", "pkg/api.py", 1),
        _node("f_tests", "test_models.py", "tests/test_models.py", 1),
        _node("f_other_models", "models.py", "pkg2/models.py", 1),
        _node(
            "cls_session", "Session", "pkg/models.py", 10,
            _callable=True, _callable_class=True, community=1,
        ),
        _node("m_mount", ".mount()", "pkg/models.py", 12, _callable=True),
        _node("fn_merge", "merge_setting()", "pkg/models.py", 30, _callable=True),
        _node("fn_prepare", "prepare_request()", "pkg/models.py", 40, _callable=True),
        _node(
            "cls_adapter", "HTTPAdapter", "pkg/adapters.py", 5,
            _callable=True, _callable_class=True,
        ),
        _node("m_send", ".send()", "pkg/adapters.py", 7, _callable=True),
        _node("fn_consumer", "consume()", "pkg/api.py", 18, _callable=True),
        _node("fn_other", "other()", "pkg/api.py", 25, _callable=True),
        _node("t_mount", "test_mount()", "tests/test_models.py", 3, _callable=True),
        _node("t_prepare", "test_prepare_request()", "tests/test_models.py", 12, _callable=True),
        _node("fn_session", "session()", "pkg/utils.py", 9, _callable=True),
        _node(
            "r_doc", "Constructs and sends a Request.", "pkg/models.py", 10,
            file_type="rationale",
        ),
    ]
    nodes.extend(
        _node(f"fn_thing_{i}", f"thing_{i}()", "pkg/things.py", 100 + i, _callable=True)
        for i in range(10)
    )
    links = [
        _link("cls_session", "m_mount", "method", "pkg/models.py", 12),
        _link("cls_adapter", "m_send", "method", "pkg/adapters.py", 7),
        _link("m_mount", "fn_prepare", "calls", "pkg/models.py", 14),
        _link("fn_merge", "fn_prepare", "calls", "pkg/models.py", 33),
        _link("fn_consumer", "m_mount", "calls", "pkg/api.py", 20),
        _link("fn_other", "fn_merge", "calls", "pkg/api.py", 25),
        _link("t_mount", "m_mount", "calls", "tests/test_models.py", 4),
        _link("t_mount", "fn_merge", "references", "tests/test_models.py", 8),
        _link("f_adapters", "f_models", "imports_from", "pkg/adapters.py", 2),
        _link("f_init", "f_models", "re_exports", "pkg/__init__.py", 1),
        _link("f_models", "r_doc", "rationale_for", "pkg/models.py", 10),
        _link("f_tests", "cls_session", "references", "tests/test_models.py", 2),
    ]
    return {
        "directed": False,
        "multigraph": False,
        "nodes": nodes,
        "links": links,
        "built_at_commit": "test",
    }


def test_def_exact_case_does_not_match_lowercase_helper(graph):
    result = terse.def_cmd(graph, "Session")
    assert result.lines == ("pkg/models.py:10  class  Session",)
    assert result.exit_code == 0


def test_def_method_bare_and_qualified(graph):
    assert terse.def_cmd(graph, "mount").lines == (
        "pkg/models.py:12  method  Session.mount()",
    )
    assert terse.def_cmd(graph, "Session.mount").lines == (
        "pkg/models.py:12  method  Session.mount()",
    )


def test_def_fuzzy_is_marked(graph):
    result = terse.def_cmd(graph, "sess")
    assert result.lines and all(line.startswith("~") for line in result.lines)


def test_def_no_match_exit_4(graph):
    result = terse.def_cmd(graph, "NoSuchThing")
    assert result.exit_code == 4
    assert result.lines == ("no match: NoSuchThing (try: rg -n 'NoSuchThing')",)


def test_def_fuzzy_ambiguity_lists_candidates(graph):
    result = terse.def_cmd(graph, "thing")
    assert result.exit_code == 3
    assert result.lines[0].startswith("ambiguous 'thing': 10 symbols (")


def test_callers_reports_call_sites_and_qualifies_method(graph):
    result = terse.callers_cmd(graph, "mount")
    assert result.lines == (
        "pkg/api.py:20  calls  consume()",
        "tests/test_models.py:4  calls  test_mount()",
        r"# graph call edges; for dynamic calls also: rg -n 'mount\('",
    )


def test_callers_files_only_collapses_to_paths(graph):
    result = terse.callers_cmd(graph, "mount", files_only=True)
    assert result.lines == ("pkg/api.py", "tests/test_models.py")


def test_callers_no_edges_is_not_a_claim_of_no_callers(graph):
    result = terse.callers_cmd(graph, "thing_0")
    assert result.exit_code == 4
    assert result.lines == (
        "no call edges for thing_0 in graph (try: rg -n 'thing_0\\(')",
    )


def test_callees_projects_outgoing_calls(graph):
    result = terse.callees_cmd(graph, "merge_setting")
    assert result.lines == ("pkg/models.py:33  calls  prepare_request()",)


def test_callees_on_a_class_includes_its_methods(graph):
    result = terse.callees_cmd(graph, "Session")
    assert "pkg/models.py:14  calls  prepare_request()" in result.lines


def test_outline_is_one_file_sorted_and_excludes_docs(graph):
    result = terse.outline_cmd(graph, "pkg/models.py")
    assert result.lines == (
        "10  class  Session",
        "12  method  .mount()",
        "30  function  merge_setting()",
        "40  function  prepare_request()",
    )


def test_outline_accepts_unique_basename(graph):
    assert terse.outline_cmd(graph, "adapters.py").lines == (
        "5  class  HTTPAdapter",
        "7  method  .send()",
    )


def test_outline_ambiguous_basename_lists_candidates(graph):
    result = terse.outline_cmd(graph, "models.py")
    assert result.exit_code == 3
    assert "pkg/models.py" in result.lines[0]
    assert "pkg2/models.py" in result.lines[0]


def test_outline_no_file_exit_4(graph):
    result = terse.outline_cmd(graph, "nope.py")
    assert result.exit_code == 4
    assert result.lines == ("no file in graph: nope.py (try: rg --files | rg 'nope.py')",)


def test_importers_rolls_up_to_unique_files(graph):
    result = terse.importers_cmd(graph, "pkg.models")
    assert result.lines == ("pkg/__init__.py", "pkg/adapters.py")


def test_importers_accepts_file_basename(graph):
    result = terse.importers_cmd(graph, "models.py")
    assert result.lines == ("pkg/__init__.py", "pkg/adapters.py")


def test_tests_uses_edges_when_present(graph):
    result = terse.tests_cmd(graph, "Session")
    assert result.lines == ("tests/test_models.py",)


def test_tests_marks_path_only_heuristic(graph):
    result = terse.tests_cmd(graph, "prepare_request")
    assert result.lines == (
        "tests/test_models.py",
        "# heuristic: label/path match, not a call edge",
    )


def test_tests_no_match_exit_4(graph):
    result = terse.tests_cmd(graph, "NoSuchThing")
    assert result.exit_code == 4


def test_cap_and_all(graph):
    calls = [
        _link(f"fn_other_{i}", "fn_merge", "calls", "pkg/api.py", 100 + i)
        for i in range(25)
    ]
    graph["nodes"].extend(
        _node(f"fn_other_{i}", f"other_{i}()", "pkg/api.py", 100 + i, _callable=True)
        for i in range(25)
    )
    graph["links"].extend(calls)
    capped = terse.callers_cmd(graph, "merge_setting", cap=3)
    assert len(capped.lines) == 5
    assert capped.lines[-2] == "... 23 more (--all)"
    full = terse.callers_cmd(graph, "merge_setting", show_all=True)
    assert len(full.lines) == 27


def test_run_cli_prints_and_sets_exit_code(graph, tmp_path, capsys):
    path = tmp_path / "graph.json"
    path.write_text(json.dumps(graph), encoding="utf-8")

    terse.run_cli("def", ["Session", "--graph", str(path)])
    assert capsys.readouterr().out == "pkg/models.py:10  class  Session\n"

    with pytest.raises(SystemExit) as exc:
        terse.run_cli("def", ["NoSuchThing", "--graph", str(path)])
    assert exc.value.code == 4
    assert capsys.readouterr().out.startswith("no match:")


def _two_sends(graph):
    graph["nodes"].append(_node("cls_client", "Client", "pkg/client.py", 3, _callable=True, _callable_class=True))
    graph["nodes"].append(_node("m_send2", ".send()", "pkg/client.py", 9, _callable=True))
    graph["links"].append(_link("cls_client", "m_send2", "method"))
    graph["links"].append(_link("fn_other", "m_send2", "calls", "pkg/api.py", 26))
    return graph


def test_callers_refuses_to_merge_two_definitions(graph):
    result = terse.callers_cmd(_two_sends(graph), "send")
    assert result.exit_code == terse.EXIT_AMBIGUOUS
    assert result.lines == (
        "ambiguous 'send': 2 definitions; pick one as Class.send or FILE:send",
        "pkg/adapters.py:7  method  HTTPAdapter.send()",
        "pkg/client.py:9  method  Client.send()",
    )


def test_callers_picks_one_definition_by_class_or_file(graph):
    graph = _two_sends(graph)
    by_class = terse.callers_cmd(graph, "Client.send")
    by_file = terse.callers_cmd(graph, "client.py:send")
    assert by_class.lines[0] == "pkg/api.py:26  calls  other()"
    assert by_class.lines == by_file.lines


def test_long_names_are_not_cut(graph):
    graph["nodes"].append(_node("t_long", "test_" + "x" * 60 + "()", "tests/test_models.py", 50, _callable=True))
    graph["links"].append(_link("t_long", "fn_merge", "calls", "tests/test_models.py", 51))
    result = terse.callers_cmd(graph, "merge_setting", show_all=True)
    assert any(line.endswith("test_" + "x" * 60 + "()") for line in result.lines)


def test_callers_lists_every_site_inside_a_confirmed_caller(tmp_path):
    src = (
        "def target():\n"            # 1
        "    pass\n"                 # 2
        "\n"                         # 3
        "def outer():\n"             # 4
        "    target()\n"             # 5
        "    def inner():\n"         # 6
        "        return 1\n"         # 7
        "    # target() in a comment\n"  # 8
        "    return target(\n"       # 9
        "    )\n"                    # 10
        "\n"                         # 11
        "def bystander():\n"         # 12
        "    target()\n"             # 13
    )
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "m.py").write_text(src, encoding="utf-8")
    graph = {
        "nodes": [
            _node("t", "target()", "pkg/m.py", 1, _callable=True),
            _node("o", "outer()", "pkg/m.py", 4, _callable=True),
            _node("i", "inner()", "pkg/m.py", 6, _callable=True),
            _node("b", "bystander()", "pkg/m.py", 12, _callable=True),
        ],
        "links": [_link("o", "t", "calls", "pkg/m.py", 5)],
    }
    result = terse.callers_cmd(graph, "target", root=tmp_path)
    assert result.lines[:2] == (
        "pkg/m.py:5  calls  outer()",
        "pkg/m.py:9  calls  outer()",
    )
    assert result.lines[-1] == "pkg/m.py:13  text  target("
    without_root = terse.callers_cmd(graph, "target")
    assert without_root.lines[:-1] == ("pkg/m.py:5  calls  outer()",)


def _xcheck_repo(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "tests").mkdir()
    files = {
        "pkg/a.py": ["def target():", "    pass", "", "def caller():", "    target()"],
        "pkg/b.py": ["def target():", "    pass", "", "def other():", "    target()"],
        "pkg/c.ts": ["target(1)"],
        "tests/test_a.py": ["def test_x():", "    target()"],
    }
    for name, lines in files.items():
        (tmp_path / name).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {
        "nodes": [
            _node("t", "target()", "pkg/a.py", 1, _callable=True),
            _node("c", "caller()", "pkg/a.py", 4, _callable=True),
            _node("t2", "target()", "pkg/b.py", 1, _callable=True),
            _node("o", "other()", "pkg/b.py", 4, _callable=True),
            _node("x", "test_x()", "tests/test_a.py", 1, _callable=True),
            _node("ts", "c.ts", "pkg/c.ts", 1),
        ],
        "links": [
            _link("c", "t", "calls", "pkg/a.py", 5),
            _link("o", "t2", "calls", "pkg/b.py", 5),
        ],
    }


@pytest.mark.parametrize("use_rg", [False, True])
def test_callers_text_check_skips_other_definitions_and_languages(tmp_path, monkeypatch, use_rg):
    """A call the graph resolves to another same-named function, a call in a
    file of another language, and a test call are not reported as misses."""
    if use_rg and terse.shutil.which("rg") is None:
        pytest.skip("rg not on PATH")
    if not use_rg:
        monkeypatch.setattr(terse.shutil, "which", lambda _: None)
    graph = _xcheck_repo(tmp_path)
    result = terse.callers_cmd(graph, "pkg/a.py:target", root=tmp_path)
    assert result.lines[0] == "pkg/a.py:5  calls  caller()"
    assert result.lines[-1] == (
        "# rg agrees: no other target( call outside tests (1 more in test files), so no grep is needed"
    )


def test_callers_text_check_lists_a_call_the_graph_missed(tmp_path, monkeypatch):
    monkeypatch.setattr(terse.shutil, "which", lambda _: None)
    graph = _xcheck_repo(tmp_path)
    graph["links"] = graph["links"][:1]
    result = terse.callers_cmd(graph, "pkg/a.py:target", root=tmp_path)
    assert result.lines[-1] == "pkg/b.py:5  text  target("
    assert result.lines[-2].startswith("# rg finds 1 call(s) outside tests with no graph edge")


def test_callers_tree_text_check_covers_every_expanded_name(graph, tmp_path, monkeypatch):
    """The tree's text check scans for every name it expanded, not only the target."""
    monkeypatch.setattr(terse.shutil, "which", lambda _: None)
    for name, body in {"pkg/api.py": "", "pkg/cli.py": "", "pkg/late.py": "x = consume()"}.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(body + chr(10), encoding="utf-8")
    deep = _deep(graph)
    deep["nodes"].append(_node("f_late", "late.py", "pkg/late.py", 1))
    result = terse.callers_cmd(deep, "mount", depth=3, root=tmp_path)
    assert result.lines[-1] == "pkg/late.py:1  text  consume("


@pytest.mark.parametrize("location", ["pkg/a_test.go:12", "web/x.test.ts:3", "tests/t.py:4,9"])
def test_is_test_file_accepts_a_location(location):
    assert terse._is_test_file(location)


def test_with_code_appends_the_source_line(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "m.py").write_text("def f(a, b):\n    return g(a)\n", encoding="utf-8")
    rows = ("pkg/m.py:2  calls  f()", "~pkg/m.py:1  function  f()", "missing.py:3  calls  x()", "# trailer")
    assert terse.with_code(rows, tmp_path) == (
        "pkg/m.py:2  calls  f()  | return g(a)",
        "~pkg/m.py:1  function  f()  | def f(a, b):",
        "missing.py:3  calls  x()",
        "# trailer",
    )


def _deep(graph):
    graph["nodes"].append(_node("fn_top", "top()", "pkg/cli.py", 5, _callable=True))
    graph["nodes"].append(_node("t_top", "test_top()", "tests/test_cli.py", 3, _callable=True))
    graph["links"].append(_link("fn_top", "fn_consumer", "calls", "pkg/cli.py", 6))
    graph["links"].append(_link("t_top", "fn_consumer", "calls", "tests/test_cli.py", 4))
    return graph


def test_callers_depth_indents_each_hop_and_folds_tests(graph):
    result = terse.callers_cmd(_deep(graph), "mount", depth=3)
    assert result.lines == (
        "pkg/api.py:20  calls  consume()",
        "  pkg/cli.py:6  calls  top()",
        "  tests/test_cli.py:4  1 test caller(s)",
        "tests/test_models.py:4  calls  test_mount()",
        "# 3 hops of graph call edges, indented per hop; tests are not expanded",
    )


def test_callers_depth_one_is_the_flat_listing(graph):
    assert terse.callers_cmd(graph, "mount", depth=1) == terse.callers_cmd(graph, "mount")


def test_chain_prints_one_hop_per_line(graph):
    result = terse.chain_cmd(_deep(graph), "top", "prepare_request")
    assert result.lines[:3] == (
        "pkg/cli.py:6  top() -> consume()",
        "pkg/api.py:20  consume() -> Session.mount()",
        "pkg/models.py:14  Session.mount() -> prepare_request()",
    )


def test_chain_ends_with_both_definitions(graph):
    result = terse.chain_cmd(_deep(graph), "top", "prepare_request")
    assert result.lines[3] == "# ends:"
    assert result.lines[4].startswith("pkg/cli.py:5  ") and "top()" in result.lines[4]
    assert "prepare_request()" in result.lines[5]
    assert len(result.lines) == 6


def test_chain_follows_call_direction_only(graph):
    result = terse.chain_cmd(_deep(graph), "prepare_request", "top")
    assert result.exit_code == terse.EXIT_NOT_FOUND


def test_chain_lets_the_path_pick_among_same_named_starts(graph):
    graph = _two_sends(graph)
    graph["links"].append(_link("m_send2", "fn_merge", "calls", "pkg/client.py", 10))
    plain = terse.chain_cmd(graph, "Client.send", "merge_setting")
    result = terse.chain_cmd(graph, "send", "merge_setting")
    assert result.exit_code == 0
    assert result.lines[: plain.lines.index("# ends:") + 3] == plain.lines
    assert result.lines[-1].startswith("# send has 1 other definition(s)")


def test_chain_prefers_a_start_outside_tests(graph):
    graph = _two_sends(graph)
    graph["links"].append(_link("m_send2", "fn_merge", "calls", "pkg/client.py", 10))
    graph["nodes"].append(_node("t_send", "send()", "tests/test_send.py", 2, _callable=True))
    graph["links"].append(_link("t_send", "fn_merge", "calls", "tests/test_send.py", 3))
    result = terse.chain_cmd(graph, "send", "merge_setting")
    assert result.lines[0].startswith("pkg/client.py:10  ")


def test_run_cli_depth_and_chain(graph, tmp_path, capsys):
    path = tmp_path / "graph.json"
    path.write_text(json.dumps(_deep(graph)), encoding="utf-8")
    terse.run_cli("callers", ["mount", "--depth", "2", "--graph", str(path)])
    assert "  pkg/cli.py:6  calls  top()" in capsys.readouterr().out.splitlines()
    terse.run_cli("chain", ["top", "prepare_request", "--graph", str(path)])
    assert capsys.readouterr().out.splitlines()[0] == "pkg/cli.py:6  top() -> consume()"


@pytest.mark.parametrize(
    "path, expected",
    [
        ("pkg/api/login_test.go", True),
        ("src/app.test.ts", True),
        ("src/app.spec.tsx", True),
        ("src/FooTest.java", True),
        ("tests/helpers.py", True),
        ("pkg/test_utils.py", True),
        ("pkg/api/login.go", False),
        ("pkg/contest.go", False),
        ("src/latest.ts", False),
    ],
)
def test_is_test_file_across_languages(path, expected):
    assert terse._is_test_file(path) is expected


def test_snippet_keeps_the_callee_visible_on_a_long_line():
    code = "decrypted, err := decryptedGrafanaReceivers(amConfig.Receivers, someOtherArgument, notifier.DecryptIntegrationSettings(ctx))"
    cut = terse._snippet(code, "DecryptIntegrationSettings")
    assert "DecryptIntegrationSettings" in cut
    assert cut.startswith("...") and len(cut) <= terse._CODE_MAX
    assert terse._snippet("short()", "short") == "short()"


def test_with_code_centres_each_tree_row_on_its_callee(tmp_path):
    pad = "x" * 100
    (tmp_path / "a.py").write_text(f"v = {pad} + target(1)\nw = {pad} + middle(2)\n", encoding="utf-8")
    rows = ("a.py:1  calls  middle()", "  a.py:2  calls  top()")
    out = terse.with_code(rows, tmp_path, "target")
    assert "target(1)" in out[0]
    assert "middle(2)" in out[1]
