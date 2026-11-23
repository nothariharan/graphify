"""One place that turns graph.json into the networkx graph a command needs.

Every consumer used to open-code its own read of graph.json. They differ in
exactly four ways, and each difference is load-bearing for that consumer's
output, so they are spelled out here as a *shape* rather than duplicated:

| shape    | direction        | multigraph                       | link rows get `_src`/`_tgt` | legacy-id note |
|----------|------------------|----------------------------------|-----------------------------|----------------|
| serve    | forced directed  | file flag, or forced if parallel | no                          | yes            |
| cli      | forced directed  | file flag                        | no                          | no             |
| query    | file flag        | file flag                        | yes                         | yes            |
| path     | forced directed  | forced multigraph                | no                          | no             |
| affected | forced directed  | file flag                        | no                          | no             |

Why each one looks like that:

- **serve** (`graphify.serve._read_graph`): tools must recover stored arc order
  (`directed: True`) while reporting logical direction separately, and parallel
  links must survive even when the serialized flag says otherwise (#4500).
- **cli** (`graphify.cli._load_cli_graph`): `explain` needs caller->callee
  direction and nothing else.
- **query** (`graphify.cli` `query` branch): deliberately *undirected* so BFS
  explores callers as well as callees, with direction preserved per edge by the
  `_src`/`_tgt` markers `consumed_graph_rows` stamps.
- **path**: directed *and* multigraph so every relation stored for a traversed
  pair survives to be printed, instead of last-writer-wins preferring one
  (#2074).
- **affected** (`graphify.affected.load_graph`): directed for reverse
  traversal; it never needed the markers or the legacy note.

The other half of the seam is the snapshot sidecar (`graphify.snapshot`): a
cache hit returns the pickled graph for that shape, a miss builds exactly what
the JSON path builds and writes it for the next process. `load_graph` is the
only function either side has to know about, so a new consumer cannot
accidentally ship without the cache.
"""
from __future__ import annotations

from itertools import count
from pathlib import Path

import networkx as nx
from networkx.readwrite import json_graph

from graphify.paths import consumed, consumed_graph_rows, read_graph_json

# The shape names double as the snapshot sidecar's shape tag, so keep them stable.
SERVE = "serve"
CLI = "cli"
QUERY = "query"
PATH = "path"
AFFECTED = "affected"

SHAPES = frozenset({SERVE, CLI, QUERY, PATH, AFFECTED})

# Shapes whose edge multiset is every stored link (no parallel link can be lost).
# The sorted shortest-path graph is built from that multiset, so two shapes in
# this set share one persisted search graph (see serve._path_search_graph).
_ALL_LINKS = frozenset({SERVE, PATH})


# Shapes whose build is byte-for-byte another shape's: same forced flags, same
# link rows, same graph class. AFFECTED and CLI differ only in how their caller
# reports a read error and in whether the trigram cache key is stashed, so they
# share one structure sidecar instead of duplicating 67 MB per graph.
_SIDECAR_SHAPE = {AFFECTED: CLI}


def load_graph(graph_path, shape: str = SERVE) -> nx.Graph:
    """The networkx graph `shape` expects for `graph_path`.

    Raises like the JSON read always did: FileNotFoundError / OSError for a
    missing or unreadable file, json.JSONDecodeError for a corrupt one. Callers
    that print their own message keep doing so; this function never hides an
    error behind the cache (a miss is rebuilt, not swallowed).

    The returned graph carries `G.graph["_graph_path"]` (except the affected
    shape, which has never used it) and `G.graph["_load_shape"]`, plus the
    per-shape markers its caller pops: `_legacy_ids` where the shape checks for
    pre-#1504 ids, `_logical_directed` / `_built_at_commit` for serve.
    """
    if shape not in SHAPES:
        raise ValueError(f"unknown graph load shape: {shape!r}")
    path = Path(graph_path)
    sidecar = _SIDECAR_SHAPE.get(shape, shape)
    G = _from_snapshot(path, sidecar)
    if G is None:
        G = _build_from_json(path, shape)
        _to_snapshot(path, G, sidecar)
    if shape != AFFECTED:
        # Source path for the on-disk trigram cache key (`_get_trigram_index`)
        # and for the persisted shortest-path graph (`_path_search_graph`).
        G.graph["_graph_path"] = str(path)
    else:
        # `affected` keeps its graph dict free of `_graph_path` (its output never
        # names the file, and `graph` is what node_link_data re-serializes), but
        # the on-disk trigram cache is keyed on the source file, not on the
        # shape: without a source a cold `affected` rebuilt the whole index on
        # every call (1.2 s on the 27k graph, 2.7 s on the 70k one). The object
        # attribute is invisible to `node_link_data`, so the contract holds.
        try:
            G._gfy_graph_source = str(path)
        except Exception:
            pass
    G.graph["_load_shape"] = shape
    # Tag for the persisted traversal state (per-node degrees + the integer
    # adjacency index). It is an attribute on the graph OBJECT, not a key in
    # `G.graph`: a subgraph derived from this graph must not inherit the tag,
    # because its degrees are not the file's, and an inherited key would make it
    # read -- and then overwrite -- the whole file's entry. The traversal view
    # tags itself explicitly (`serve._traversal_view`).
    try:
        G._gfy_traversal_tag = shape
    except Exception:
        pass
    return G


def shares_all_links(shape: str | None) -> bool:
    """True when a graph of this shape kept every stored link on load."""
    return shape in _ALL_LINKS


def _from_snapshot(path: Path, shape: str):
    try:
        from graphify import snapshot as _snapshot
        return _snapshot.load_graph(path, shape=shape)
    except Exception:
        return None


def _to_snapshot(path: Path, G: nx.Graph, shape: str) -> None:
    try:
        from graphify import snapshot as _snapshot
        _snapshot.store_graph(path, G, shape=shape)
    except Exception:
        pass


def _build_from_json(path: Path, shape: str) -> nx.Graph:
    data = read_graph_json(path)
    if "links" not in data and "edges" in data:
        data = dict(data, links=data["edges"])

    # Read before any forcing below: serve records the on-disk logical flag
    # separately from the load-time override (#2309/#2487).
    logical_directed = bool(data.get("directed", False)) if shape == SERVE else False

    if shape in (SERVE, CLI, PATH, AFFECTED):
        data = {**data, "directed": True}
    if shape == PATH:
        data = {**data, "multigraph": True}
    elif shape == SERVE and _has_parallel_links(data.get("links")):
        # Repair files whose links hold parallel edges while the serialized flag
        # says otherwise (#4500): restore every relationship, same as the
        # forced "directed" above, instead of collapsing parallel edges.
        data = {**data, "multigraph": True}

    legacy = _has_legacy_ids(data.get("nodes", []), path) if shape in (SERVE, QUERY) else False

    if shape == QUERY:
        rows = consumed_graph_rows(dict(data, links=data.get("links", [])))
    else:
        rows = dict(data, nodes=consumed(data["nodes"]), links=consumed(data["links"]))
    G = _node_link_graph(rows)

    if shape == SERVE:
        G.graph["_logical_directed"] = logical_directed
        # node_link_graph drops top-level keys other than data["graph"], so the
        # build commit export.to_json writes there is stashed by hand (#3354).
        commit = data.get("built_at_commit")
        if isinstance(commit, str) and commit.strip():
            G.graph["_built_at_commit"] = commit.strip()
    if shape in (SERVE, QUERY):
        G.graph["_legacy_ids"] = legacy
    return G


def _to_tuple(value):
    """`networkx.readwrite.json_graph.node_link._to_tuple`, for node ids."""
    if not isinstance(value, tuple | list):
        return value
    return tuple(map(_to_tuple, value))


def _node_link_graph(rows: dict, *, fast: bool = True) -> nx.Graph:
    """`node_link_graph(rows, edges="links")` — same graph, one direct pass.

    `node_link_graph` walks its public `add_node`/`add_edge` API row by row, so
    every one of the 556k links on the benchmark graph pays a kwargs dict, an
    edge-key lookup, an attribute-dict copy and a `_clear_cache` call. That is
    ~4 s of the cold load, which is the whole of the MCP server's time to first
    answer when no structure sidecar exists yet.

    This fills the same dict-of-dicts itself: node order, edge order, multigraph
    key allocation and the graph-level `graph` slot are all exactly what the
    reader produces, and each row *is* the attribute dict it becomes (the reader
    builds a copy, but the rows are consumed as they are read, so there is
    nothing left to keep the copy apart from). JSON object keys are always
    `str`, which is what the reader's `str(k)` guarantees.
    `test_fast_node_link_graph_matches_networkx` diffs every case against it,
    and `fast=False` keeps the reader available for that test.

    Consumes the rows: each one is stripped of its `source`/`target`/`key` and
    kept as the edge's (or node's) attribute dict, so `rows` is unusable after.
    """
    if not fast:
        return json_graph.node_link_graph(rows, edges="links")
    nodes, links = rows["nodes"], rows["links"]
    multigraph = bool(rows.get("multigraph", True))
    directed = bool(rows.get("directed", False))
    G = nx.MultiGraph() if multigraph else nx.Graph()
    if directed:
        G = G.to_directed()
    G.graph = rows.get("graph", {})

    node_attrs = G._node
    succ = G._succ if directed else G._adj
    # Where the reverse of an edge lives: `_pred` when arcs are separate,
    # otherwise the very same undirected adjacency map (networkx assigns both
    # directions there, so a later `b -> a` row finds the pair already present).
    back = G._pred if directed else succ
    counter = count()
    for row in nodes:
        node = _to_tuple(row.get("id", next(counter)))
        row.pop("id", None)
        existing = node_attrs.get(node)
        if existing is None:
            node_attrs[node] = row
            succ[node] = {}
            if directed:
                back[node] = {}
        else:
            # add_node merges a repeated id's attributes instead of replacing them.
            existing.update(row)

    for row in links:
        u, v = row.pop("source"), row.pop("target")
        if isinstance(u, list):
            u = tuple(u)
        if isinstance(v, list):
            v = tuple(v)
        # add_edge's endpoint auto-creation: an unknown endpoint becomes a node
        # with no attributes, appended where the edge first mentions it.
        if u not in node_attrs:
            node_attrs[u] = {}
            succ[u] = {}
            if directed:
                back[u] = {}
        if v not in node_attrs:
            node_attrs[v] = {}
            succ[v] = {}
            if directed:
                back[v] = {}
        if not multigraph:
            # `datadict` is shared by both endpoints (undirected) or by the
            # successor and predecessor maps (directed), so a later edge on the
            # same pair merges into the same dict instead of replacing it.
            existing = succ[u].get(v)
            if existing is None:
                succ[u][v] = row
                back[v][u] = row
            else:
                existing.update(row)
            continue
        key = row.pop("key", None)
        keydict = succ[u].get(v)
        if keydict is None:
            keydict = {}
            keydict[0 if key is None else key] = row
            succ[u][v] = keydict
            back[v][u] = keydict
            continue
        if key is None:
            key = len(keydict)
            while key in keydict:
                key += 1
        existing = keydict.get(key)
        if existing is None:
            keydict[key] = row
        else:
            existing.update(row)
    return G


def _has_parallel_links(links) -> bool:
    from graphify.build import has_parallel_links
    return bool(has_parallel_links(links, directed=True))


def _has_legacy_ids(nodes: list, path: Path) -> bool:
    try:
        from graphify.build import graph_has_legacy_ids, legacy_id_source_prefix
        return bool(graph_has_legacy_ids(nodes, source_prefix=legacy_id_source_prefix(path)))
    except Exception:
        return False
