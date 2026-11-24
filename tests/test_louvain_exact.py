"""The vendored Louvain must return exactly networkx's communities.

`_louvain_vendored` is networkx 3.7's `louvain_communities` with two write-only
structures moved out of the hot loop. Byte-identity of graph.json depends on the
partition being identical, not merely equivalent, so this compares against
`nx.community.louvain_communities` on graphs of several shapes — including
multi-level ones, self-loops, isolates and non-phrasebook weights.
"""
from __future__ import annotations

import random

import networkx as nx
import pytest

from graphify.cluster import _louvain_vendored


def _nx_partition(G: nx.Graph, resolution: float) -> list[set]:
    kwargs: dict = {"seed": 42, "threshold": 1e-4, "resolution": resolution}
    import inspect

    if "max_level" in inspect.signature(nx.community.louvain_communities).parameters:
        kwargs["max_level"] = 10
    return nx.community.louvain_communities(G, **kwargs)


def _same_partition(a: list[set], b: list[set]) -> bool:
    return [set(x) for x in a] == [set(x) for x in b]


def _two_cliques_with_bridge() -> nx.Graph:
    G = nx.Graph()
    for base in (0, 100):
        for i in range(8):
            for j in range(i + 1, 8):
                G.add_edge(base + i, base + j, weight=1.0)
    G.add_edge(3, 104, weight=0.5)
    return G


def _random_graph(seed: int, n: int = 120, p: float = 0.05) -> nx.Graph:
    rng = random.Random(seed)
    G = nx.Graph()
    G.add_nodes_from(range(n))
    for i in range(n):
        for j in range(i + 1, n):
            if rng.random() < p:
                G.add_edge(i, j, weight=rng.choice([0.5, 1.0, 2.0]))
    return G


@pytest.mark.parametrize("resolution", [1.0, 0.5, 2.0])
def test_two_cliques(resolution: float) -> None:
    G = _two_cliques_with_bridge()
    assert _same_partition(
        _louvain_vendored(G, resolution=resolution), _nx_partition(G, resolution)
    )


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_random_graphs(seed: int) -> None:
    G = _random_graph(seed)
    assert _same_partition(
        _louvain_vendored(G, resolution=1.0), _nx_partition(G, resolution=1.0)
    )


def test_self_loops_isolates_and_multigraph_weights() -> None:
    G = _two_cliques_with_bridge()
    G.add_edge(0, 0, weight=3.0)   # self-loop: a pre-reduced community
    G.add_nodes_from(["solo1", "solo2"])  # isolates
    G.add_edge("solo1", "solo2", weight=0.01)
    assert _same_partition(
        _louvain_vendored(G, resolution=1.0), _nx_partition(G, resolution=1.0)
    )


def test_empty_and_single_node() -> None:
    empty = nx.Graph()
    assert _louvain_vendored(empty, resolution=1.0) == _nx_partition(empty, 1.0)
    lone = nx.Graph()
    lone.add_node("x")
    assert _louvain_vendored(lone, resolution=1.0) == _nx_partition(lone, 1.0)


def test_wired_into_partition(monkeypatch: pytest.MonkeyPatch) -> None:
    """cluster() must agree with the networkx fallback it replaced."""
    import graphify.cluster as C

    G = _two_cliques_with_bridge()
    monkeypatch.setattr(C, "_native_leiden", lambda *a, **k: None)
    monkeypatch.setitem(__import__("sys").modules, "graspologic.partition", None)
    got = C.cluster(G)
    # Reference: the old fallback path, called directly.
    expected = nx.community.louvain_communities(
        G, seed=42, threshold=1e-4, resolution=1.0, max_level=10
    )
    assert sorted(len(v) for v in got.values()) == sorted(len(v) for v in expected)
