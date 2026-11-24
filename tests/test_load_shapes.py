"""The one graph-loading seam: every consumer shape builds exactly what it built before.

The shapes differ (directed, multigraph, `_src`/`_tgt` stamping, legacy ids),
so each is compared against the loader expression this module replaced, not
against another shape. That is the invariant a refactor of four loaders into
one can silently break, and byte-identical CLI output cannot see it on a graph
without the case that differs.
"""
from __future__ import annotations

import copy
import json
import pickle
from pathlib import Path

import networkx as nx
import pytest
from networkx.readwrite import json_graph

from graphify import load, snapshot
from graphify.load import AFFECTED, CLI, PATH, QUERY, SERVE, load_graph
from graphify.paths import consumed, consumed_graph_rows, read_graph_json
from graphify.serve import _get_trigram_index, _path_search_graph, _trigram_cache_key

NODES = [
    {"id": "b", "label": "b()", "source_file": "pkg/b.py", "source_location": "L1"},
    {"id": "a", "label": "a()", "source_file": "pkg/a.py", "source_location": "L1"},
    {"id": "c", "label": "c()", "source_file": "pkg/c.py", "source_location": "L1"},
]
LINKS = [
    {"source": "a", "target": "b", "relation": "calls", "confidence": "EXTRACTED"},
    # parallel link on the same pair: collapses in a plain Graph
    {"source": "a", "target": "b", "relation": "references", "confidence": "INFERRED"},
    # persisted in flipped endpoint order with explicit direction markers (#2309)
    {"source": "b", "target": "c", "relation": "imports", "_src": "c", "_tgt": "b"},
]


def _write(tmp_path: Path, *, directed: bool = False, multigraph: bool = False,
           edges_key: bool = False, nodes=None, links=None) -> Path:
    data = {
        "directed": directed,
        "multigraph": multigraph,
        "graph": {},
        "nodes": NODES if nodes is None else nodes,
        "built_at_commit": "abc123",
    }
    data["edges" if edges_key else "links"] = LINKS if links is None else links
    path = tmp_path / "graph.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _graph(path: Path, *flags: str) -> nx.Graph:
    return json_graph.node_link_graph(
        dict(read_graph_json(path), *flags), edges="links"
    )


def _edges(G: nx.Graph) -> list:
    """Edge rows with keys when the graph has them, without when it does not."""
    if G.is_multigraph():
        return list(G.edges(keys=True, data=True))
    return list(G.edges(data=True))


def _expected(path: Path, shape: str) -> nx.Graph:
    """The loader expression each caller used before the seam existed."""
    raw = read_graph_json(path)
    if "links" not in raw and "edges" in raw:
        raw = dict(raw, links=raw["edges"])
    logical = bool(raw.get("directed", False))
    if shape in (SERVE, CLI, PATH, AFFECTED):
        raw = {**raw, "directed": True}
    if shape == PATH:
        raw = {**raw, "multigraph": True}
    elif shape == SERVE and any(
        (l["source"], l["target"]) in {(m["source"], m["target"]) for m in raw["links"] if m is not l}
        for l in raw["links"]
    ):
        raw = {**raw, "multigraph": True}
    if shape == QUERY:
        rows = consumed_graph_rows(dict(raw, links=raw.get("links", [])))
    else:
        rows = dict(raw, nodes=consumed(raw["nodes"]), links=consumed(raw["links"]))
    G = json_graph.node_link_graph(rows, edges="links")
    if shape == SERVE:
        G.graph["_logical_directed"] = logical
        G.graph["_built_at_commit"] = raw["built_at_commit"].strip()
    return G


@pytest.mark.parametrize(
    "shape,write_kwargs",
    [
        (SERVE, {}),
        (SERVE, {"directed": True, "multigraph": True}),
        (CLI, {}),
        (CLI, {"multigraph": True}),
        (QUERY, {}),
        (QUERY, {"directed": True}),
        (PATH, {}),
        (AFFECTED, {}),
        (PATH, {"edges_key": True}),
    ],
)
def test_shape_builds_what_its_old_loader_built(tmp_path, shape, write_kwargs):
    path = _write(tmp_path, **write_kwargs)

    G = load_graph(path, shape)
    want = _expected(path, shape)

    assert type(G) is type(want)
    assert list(G.nodes) == list(want.nodes)
    assert list(G.nodes(data=True)) == list(want.nodes(data=True))
    assert _edges(G) == _edges(want)
    # markers, not just structure (the legacy flag's value has its own test)
    for marker in ("_logical_directed", "_built_at_commit"):
        assert G.graph.get(marker) == want.graph.get(marker)
    assert ("_legacy_ids" in G.graph) == (shape in (SERVE, QUERY))


def test_affected_and_cli_are_the_same_graph_so_they_share_a_sidecar(tmp_path, monkeypatch):
    """`_SIDECAR_SHAPE` is only safe if the two builds are identical, not similar."""
    path = _write(tmp_path, multigraph=True)
    monkeypatch.setenv("GRAPHIFY_SNAPSHOT", "1")

    cli = load_graph(path, CLI)
    affected = load_graph(path, AFFECTED)

    def stripped(G):
        blob = dict(G.graph)
        for key in ("_graph_path", "_load_shape"):
            blob.pop(key, None)
        return pickle.dumps({"graph": blob, "nodes": list(G.nodes(data=True)),
                             "edges": _edges(G)}, protocol=4)

    assert stripped(cli) == stripped(affected)
    assert snapshot.struct_path(path, CLI).exists()
    assert not snapshot.struct_path(path, AFFECTED).exists()


def test_snapshot_hit_returns_the_same_graph(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPHIFY_SNAPSHOT", "1")
    path = _write(tmp_path)

    first = load_graph(path, PATH)
    assert snapshot.struct_path(path, PATH).exists()
    second = load_graph(path, PATH)

    assert list(second.nodes(data=True)) == list(first.nodes(data=True))
    assert _edges(second) == _edges(first)
    assert second.graph["_graph_path"] == str(path)
    assert second.graph["_load_shape"] == PATH


def test_a_stale_or_broken_sidecar_falls_back_to_json(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPHIFY_SNAPSHOT", "1")
    path = _write(tmp_path)
    fresh = load_graph(path, QUERY)

    dest = snapshot.struct_path(path, QUERY)
    dest.write_bytes(b"not a pickle")
    assert list(load_graph(path, QUERY).edges(data=True)) == list(fresh.edges(data=True))

    # valid pickle, but for a different file generation
    dest.write_bytes(pickle.dumps({"key": {"v": -1}, "G": nx.Graph()}, protocol=5))
    assert list(load_graph(path, QUERY).nodes) == list(fresh.nodes)


def test_snapshot_is_off_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("GRAPHIFY_SNAPSHOT", raising=False)
    path = _write(tmp_path)
    load_graph(path, SERVE)
    assert not list(tmp_path.glob("graph.json.gfy-*"))


def test_legacy_ids_reach_the_shape_that_warns(tmp_path):
    legacy_nodes = [
        {"id": "mod", "label": "mod.py", "source_file": "pkg/mod.py", "source_location": "L1"},
        {"id": "func", "label": "func()", "source_file": "pkg/mod.py", "source_location": "L2"},
    ]
    path = _write(tmp_path, nodes=legacy_nodes, links=[])

    assert load_graph(path, QUERY).graph["_legacy_ids"] is True
    assert load_graph(path, SERVE).graph["_legacy_ids"] is True
    assert "_legacy_ids" not in load_graph(path, CLI).graph


def test_affected_keeps_its_no_graph_path_contract(tmp_path):
    """`affected` never stashes a path in its graph dict; nothing else should start."""
    path = _write(tmp_path)
    assert "_graph_path" not in load_graph(path, AFFECTED).graph
    assert load_graph(path, CLI).graph["_graph_path"] == str(path)


def test_affected_still_keys_the_trigram_cache_on_its_file(tmp_path, monkeypatch):
    """The graph dict stays clean, but the on-disk trigram cache still gets a source.

    The index is a function of the file's nodes, not of a shape, so `affected`
    shares the one the CLI writes instead of rebuilding it per process (that
    rebuild was 1.2-2.7 s of a cold `affected`). Proven by making the build path
    raise: only a cache hit can resolve the node.
    """
    monkeypatch.setenv("GRAPHIFY_TRIGRAM_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.delenv("GRAPHIFY_TRIGRAM_CACHE_DISABLE", raising=False)
    path = _write(tmp_path)

    first = load_graph(path, CLI)
    _get_trigram_index(first)                       # build + persist
    assert list((tmp_path / "cache").glob("trigram-*.pkl"))

    affected = load_graph(path, AFFECTED)
    assert "_graph_path" not in affected.graph
    assert _trigram_cache_key(affected) is not None
    monkeypatch.setattr("graphify.serve._node_fields", _boom_fields)
    assert _get_trigram_index(affected)["ids"] == list(first.nodes)


def _boom_fields(_G):
    raise AssertionError("_node_fields was rebuilt for the affected shape")


def test_path_search_graph_is_persisted_and_reused(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPHIFY_SNAPSHOT", "1")
    path = _write(tmp_path)

    first = _path_search_graph(load_graph(path, PATH), undirected=False)
    dest = snapshot.search_path(path, "directed")
    assert dest.exists()

    second = _path_search_graph(load_graph(path, PATH), undirected=False)
    assert list(second.nodes) == list(first.nodes)
    assert list(second.edges) == list(first.edges)
    assert second.is_directed()
    # The persisted index must reproduce the built one's neighbour order too:
    # the search reads positions, and a reordered adjacency of the same edge
    # set would break a tie between equal-length routes.
    for nid in first.nodes:
        assert ([second.ids[i] for i in second.neighbours(second.pos[nid])]
                == [first.ids[i] for i in first.neighbours(first.pos[nid])]), nid


def test_serve_and_path_share_the_persisted_search_graph(tmp_path, monkeypatch):
    """Both shapes keep every link, so the sorted graph is the same object."""
    monkeypatch.setenv("GRAPHIFY_SNAPSHOT", "1")
    path = _write(tmp_path, directed=True, multigraph=True)

    from_path = _path_search_graph(load_graph(path, PATH), undirected=False)
    snapshot.search_path(path, "directed").unlink()
    from_serve = _path_search_graph(load_graph(path, SERVE), undirected=False)

    assert list(from_serve.edges) == list(from_path.edges)
    assert snapshot.search_path(path, "directed").exists()


def test_a_shape_that_collapses_links_never_reads_the_shared_search_graph(tmp_path, monkeypatch):
    """cli keeps the file's multigraph flag; with parallel links it would differ."""
    monkeypatch.setenv("GRAPHIFY_SNAPSHOT", "1")
    path = _write(tmp_path, multigraph=False)

    _path_search_graph(load_graph(path, CLI), undirected=False)
    assert not snapshot.search_path(path, "directed").exists()


def test_unknown_shape_is_refused(tmp_path):
    with pytest.raises(ValueError):
        load_graph(_write(tmp_path), "nope")


def test_a_missing_file_still_raises_the_read_error(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_graph(tmp_path / "nope.json", SERVE)


def test_affected_reports_the_same_runtime_error(tmp_path):
    from graphify.affected import load_graph as affected_load

    with pytest.raises(RuntimeError, match="Cannot read graph file"):
        affected_load(tmp_path / "nope.json")


def _graph_shape(G: nx.Graph) -> tuple:
    """Everything about a graph a reader can observe, in order."""
    edges = (
        list(G.edges(keys=True, data=True))
        if G.is_multigraph()
        else list(G.edges(data=True))
    )
    return (type(G).__name__, G.is_directed(), list(G.nodes(data=True)), edges, G.graph)


# Cases the direct builder has to reproduce exactly: the reader's own quirks
# (str()-ed attribute keys, `key` staying an attribute on a plain graph,
# id-less rows) and the shapes the benchmark graphs actually use.
_NODE_LINK_CASES = {
    "plain": {"directed": False, "multigraph": False,
              "nodes": [{"id": "a"}, {"id": "b", "label": "b()"}],
              "links": [{"source": "a", "target": "b", "relation": "calls"}]},
    "directed_plain": {"directed": True, "multigraph": False,
                       "nodes": [{"id": "a"}, {"id": "b"}],
                       "links": [{"source": "a", "target": "b", "relation": "calls"},
                                 {"source": "b", "target": "a", "relation": "calls"}]},
    "parallel_links": {"directed": False, "multigraph": True,
                       "nodes": [{"id": "a"}, {"id": "b"}],
                       "links": [{"source": "a", "target": "b", "relation": "calls"},
                                 {"source": "a", "target": "b", "relation": "references"},
                                 {"source": "b", "target": "a", "relation": "imports"}]},
    "directed_parallel": {"directed": True, "multigraph": True,
                          "nodes": [{"id": "a"}, {"id": "b"}],
                          "links": [{"source": "a", "target": "b", "relation": "calls"},
                                    {"source": "a", "target": "b", "relation": "references"}]},
    "explicit_keys": {"directed": False, "multigraph": True,
                      "nodes": [{"id": "a"}, {"id": "b"}],
                      "links": [{"source": "a", "target": "b", "key": "k1", "weight": 1.0},
                                {"source": "a", "target": "b", "key": "k2", "weight": 2.0},
                                # a repeated key merges into the existing attributes
                                {"source": "a", "target": "b", "key": "k1", "weight": 3.0}]},
    "self_loops": {"directed": True, "multigraph": True,
                   "nodes": [{"id": "a"}],
                   "links": [{"source": "a", "target": "a", "relation": "contains"},
                             {"source": "a", "target": "a", "relation": "contains"}]},
    "endpoint_absent_from_nodes": {"directed": True, "multigraph": True,
                                   "nodes": [{"id": "a"}],
                                   "links": [{"source": "a", "target": "ghost"},
                                             {"source": "ghost", "target": "ghost"}]},
    "no_ids_and_list_ids": {"directed": False, "multigraph": False,
                            "nodes": [{"label": "first"}, {"id": ["p", "q"]},
                                      {"id": ["x", ["y"]], "label": "nested"}, {"label": "last"}],
                            "links": [{"source": ["p", "q"], "target": 2, "1": "non-str key"},
                                      {"source": 0, "target": ["p", "q"]}]},
    "duplicate_node_rows": {"directed": False, "multigraph": False,
                            "nodes": [{"id": "a", "label": "a()"}, {"id": "a", "source_file": "a.py"}],
                            "links": [{"source": "a", "target": "a"}]},
    "graph_slot_and_key_attribute": {"directed": False, "multigraph": False, "graph": {"name": "g"},
                                     "nodes": [{"id": "a"}, {"id": "b"}],
                                     "links": [{"source": "a", "target": "b", "key": 7,
                                                "weight": 1.0},
                                               {"source": "a", "target": "b", "weight": 2.5}]},
}


@pytest.mark.parametrize("case", sorted(_NODE_LINK_CASES))
def test_fast_node_link_graph_matches_networkx(case):
    """The direct builder must be indistinguishable from the reader it replaced."""
    rows = copy.deepcopy(_NODE_LINK_CASES[case])

    want = json_graph.node_link_graph(rows, edges="links")
    got = load._node_link_graph(copy.deepcopy(rows))

    assert _graph_shape(got) == _graph_shape(want)


@pytest.mark.parametrize("case", sorted(_NODE_LINK_CASES))
def test_fast_node_link_graph_matches_networkx_through_consumed(case):
    """Same, driven by the lazy row generators `_build_from_json` actually passes."""
    rows = _NODE_LINK_CASES[case]
    # `consumed` reverses its list in place and the builder keeps the rows, so
    # each loader gets its own deep copy.
    want = json_graph.node_link_graph(
        dict(rows, nodes=consumed(copy.deepcopy(rows["nodes"])),
             links=consumed(copy.deepcopy(rows["links"]))),
        edges="links",
    )
    got = load._node_link_graph(
        dict(rows, nodes=consumed(copy.deepcopy(rows["nodes"])),
             links=consumed(copy.deepcopy(rows["links"])))
    )

    assert _graph_shape(got) == _graph_shape(want)
