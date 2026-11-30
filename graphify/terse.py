"""Terse, grep-shaped projections over graph.json.

Each command answers one narrow question and prints at most a few lines:
``path:line  kind  name`` for definitions, one call site per line for
``callers``/``callees``, one path per line for ``importers``/``tests``, and
``line  kind  name`` for a single-file ``outline``.  Nothing here traverses a
neighbourhood, calls an LLM, or touches the network; every answer is a
projection of ``nodes`` and ``links`` already in graph.json.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

EXIT_AMBIGUOUS = 3
EXIT_NOT_FOUND = 4
DEFAULT_CAP = 20

_IMPORT_RELATIONS = frozenset({"imports", "imports_from", "re_exports"})
_CALL_RELATIONS = frozenset({"calls", "indirect_call"})


@dataclass(frozen=True)
class TerseResult:
    """Lines to print plus the exit code that carries the verdict."""

    lines: tuple[str, ...]
    exit_code: int = 0


class _Index:
    """Plain dict lookups over the node-link JSON, links kept in order."""

    def __init__(self, data: dict):
        nodes = data.get("nodes") or []
        links = data.get("links")
        if links is None:
            links = data.get("edges") or []
        self.nodes: dict[str, dict] = {n["id"]: n for n in nodes if "id" in n}
        self.links: list[dict] = [ln for ln in links if isinstance(ln, dict)]
        self.method_parent: dict[str, str] = {}
        self.methods: dict[str, list[str]] = {}
        for ln in self.links:
            if ln.get("relation") != "method":
                continue
            src, tgt = ln.get("source"), ln.get("target")
            if src in self.nodes and tgt in self.nodes:
                self.method_parent[tgt] = src
                self.methods.setdefault(src, []).append(tgt)
        self.incoming: dict[str, list[dict]] = {}
        self.outgoing: dict[str, list[dict]] = {}
        for ln in self.links:
            self.incoming.setdefault(ln.get("target"), []).append(ln)
            self.outgoing.setdefault(ln.get("source"), []).append(ln)

    def label(self, nid: str) -> str:
        node = self.nodes.get(nid) or {}
        return str(node.get("label") or nid or "")

    def display(self, nid: str) -> str:
        """Method names qualified by their class (``Client.send()``)."""
        label = self.label(nid)
        parent = self.method_parent.get(nid)
        if parent:
            label = f"{self.label(parent)}.{label.lstrip('.')}"
        return label

    def children(self, nid: str) -> list[str]:
        """Method children of a class, so a class query also sees its methods."""
        return list(self.methods.get(nid, ()))


@dataclass(frozen=True)
class _Resolved:
    ids: tuple[str, ...]
    tier: str  # exact | case | fuzzy | none


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _bare(label: str) -> str:
    """``.send()`` -> ``send`` so a bare name finds a method label."""
    label = label.strip()
    if label.endswith("()"):
        label = label[:-2]
    return label.lstrip(".")


def _line_no(node: dict) -> str:
    loc = node.get("source_location")
    if loc is None:
        return ""
    text = str(loc).strip()
    if text[:1] in ("L", "l"):
        text = text[1:]
    return text if text.isdigit() else ""


def _kind(node: dict) -> str:
    label = str(node.get("label") or "")
    if node.get("_callable_class") or node.get("node_kind") == "class":
        return "class"
    type_path = str((node.get("metadata") or {}).get("type_path") or "")
    if label.startswith(".") or ("." in type_path and not type_path.startswith(".")):
        return "method"
    return "function"


def _is_symbol(node: dict) -> bool:
    if node.get("file_type") not in (None, "code"):
        return False
    label = str(node.get("label") or "")
    if not label or label.endswith((".py", ".md", ".json", ".toml", ".txt")):
        return False
    if node.get("_callable") or node.get("_callable_class"):
        return True
    return label.endswith("()")


def _resolves_to_file(node: dict) -> bool:
    path = str(node.get("source_file") or "")
    label = str(node.get("label") or "")
    return bool(path) and (
        label == Path(path).name or label == path or label.endswith((".py", ".md", ".json"))
    )


def _resolve(index: _Index, name: str, *, symbols_only: bool = True) -> _Resolved:
    """Exact case-sensitive label first, then case-folded, then substring.

    The tier order is load-bearing: case-folding ``Request`` to ``request``
    merged unrelated node families in the R3 prototype.
    """
    name = name.strip()
    if not name:
        return _Resolved((), "none")

    def pool() -> list[dict]:
        return list(index.nodes.values()) if not symbols_only else [
            n for n in index.nodes.values() if _is_symbol(n)
        ]

    nodes = pool()
    path_part, sep, symbol = name.rpartition(":")
    if sep and path_part and symbol and not symbol.isdigit():
        wanted = path_part.replace("\\", "/")
        in_file = {
            nid for nid, n in index.nodes.items()
            if (f := str(n.get("source_file") or "")) == wanted or f.endswith("/" + wanted)
        }
        inner = _resolve(index, symbol, symbols_only=symbols_only)
        hits = tuple(i for i in inner.ids if i in in_file)
        return _Resolved(hits, inner.tier if hits else "none")
    if "." in name and not name.endswith((".py", ".md")):
        qualifier, member = name.rsplit(".", 1)
        parents = [
            n for n in nodes
            if _bare(str(n.get("label") or "")) == qualifier
            or str(n.get("label") or "") == qualifier
        ]
        hits: list[str] = []
        for parent in parents:
            for child in index.children(parent["id"]):
                if _bare(index.label(child)) == member:
                    hits.append(child)
        if hits:
            return _Resolved(tuple(dict.fromkeys(hits)), "exact")

    exact = [
        str(n["id"]) for n in nodes
        if str(n.get("label") or "") == name or _bare(str(n.get("label") or "")) == name
    ]
    if exact:
        return _Resolved(tuple(dict.fromkeys(exact)), "exact")

    folded = [
        str(n["id"]) for n in nodes
        if _bare(str(n.get("label") or "")).casefold() == name.casefold()
        or str(n.get("norm_label") or "").casefold() == name.casefold()
    ]
    if folded:
        return _Resolved(tuple(dict.fromkeys(folded)), "case")

    if len(name) < 2:
        return _Resolved((), "none")
    needle = name.casefold()
    fuzzy = [
        str(n["id"]) for n in nodes
        if needle in _bare(str(n.get("label") or "")).casefold()
        or needle in str(n.get("norm_label") or "").casefold()
    ]
    return _Resolved(tuple(dict.fromkeys(fuzzy)), "fuzzy") if fuzzy else _Resolved((), "none")


def _cap(lines: list[str], cap: int, show_all: bool) -> tuple[str, ...]:
    if show_all or cap <= 0 or len(lines) <= cap:
        return tuple(lines)
    return (*lines[:cap], f"... {len(lines) - cap} more (--all)")


def _fmt_node(index: _Index, nid: str) -> str:
    node = index.nodes[nid]
    path = str(node.get("source_file") or "")
    line = _line_no(node)
    location = f"{path}:{line}" if path and line else (path or "?")
    return f"{location}  {_kind(node)}  {index.display(nid)}"


def _ambiguous(index: _Index, name: str, resolved: _Resolved) -> TerseResult | None:
    """Several distinct definitions: list them instead of merging their edges."""
    if len(resolved.ids) < 2 or resolved.tier == "fuzzy":
        return None
    lines = sorted(dict.fromkeys(_fmt_node(index, n) for n in resolved.ids), key=_sort_key)
    if len(lines) < 2:
        return None
    member = _bare(name.rpartition(":")[2].rpartition(".")[2])
    head = f"ambiguous '{name}': {len(lines)} definitions; pick one as Class.{member} or FILE:{member}"
    return TerseResult((head, *_cap(lines, 8, False)), EXIT_AMBIGUOUS)


def _no_match(name: str, tried: str) -> TerseResult:
    return TerseResult((f"no match: {name} (try: {tried})",), EXIT_NOT_FOUND)


def def_cmd(data: dict, name: str, *, cap: int = DEFAULT_CAP, show_all: bool = False) -> TerseResult:
    index = _Index(data)
    resolved = _resolve(index, name)
    if not resolved.ids:
        return _no_match(name, f"rg -n '{name}'")
    if resolved.tier == "fuzzy" and len(resolved.ids) > 8:
        names = ", ".join(_truncate(index.display(n), 28) for n in resolved.ids[:6])
        return TerseResult(
            (f"ambiguous '{name}': {len(resolved.ids)} symbols ({names}, ...); refine the name",),
            EXIT_AMBIGUOUS,
        )
    lines: list[str] = []
    for nid in resolved.ids:
        line = _fmt_node(index, nid)
        if resolved.tier == "fuzzy":
            line = "~" + line
        lines.append(line)
    lines = sorted(dict.fromkeys(lines), key=_sort_key)
    return TerseResult(_cap(lines, cap, show_all))


def _sort_key(line: str) -> tuple[str, int]:
    location = line.lstrip("~").split("  ", 1)[0]
    path, _, number = location.rpartition(":")
    try:
        return path, int(number)
    except ValueError:
        return location, 0


def _site(index: _Index, link: dict, fallback: str) -> str:
    path = str(link.get("source_file") or "")
    if not path:
        node = index.nodes.get(fallback) or {}
        path = str(node.get("source_file") or "")
    loc = str(link.get("source_location") or "")
    if loc[:1] in ("L", "l"):
        loc = loc[1:]
    if path and loc.isdigit():
        return f"{path}:{loc}"
    return path or "?"


def _inferred(link: dict) -> bool:
    return link.get("confidence") == "INFERRED" or link.get("relation") == "indirect_call"


def _more_sites(
    index: _Index, root: Path, member: str, confirmed: dict[str, str]
) -> list[tuple[str, str]]:
    """Every textual call of ``member`` inside a caller the graph already confirmed.

    The graph keeps one call edge per caller/callee pair, at the first call's
    line, so a function that calls the target twice shows one site. Only lines
    whose nearest enclosing symbol is a confirmed caller are added, so a
    same-named call elsewhere in the file never becomes a caller.
    """
    if not member:
        return []
    pattern = re.compile(rf"(?<![\w]){re.escape(member)}\s*\(")
    starts: dict[str, list[tuple[int, str]]] = {}
    for nid, node in index.nodes.items():
        path, line = str(node.get("source_file") or ""), _line_no(node)
        if path and line and _is_symbol(node):
            starts.setdefault(path, []).append((int(line), nid))
    files = {str(index.nodes[s].get("source_file") or "") for s in confirmed if s in index.nodes}
    out: list[tuple[str, str]] = []
    for path in sorted(f for f in files if f):
        try:
            text = (root / path).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        symbols = sorted(starts.get(path, ()))
        spans = [
            (start, _py_end(text, start) if path.endswith(".py") else _next_start(symbols, start, len(text)), nid)
            for start, nid in symbols if nid in confirmed
        ]
        for number, line in enumerate(text, 1):
            stripped = line.lstrip()
            if stripped.startswith(("#", "def ", "async def ")) or not pattern.search(line):
                continue
            inside = [(start, nid) for start, end, nid in spans if start <= number <= end]
            if inside:
                nid = max(inside)[1]
                out.append((f"{path}:{number}", confirmed[nid] + index.display(nid)))
    return out


def _py_end(text: list[str], start: int) -> int:
    """Last line of the Python block whose header is on line ``start`` (1-based)."""
    if not 0 < start <= len(text):
        return start
    header = text[start - 1]
    indent = len(header) - len(header.lstrip())
    end = start
    for number in range(start + 1, len(text) + 1):
        line = text[number - 1]
        if not line.strip():
            continue
        if len(line) - len(line.lstrip()) <= indent and not line.lstrip().startswith((")", "]", "}")):
            break
        end = number
    return end


def _next_start(symbols: list[tuple[int, str]], start: int, last: int) -> int:
    later = [s for s, _ in symbols if s > start]
    return (min(later) - 1) if later else last


def _direct_callers(
    index: _Index, targets: set[str], member: str, root: Path | None
) -> list[tuple[str, str, str]]:
    """(location, marked caller, caller id) for each call edge into ``targets``."""
    seen: set[tuple[str, str, str]] = set()
    rows: list[tuple[str, str, str]] = []
    confirmed: dict[str, str] = {}
    for target in targets:
        for link in index.incoming.get(target, ()):
            if link.get("relation") not in _CALL_RELATIONS:
                continue
            src = str(link.get("source") or "")
            if not src or src in targets:
                continue
            location = _site(index, link, src)
            caller = index.display(src) if src in index.nodes else src
            key = (location, caller, str(link.get("relation")))
            if key in seen:
                continue
            seen.add(key)
            mark = "" if not _inferred(link) else "~"
            rows.append((location, mark + caller, src))
            confirmed.setdefault(src, mark)
    if rows and root is not None:
        have = {location for location, _, _ in rows}
        by_label = {mark + index.display(nid): nid for nid, mark in confirmed.items()}
        rows.extend(
            (loc, label, by_label.get(label, ""))
            for loc, label in _more_sites(index, root, member, confirmed)
            if loc not in have
        )
    rows.sort(key=lambda r: (_is_test_file(r[0]), _sort_key(r[0])))
    return rows


_JS_FAMILY = frozenset({".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts"})
_COMMENT_START = ("#", "//", "/*", "*", "--")
_TEXT_CAP = 8


def _family(path: str) -> str:
    suffix = Path(path).suffix.lower()
    return ".js" if suffix in _JS_FAMILY else suffix


def _grep(root: Path, pattern: str, files: set[str], suffixes: set[str] = frozenset()) -> list[tuple[str, int, str]]:
    """(path, line, text) for each line of ``files`` matching ``pattern``.

    Uses rg when it is on PATH, since a large repo has thousands of files;
    otherwise reads the files itself.
    """
    rg = shutil.which("rg")
    hits: list[tuple[str, int, str]] = []
    if rg:
        try:
            proc = subprocess.run(
                [rg, "-n", "--no-heading", "--no-messages", "--color=never",
                 *(f"--glob=*{x}" for x in sorted(suffixes)), "-e", pattern, "."],
                cwd=root, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            proc = None
        if proc is not None and proc.returncode in (0, 1):
            for row in proc.stdout.splitlines():
                path, _, rest = row.partition(":")
                number, _, text = rest.partition(":")
                path = path.replace("\\", "/").removeprefix("./")
                if path in files and number.isdigit():
                    hits.append((path, int(number), text))
            return hits
    compiled = re.compile(pattern)
    for path in sorted(files):
        try:
            text = (root / path).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        hits.extend((path, n, line) for n, line in enumerate(text, 1) if compiled.search(line))
    return hits


def _text_calls(
    index: _Index, root: Path | None, names: set[str], listed: set[str]
) -> list[tuple[str, str]] | None:
    """Call-shaped text matches of ``names`` that the graph output does not list.

    This is the ``rg -n 'NAME('`` check an agent would run to confirm the
    graph missed nothing: dynamic calls, callbacks, or a same-named function.
    Only files of the defining language are scanned; definition and comment
    lines, and calls the graph resolves to another same-named function, are
    skipped. Returns ``None`` when no scan ran.
    """
    names = {n for n in names if re.fullmatch(r"[A-Za-z_]\w*", n or "")}
    if not names or root is None:
        return None
    families: dict[str, set[str]] = {}
    defs: set[tuple[str, int]] = set()
    files: set[str] = set()
    sites: set[str] = set()
    for node in index.nodes.values():
        path = str(node.get("source_file") or "").replace("\\", "/")
        if not path:
            continue
        files.add(path)
        name = _bare(str(node.get("label") or ""))
        if name in names:
            families.setdefault(name, set()).add(_family(path))
            for link in index.incoming.get(node.get("id"), ()):
                if link.get("relation") in _CALL_RELATIONS:
                    sites.add(_site(index, link, str(link.get("source") or "")))
            line = _line_no(node)
            if line:
                defs.add((path, int(line)))
    alternation = "|".join(sorted(re.escape(n) for n in names))
    wanted = set().union(*families.values()) if families else set()
    suffixes = {Path(path).suffix.lower() for path in files if _family(path) in wanted} - {""}
    hits = _grep(root, rf"\b(?:{alternation})\s*\(", files, suffixes)
    call = re.compile(rf"(?<![\w$])({alternation})\s*\(")
    out: list[tuple[str, str]] = []
    for path, number, text in hits:
        location = f"{path}:{number}"
        stripped = text.lstrip()
        if location in listed or location in sites or (path, number) in defs or stripped.startswith(_COMMENT_START):
            continue
        found = [m.group(1) for m in call.finditer(text)]
        found = [n for n in found if _family(path) in families.get(n, {_family(path)})]
        if found:
            out.append((location, found[0]))
    out.sort(key=lambda r: (_is_test_file(r[0]), _sort_key(r[0])))
    return out


def _text_lines(extra: list[tuple[str, str]] | None, names: str) -> list[str]:
    """Footer for the text cross-check: agreement, or the unlisted matches.

    Test files are counted, not listed, since tree output does not expand them.
    """
    if extra is None:
        return []
    tests = sum(_is_test_file(loc) for loc, _ in extra)
    extra = [(loc, name) for loc, name in extra if not _is_test_file(loc)]
    note = f" ({tests} more in test files)" if tests else ""
    if not extra:
        return [f"# rg agrees: no other {names} outside tests{note}, so no grep is needed"]
    lines = [f"{loc}  text  {name}(" for loc, name in extra[:_TEXT_CAP]]
    more = f", {len(extra) - _TEXT_CAP} not shown" if len(extra) > _TEXT_CAP else ""
    return [
        f"# rg finds {len(extra)} call(s) outside tests with no graph edge{more}{note}: "
        "a dynamic call, a callback, or a same-named function; read the line to decide",
        *lines,
    ]


def _caller_tree(
    index: _Index, targets: set[str], member: str, root: Path | None, depth: int,
    names: set[str] | None = None,
) -> list[str]:
    """Callers, then their callers, indented one level per hop.

    Each caller is expanded once; test functions are leaves, since every
    test eventually reaches the CLI entry point and would swamp the tree.
    """
    lines: list[str] = []
    expanded: set[str] = set(targets)

    def walk(ids: set[str], name: str, level: int) -> None:
        if names is not None:
            names.add(name)
        rows = _direct_callers(index, ids, name, root)
        tests: dict[str, list[str]] = {}
        for location, _, _ in rows:
            if level and _is_test_file(location):
                path, _, number = location.rpartition(":")
                tests.setdefault(path or location, []).append(number)
        for location, caller, src in rows:
            if level and _is_test_file(location):
                continue
            again = src in expanded
            note = "  (above)" if again and level else ""
            lines.append(f"{'  ' * level}{location}  calls  {caller}{note}")
            if again or not src or level + 1 >= depth or _is_test_file(location):
                continue
            expanded.add(src)
            walk({src}, _bare(index.label(src)), level + 1)
        for path, numbers in tests.items():
            lines.append(f"{'  ' * level}{path}:{','.join(numbers)}  {len(numbers)} test caller(s)")

    walk(targets, member, 0)
    return lines


def callers_cmd(
    data: dict,
    name: str,
    *,
    files_only: bool = False,
    cap: int = DEFAULT_CAP,
    show_all: bool = False,
    root: Path | None = None,
    depth: int = 1,
) -> TerseResult:
    index = _Index(data)
    resolved = _resolve(index, name)
    member = _bare(name.rpartition(":")[2].rpartition(".")[2])
    if not resolved.ids:
        return _no_match(name, f"rg -n '{member}\\('")
    if (refusal := _ambiguous(index, name, resolved)) is not None:
        return refusal
    targets = set(resolved.ids)
    if depth > 1 and not files_only:
        walked: set[str] = set()
        lines = _caller_tree(index, targets, member, root, depth, walked)
        if not lines:
            return TerseResult((f"no call edges for {name} in graph (try: rg -n '{member}\\(')",), EXIT_NOT_FOUND)
        listed = {loc for line in lines for loc in _locations(line)}
        extra = _text_calls(index, root, walked, listed)
        trailer = f"# {depth} hops of graph call edges, indented per hop; tests are not expanded"
        return TerseResult((*_cap(lines, max(cap, 40), show_all), trailer, *_text_lines(extra, "call of these names")))
    rows = _direct_callers(index, targets, member, root)
    if not rows:
        return TerseResult((f"no call edges for {name} in graph (try: rg -n '{member}\\(')",), EXIT_NOT_FOUND)
    if files_only:
        paths = sorted(dict.fromkeys(location.rpartition(":")[0] or location for location, _, _ in rows))
        return TerseResult(_cap(paths, cap, show_all))
    lines = [f"{loc}  calls  {caller}" for loc, caller, _ in rows]
    extra = _text_calls(index, root, {member}, {loc for loc, _, _ in rows})
    if extra is None:
        tail = (f"# graph call edges; for dynamic calls also: rg -n '{member}\\('",)
    else:
        tail = ("# graph call edges", *_text_lines(extra, f"{member}( call"))
    return TerseResult((*_cap(lines, cap, show_all), *tail))


def _locations(line: str) -> list[str]:
    """The ``path:line`` of an output row; a folded test row gives one per line number."""
    location = line.lstrip(" ~").split("  ", 1)[0]
    path, _, numbers = location.rpartition(":")
    return [f"{path}:{n}" for n in numbers.split(",")] if path else [location]


def chain_cmd(data: dict, source: str, target: str) -> TerseResult:
    """Shortest caller -> callee path along call edges, one hop per line, then both ends' definitions.

    A name with several definitions does not stop the search: the path picks the definition, trying
    definitions outside test files first, and the trailer says which one it started from.
    """
    index = _Index(data)
    ends: list[list[str]] = []
    for name in (source, target):
        resolved = _resolve(index, name)
        if not resolved.ids or resolved.tier == "fuzzy":
            return _no_match(name, f"graphify def {name}")
        ends.append(list(resolved.ids))
    starts, goals = ends
    in_code = [s for s in starts if not _is_test_file(str(index.nodes[s].get("source_file") or ""))]
    found, back = "", {}
    for pool in dict.fromkeys((tuple(in_code), tuple(starts))):
        if pool:
            found, back = _shortest(index, pool, set(goals))
        if found:
            break
    if not found:
        return TerseResult(
            (f"no call path from {source} to {target} in graph (try: graphify callers {target} --depth 3)",),
            EXIT_NOT_FOUND,
        )
    hops: list[str] = []
    node = found
    while node in back:
        parent, link = back[node]
        hops.append(f"{_site(index, link, parent)}  {index.display(parent)} -> {index.display(node)}")
        node = parent
    trailer = ["# ends:", _fmt_node(index, node), _fmt_node(index, found)]
    for name, ids in ((source, starts), (target, goals)):
        others = len({_fmt_node(index, i) for i in ids}) - 1
        if others > 0:
            member = _bare(name.rpartition(":")[2].rpartition(".")[2])
            trailer.append(f"# {name} has {others} other definition(s); the path picked the one above (FILE:{member} for another)")
    return TerseResult((*reversed(hops), *trailer))


def _shortest(index: _Index, starts: tuple[str, ...], goals: set[str]) -> tuple[str, dict[str, tuple[str, dict]]]:
    """Breadth-first search along call edges from every start at once; returns the first goal reached."""
    frontier = list(starts)
    back: dict[str, tuple[str, dict]] = {}
    seen = set(starts)
    while frontier:
        nxt: list[str] = []
        for nid in frontier:
            for kid in [nid, *index.children(nid)]:
                for link in index.outgoing.get(kid, ()):
                    if link.get("relation") not in _CALL_RELATIONS:
                        continue
                    tgt = str(link.get("target") or "")
                    if not tgt or tgt in seen:
                        continue
                    seen.add(tgt)
                    back[tgt] = (nid, link)
                    if tgt in goals:
                        return tgt, back
                    nxt.append(tgt)
        frontier = nxt
    return "", back


def callees_cmd(
    data: dict,
    name: str,
    *,
    cap: int = DEFAULT_CAP,
    show_all: bool = False,
) -> TerseResult:
    index = _Index(data)
    resolved = _resolve(index, name)
    if not resolved.ids:
        return _no_match(name, f"rg -n 'def {name}'")
    if (refusal := _ambiguous(index, name, resolved)) is not None:
        return refusal
    roots: list[str] = list(resolved.ids)
    for nid in resolved.ids:
        roots.extend(index.children(nid))
    seen: set[tuple[str, str, str]] = set()
    rows: list[tuple[str, str]] = []
    for root in dict.fromkeys(roots):
        for link in index.outgoing.get(root, ()):
            if link.get("relation") not in _CALL_RELATIONS:
                continue
            tgt = str(link.get("target") or "")
            if not tgt or tgt == root:
                continue
            location = _site(index, link, root)
            target = index.display(tgt) if tgt in index.nodes else tgt
            key = (location, target, str(link.get("relation")))
            if key in seen:
                continue
            seen.add(key)
            rows.append((location, ("" if not _inferred(link) else "~") + target))
    if not rows:
        return TerseResult((f"no call edges from {name} in graph (try: rg -n 'def {name}')",), EXIT_NOT_FOUND)
    rows.sort(key=lambda r: _sort_key(r[0]))
    lines = [f"{loc}  calls  {target}" for loc, target in rows]
    return TerseResult(_cap(lines, cap, show_all))


def _resolve_file(index: _Index, wanted: str) -> tuple[list[str], str]:
    """Return (matching source_file paths, refusal)."""
    wanted = wanted.replace("\\", "/").strip()
    files = sorted({
        str(n.get("source_file")) for n in index.nodes.values() if n.get("source_file")
    })
    for matches in (
        [f for f in files if f == wanted],
        [f for f in files if f.endswith("/" + wanted)],
        [f for f in files if f.rsplit("/", 1)[-1] == wanted.rsplit("/", 1)[-1]],
    ):
        if len(matches) > 1:
            names = ", ".join(matches[:6])
            return [], f"ambiguous file '{wanted}': {len(matches)} candidates ({names}); use a longer path"
        if matches:
            return matches, ""
    return [], ""


def outline_cmd(data: dict, file: str) -> TerseResult:
    index = _Index(data)
    files, refusal = _resolve_file(index, file)
    if refusal:
        return TerseResult((refusal,), EXIT_AMBIGUOUS)
    if not files:
        return TerseResult((f"no file in graph: {file} (try: rg --files | rg '{file}')",), EXIT_NOT_FOUND)
    path = files[0]
    rows: list[tuple[int, str]] = []
    for node in index.nodes.values():
        if str(node.get("source_file") or "") != path or not _is_symbol(node):
            continue
        line = _line_no(node)
        if line:
            rows.append((int(line), f"{line}  {_kind(node)}  {_bare_label_for_outline(node)}"))
    if not rows:
        return TerseResult((f"no symbols in {path}",), EXIT_NOT_FOUND)
    rows.sort(key=lambda r: r[0])
    lines = list(dict.fromkeys(text for _, text in rows))
    # A file outline is already bounded by file size; truncating it is worse
    # than printing it, so there is deliberately no cap here.
    return TerseResult(tuple(lines))


def _bare_label_for_outline(node: dict) -> str:
    return str(node.get("label") or "")


def _resolve_module_files(index: _Index, target: str) -> list[str]:
    files = sorted({
        str(n.get("source_file")) for n in index.nodes.values() if n.get("source_file")
    })
    wanted = target.replace("\\", "/").strip()
    exact = [f for f in files if f == wanted]
    if exact:
        return exact
    suffix = [f for f in files if f.endswith("/" + wanted)]
    if suffix:
        return suffix
    base = wanted.rsplit("/", 1)[-1]
    by_base = [f for f in files if f.rsplit("/", 1)[-1] == base]
    if by_base:
        return by_base
    dotted = target.replace(".", "/").strip("/")
    module = [f for f in files if f == f"{dotted}.py" or f.endswith(f"/{dotted}.py")
              or f == f"{dotted}/__init__.py" or f.endswith(f"/{dotted}/__init__.py")]
    return module


def importers_cmd(
    data: dict,
    target: str,
    *,
    cap: int = DEFAULT_CAP,
    show_all: bool = False,
) -> TerseResult:
    index = _Index(data)
    files = _resolve_module_files(index, target)
    if not files:
        return TerseResult((f"no file or module in graph: {target} (try: rg -l '{target}')",), EXIT_NOT_FOUND)
    target_ids = {
        nid for nid, n in index.nodes.items() if str(n.get("source_file") or "") in files
    }
    wanted = set(files)
    importers: set[str] = set()
    for target_id in target_ids:
        for link in index.incoming.get(target_id, ()):
            if link.get("relation") not in _IMPORT_RELATIONS:
                continue
            path = str(link.get("source_file") or "")
            if not path:
                src = index.nodes.get(str(link.get("source"))) or {}
                path = str(src.get("source_file") or "")
            if path and path not in wanted:
                importers.add(path)
    if not importers:
        return TerseResult((f"no importers of {target} in graph (try: rg -l '{target}')",), EXIT_NOT_FOUND)
    return TerseResult(_cap(sorted(importers), cap, show_all))


_TEST_NAME = re.compile(r"(?:_test|\.test|\.spec|Test|Tests)\.\w+$")


def _is_test_file(path: str) -> bool:
    """Whether ``path`` (or a ``path:line`` location) is a test file."""
    path = re.sub(r":[\d,]+$", "", path)
    parts = path.replace("\\", "/").split("/")
    name = parts[-1] if parts else path
    return (
        any(part in {"test", "tests"} for part in parts[:-1])
        or name.startswith("test_")
        or _TEST_NAME.search(name) is not None
    )


def tests_cmd(
    data: dict,
    name: str,
    *,
    cap: int = DEFAULT_CAP,
    show_all: bool = False,
) -> TerseResult:
    index = _Index(data)
    resolved = _resolve(index, name)
    if not resolved.ids:
        return _no_match(name, f"rg -l '{name}' tests")
    if (refusal := _ambiguous(index, name, resolved)) is not None:
        return refusal
    targets = set(resolved.ids)
    for nid in resolved.ids:
        targets.update(index.children(nid))

    test_ids = {
        nid for nid, n in index.nodes.items()
        if _is_test_file(str(n.get("source_file") or ""))
    }
    strong: set[str] = set()
    for src in test_ids:
        for link in index.outgoing.get(src, ()):
            if link.get("relation") == "rationale_for":
                continue
            if link.get("target") in targets:
                path = str(index.nodes[src].get("source_file") or "")
                if path:
                    strong.add(path)
                break

    if strong:
        return TerseResult(_cap(sorted(strong), cap, show_all))

    needle = name.casefold()
    weak = {
        str(index.nodes[nid].get("source_file") or "")
        for nid in test_ids
        if Path(str(index.nodes[nid].get("source_file") or "")).name != "__init__.py"
        and (
            needle in index.label(nid).casefold()
            or needle in str(index.nodes[nid].get("source_file") or "").casefold()
        )
    }
    weak.discard("")
    if not weak:
        return TerseResult(
            (f"no tests found for {name} (heuristic: no test-file edges; try rg -l '{name}' tests)",),
            EXIT_NOT_FOUND,
        )
    capped = _cap(sorted(weak), cap, show_all)
    return TerseResult((*capped, "# heuristic: label/path match, not a call edge"))


_CODE_MAX = 90


def _snippet(code: str, needle: str) -> str:
    """The source line cut to ``_CODE_MAX``, centred on ``needle`` when it would fall off the end."""
    if len(code) <= _CODE_MAX:
        return code
    at = code.find(needle + "(") if needle else -1
    if at < 0 and needle:
        at = code.find(needle)
    if at < 0 or at + len(needle) <= _CODE_MAX - 3:
        return _truncate(code, _CODE_MAX)
    begin = max(0, at - 30)
    piece = code[begin:begin + _CODE_MAX - 6]
    return "..." + piece + ("..." if begin + _CODE_MAX - 6 < len(code) else "")


def _member_of(name: str) -> str:
    return _bare(name.lstrip("~").split("  ", 1)[0].rpartition(".")[2])


def with_code(lines: tuple[str, ...], root: Path, member: str = "") -> tuple[str, ...]:
    """Append the source line to each ``path:line`` row, the way rg -n prints it.

    The agent can then answer from the output instead of opening the file.
    A long line is cut around the callee's name, so the call stays visible:
    ``member`` for top-level rows, the caller one level up for indented
    ``callers --depth`` rows, and the right-hand name for ``chain`` rows.
    Rows whose file or line cannot be read are left as they are.
    """
    cache: dict[str, list[str] | None] = {}
    callers_at: dict[int, str] = {}
    out: list[str] = []
    for row in lines:
        body = row.lstrip(" ")
        level = (len(row) - len(body)) // 2
        needle = callers_at.get(level - 1, member) if level else member
        if " -> " in body:
            needle = _member_of(body.split(" -> ")[-1])
        elif "  text  " in body:
            needle = body.rsplit("  text  ", 1)[1].rstrip("(")
        elif "  calls  " in body:
            callers_at[level] = _member_of(body.split("  calls  ", 1)[1])
        location = body.lstrip("~").split("  ", 1)[0]
        path, _, number = location.rpartition(":")
        if not path or not number.isdigit():
            out.append(row)
            continue
        if path not in cache:
            try:
                cache[path] = (root / path).read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                cache[path] = None
        text = cache[path]
        index = int(number) - 1
        if not text or not 0 <= index < len(text):
            out.append(row)
            continue
        code = _snippet(text[index].strip(), needle)
        out.append(f"{row}  | {code}" if code else row)
    return tuple(out)


_USAGE = {
    "def": "Usage: graphify def NAME [--graph path] [--limit N] [--all]",
    "callers": "Usage: graphify callers NAME [--depth N] [-l|--files] [--graph path] [--limit N] [--all]",
    "chain": "Usage: graphify chain FROM TO [--graph path]",
    "callees": "Usage: graphify callees NAME [--graph path] [--limit N] [--all]",
    "outline": "Usage: graphify outline FILE [--graph path]",
    "importers": "Usage: graphify importers TARGET [--graph path] [--limit N] [--all]",
    "tests": "Usage: graphify tests NAME [--graph path] [--limit N] [--all]",
}


def _parse(rest: list[str], *, files_flag: bool = False) -> tuple[str, str, bool, int, bool, int, str]:
    target = ""
    second = ""
    depth = 1
    graph = ""
    show_all = False
    files_only = False
    cap = DEFAULT_CAP
    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg == "--graph" and i + 1 < len(rest):
            graph = rest[i + 1]
            i += 2
        elif arg.startswith("--graph="):
            graph = arg.split("=", 1)[1]
            i += 1
        elif arg == "--limit" and i + 1 < len(rest):
            try:
                cap = max(1, int(rest[i + 1]))
            except ValueError:
                raise SystemExit(f"error: --limit needs an integer, got {rest[i + 1]!r}") from None
            i += 2
        elif arg.startswith("--limit="):
            try:
                cap = max(1, int(arg.split("=", 1)[1]))
            except ValueError:
                raise SystemExit(f"error: --limit needs an integer, got {arg!r}") from None
            i += 1
        elif files_flag and (arg == "--depth" or arg.startswith("--depth=")):
            value = arg.split("=", 1)[1] if "=" in arg else (rest[i + 1] if i + 1 < len(rest) else "")
            if not value.isdigit():
                raise SystemExit(f"error: --depth needs an integer, got {value!r}")
            depth = min(5, max(1, int(value)))
            i += 1 if "=" in arg else 2
        elif arg == "--all":
            show_all = True
            i += 1
        elif files_flag and arg in ("-l", "--files"):
            files_only = True
            i += 1
        elif arg.startswith("-"):
            raise SystemExit(f"error: unknown option {arg!r}")
        elif not target:
            target = arg
            i += 1
        elif not second:
            second = arg
            i += 1
        else:
            raise SystemExit(f"error: unexpected argument {arg!r}")
    return target, graph, show_all, cap, files_only, depth, second


def run_cli(cmd: str, rest: list[str]) -> None:
    """CLI wrapper: parse flags, load graph.json, print, set the exit code."""
    if not rest or rest[0] in ("-h", "--help"):
        print(_USAGE[cmd], file=sys.stderr)
        raise SystemExit(1 if not rest else 0)
    target, graph, show_all, cap, files_only, depth, second = _parse(rest, files_flag=cmd == "callers")
    if not target or bool(second) != (cmd == "chain"):
        print(_USAGE[cmd], file=sys.stderr)
        raise SystemExit(1)
    from graphify.paths import out_path, read_graph_json
    from graphify.security import check_graph_file_size_cap

    gp = Path(graph).resolve() if graph else out_path("graph.json")
    if not gp.exists():
        print(f"error: graph file not found: {gp}", file=sys.stderr)
        raise SystemExit(1)
    try:
        check_graph_file_size_cap(gp)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    data = read_graph_json(gp)
    if "links" not in data and "edges" in data:
        data = dict(data, links=data["edges"])

    root = gp.parent.parent if gp.parent.name == "graphify-out" else Path.cwd()
    if cmd == "def":
        result = def_cmd(data, target, cap=cap, show_all=show_all)
    elif cmd == "callers":
        result = callers_cmd(
            data, target, files_only=files_only, cap=cap, show_all=show_all, root=root, depth=depth
        )
    elif cmd == "chain":
        result = chain_cmd(data, target, second)
    elif cmd == "callees":
        result = callees_cmd(data, target, cap=cap, show_all=show_all)
    elif cmd == "outline":
        result = outline_cmd(data, target)
    elif cmd == "importers":
        result = importers_cmd(data, target, cap=cap, show_all=show_all)
    else:
        result = tests_cmd(data, target, cap=cap, show_all=show_all)

    lines = result.lines
    if cmd in ("def", "callers", "callees", "chain") and not result.exit_code and not files_only:
        lines = with_code(lines, root, _bare(target.rpartition(":")[2].rpartition(".")[2]))
    for line in lines:
        print(line)
    if result.exit_code:
        raise SystemExit(result.exit_code)
