"""Binary snapshot sidecar for graph.json — prototype for Track B.

Two sidecars live beside graph.json:

    graph.json.gfy-struct.pkl   the built networkx graph (structure + attrs)
    graph.json.gfy-tri.pkl      the trigram index ({ids, postings})

Both are keyed on the source file's (mtime_ns, size, sha256) plus a format
version. A miss, a stale key, a truncated file or any unpickle failure falls
back to the current JSON path silently, so the sidecar can only ever cost a
rebuild, never a wrong answer.

Enabled with GRAPHIFY_SNAPSHOT=1. GRAPHIFY_SNAPSHOT_VERIFY=0 skips the sha256
check and trusts (mtime_ns, size) — measure before choosing.
"""
from __future__ import annotations

import hashlib
import os
import pickle
import tempfile
from pathlib import Path

VERSION = 1

STRUCT_SUFFIX = ".gfy-{shape}-struct.pkl"
TRIGRAM_SUFFIX = ".gfy-{shape}-tri.pkl"
SEARCH_SUFFIX = ".gfy-search-{mode}.pkl"

# Resolved path -> (mtime_ns, size, sha256). The stat is re-read every time, so a
# rewritten graph.json is still noticed; only the re-hash of unchanged bytes is
# skipped. Without this, loading a graph plus its trigram sidecar hashed the
# whole file twice in one process (~250 ms each on the 182 MB benchmark graph).
_SHA_CACHE: dict[str, tuple[int, int, str]] = {}


def enabled() -> bool:
    return os.environ.get("GRAPHIFY_SNAPSHOT", "").strip().lower() in ("1", "true", "yes", "on")


def verify_enabled() -> bool:
    return os.environ.get("GRAPHIFY_SNAPSHOT_VERIFY", "1").strip().lower() not in ("0", "false", "no", "off")


def struct_path(graph_path, shape: str = "serve") -> Path:
    p = Path(graph_path)
    return p.with_name(p.name + STRUCT_SUFFIX.format(shape=shape))


def trigram_path(graph_path, shape: str = "serve") -> Path:
    p = Path(graph_path)
    return p.with_name(p.name + TRIGRAM_SUFFIX.format(shape=shape))


def search_path(graph_path, mode: str) -> Path:
    """The persisted sorted shortest-path graph for one direction mode."""
    p = Path(graph_path)
    return p.with_name(p.name + SEARCH_SUFFIX.format(mode=mode))


TRAVERSAL_SUFFIX = ".gfy-{tag}-traversal.pkl"


def traversal_path(graph_path, tag: str) -> Path:
    """The persisted degrees + integer adjacency for one graph shape."""
    p = Path(graph_path)
    return p.with_name(p.name + TRAVERSAL_SUFFIX.format(tag=tag))


def _sha256(path: Path) -> str:
    """The file's sha256, via `hashlib.file_digest` (Python 3.11+).

    The chunked read/update loop this replaced cost 172 ms of CPU per cold
    process on the 174 MB benchmark graph; `file_digest` hashes the same bytes
    into the same digest in 109-125 ms because it streams into the hash object
    directly instead of allocating a bytes object per chunk.
    """
    with path.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def _shared_sha256(path: Path, st) -> str:
    key = str(path)
    hit = _SHA_CACHE.get(key)
    if hit is not None and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
        return hit[2]
    digest = _sha256(path)
    _SHA_CACHE[key] = (st.st_mtime_ns, st.st_size, digest)
    return digest


def file_key(graph_path) -> dict:
    """The identity a sidecar is valid for. Raises OSError if the file is gone."""
    p = Path(graph_path)
    st = p.stat()
    key = {"mtime_ns": st.st_mtime_ns, "size": st.st_size, "v": VERSION}
    if verify_enabled():
        key["sha256"] = _shared_sha256(p, st)
    return key


def _atomic_write_bytes(dest: Path, data: bytes) -> None:
    """Per-process temp file then rename, so a reader never sees a half write."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(dest.parent), suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        tmp.replace(dest)
    except Exception:
        try:
            tmp.unlink()
        except Exception:
            pass
        raise


def _atomic_pickle(dest: Path, blob) -> None:
    _atomic_write_bytes(dest, pickle.dumps(blob, protocol=5))


def _read(dest: Path):
    try:
        with dest.open("rb") as fh:
            return pickle.load(fh)
    except Exception:
        return None


def _valid(blob, key: dict) -> bool:
    return isinstance(blob, dict) and blob.get("key") == key


def load_graph(graph_path, shape: str = "serve"):
    """The pickled networkx graph for this exact file, or None."""
    if not enabled():
        return None
    try:
        key = file_key(graph_path)
        blob = _read(struct_path(graph_path, shape))
        if not _valid(blob, key):
            return None
        G = blob.get("G")
        if G is None:
            return None
        # Never carry these across generations: the overlay is a separate
        # sidecar that can change without graph.json, and the path is per-machine.
        G.graph.pop("_learning_overlay", None)
        G.graph.pop("_graph_path", None)
        G.graph.pop("_trigram_index", None)
        return G
    except Exception:
        return None


# `G.graph` entries a sidecar may carry. Everything a file's own `graph` payload
# holds (no leading underscore) is durable by definition; of OUR markers only the
# ones a reader needs are. The rest -- absolute paths, per-machine caches, the
# learning overlay, the trigram index -- must never be persisted: they either leak
# a path into a committed file (#1789) or go stale without the graph changing.
_DURABLE_GRAPH_MARKERS = frozenset({
    "_load_shape",        # which loader built this graph (serve._path_search_graph)
    "_logical_directed",  # the file's own direction flag (serve reporting)
    "_built_at_commit",   # build provenance (#3354)
    "_legacy_ids",        # pre-#1504 id note, popped by load.load_graph
})


def _durable_graph_dict(graph: dict) -> dict:
    """The subset of `G.graph` a sidecar is allowed to replay.

    An allowlist rather than a denylist of the three keys known today: a new cache
    or path stashed on `G.graph` later cannot silently become persistent state.
    Keys from the graph file itself carry no leading underscore and always pass.
    """
    return {
        key: value
        for key, value in graph.items()
        if not (isinstance(key, str) and key.startswith("_")) or key in _DURABLE_GRAPH_MARKERS
    }


def store_graph(graph_path, G, shape: str = "serve") -> None:
    if not enabled():
        return
    try:
        key = file_key(graph_path)
        # Pickle G in place rather than G.copy(): networkx's copy() re-adds edges
        # in G.edges() order, which reorders equally-ranked neighbours inside one
        # adjacency list. `explain` keeps tie breaks in adjacency order, so the
        # copy silently changed which of two same-file references printed first.
        # `G.graph` is swapped for its durable subset for the duration of the dump
        # and restored afterwards, so the live graph is untouched.
        saved = G.graph
        G.graph = _durable_graph_dict(saved)
        try:
            blob = pickle.dumps({"key": key, "G": G}, protocol=5)
        finally:
            G.graph = saved
        _atomic_write_bytes(struct_path(graph_path, shape), blob)
    except Exception:
        pass


def load_trigram(graph_path, shape: str = "serve"):
    if not enabled():
        return None
    try:
        key = file_key(graph_path)
        blob = _read(trigram_path(graph_path, shape))
        if not _valid(blob, key):
            return None
        out = {"ids": blob["ids"], "postings": blob["postings"], "set_cache": {}}
        if blob.get("fields") is not None:
            out["fields"] = blob["fields"]
        return out
    except Exception:
        return None


def store_trigram(graph_path, idx: dict, shape: str = "serve", fields=None) -> None:
    if not enabled():
        return
    try:
        key = file_key(graph_path)
        _atomic_pickle(
            trigram_path(graph_path, shape),
            {"key": key, "ids": idx["ids"], "postings": idx["postings"], "fields": fields},
        )
    except Exception:
        pass


def load_search_graph(graph_path, mode: str):
    """The persisted sorted shortest-path graph, or None.

    `mode` is "directed" or "undirected". The graph is a pure function of the
    nodes and links in graph.json (see serve._path_search_graph), so it shares
    the same (mtime_ns, size, sha256) key as the structure sidecars: a rebuilt
    graph.json invalidates it exactly like the graph itself.

    The payload is `(ids, offs, buf, directed)`: the sorted node ids and the
    same adjacency as an int32 offset table plus one int32 neighbour buffer.
    It used to be a pickled `networkx.DiGraph`, which cost 0.25-0.4 s of CPU to
    unpickle on the 556k-link graph — 556k adjacency dict entries, each a fresh
    object — for a search that only ever reads neighbour positions.
    """
    if not enabled():
        return None
    try:
        key = file_key(graph_path)
        blob = _read(search_path(graph_path, mode))
        if not _valid(blob, key) or blob.get("v") != SEARCH_VERSION:
            return None
        ids, offs, buf = blob["ids"], blob["offs"], blob["buf"]
        if len(offs) != len(ids) + 1:
            return None
        directed = bool(blob["directed"])
        if directed != (mode == "directed"):
            return None
        return ids, offs, buf, directed
    except Exception:
        return None


def store_search_graph(graph_path, mode: str, ids, offs, buf, directed: bool) -> None:
    if not enabled():
        return
    try:
        key = file_key(graph_path)
        _atomic_pickle(
            search_path(graph_path, mode),
            {"key": key, "v": SEARCH_VERSION, "ids": ids, "offs": offs,
             "buf": buf, "directed": bool(directed)},
        )
    except Exception:
        pass


# Bump when the persisted search-index payload changes; the mode is in the
# filename, so an entry for the other direction is never read.
SEARCH_VERSION = 2


# The persisted traversal state. Bump when the payload shape changes; the shape
# tag is in the filename, so an entry for another shape is never read.
TRAVERSAL_VERSION = 1


def load_traversal(graph_path, tag: str):
    """`(ids, adj, deg_list, hub_threshold)` for this file and shape tag, or None.

    Degrees and the integer adjacency are a pure function of the nodes and links
    of graph.json plus the load shape (an undirected fold has different degrees
    than the arcs it came from), so the same (mtime_ns, size, sha256) key applies
    and `tag` selects the shape. serve rebuilds and re-stores on any miss.
    """
    if not enabled():
        return None
    try:
        key = file_key(graph_path)
        blob = _read(traversal_path(graph_path, tag))
        if not _valid(blob, key) or blob.get("v") != TRAVERSAL_VERSION:
            return None
        return blob["ids"], blob["adj"], blob["deg_list"], blob["hub_threshold"]
    except Exception:
        return None


def store_traversal(graph_path, tag: str, ids, adj, deg_list, hub_threshold) -> None:
    if not enabled():
        return
    try:
        key = file_key(graph_path)
        _atomic_pickle(
            traversal_path(graph_path, tag),
            {
                "key": key,
                "v": TRAVERSAL_VERSION,
                "ids": ids,
                "adj": adj,
                "deg_list": deg_list,
                "hub_threshold": hub_threshold,
            },
        )
    except Exception:
        pass
