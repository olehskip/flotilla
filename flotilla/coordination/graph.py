"""Speaking pairs, management defaults and the session prompt."""

import json
import os
from collections.abc import Mapping
from contextlib import suppress as _suppress
from pathlib import Path

from flotilla.infra.persistence import atomic_write

PROMPTS = Path(__file__).resolve().parents[2] / "prompts"
DEFAULT_EDGES = [["manager", "*"]]
ANY = "*"


def graph_path(home: Path) -> Path:
    return home / "graph.json"


def default_manages(start: str, end: str, sessions: dict) -> bool | None:
    """Leave wildcards and pairs with unknown roles in their compact form."""
    if ANY in (start, end):
        return None
    for here, peer in ((start, end), (end, start)):
        role = sessions.get(here, {}).get("role")
        if role == "manager" or (here == "manager" and here not in sessions):
            if peer == "implementer" or sessions.get(peer, {}).get("role") == "manager":
                return False
            if peer in sessions:
                return True
    return None


def pair_manages(pair: list) -> bool:
    return len(pair) == 2 or pair[2]["manages"]


def is_pair(pair: list, a: str, b: str) -> bool:
    return pair[:2] in ([a, b], [b, a])


def normalize_edges(edges: list[list], sessions: dict | None = None) -> list[list]:
    """The first copy of an undirected pair wins, including its management flag."""
    pairs, seen = [], set()
    for start, end, *metadata in edges:
        if start == end != ANY:
            continue
        key = tuple(sorted((start, end)))
        if key in seen:
            continue
        seen.add(key)
        if metadata:
            flag = metadata[0]
            if (
                len(metadata) != 1
                or not isinstance(flag, dict)
                or type(flag.get("manages")) is not bool
            ):
                raise ValueError("graph pair metadata needs a boolean manages flag")
        elif (
            sessions is not None
            and (manages := default_manages(start, end, sessions)) is not None
        ):
            metadata = [{"manages": manages}]
        pairs.append([start, end, *metadata])
    return pairs


def load_edges(
    home: Path, sessions: dict | None = None, *, write: bool = True
) -> list[list]:
    try:
        edges = json.loads(graph_path(home).read_text())["edges"]
    except FileNotFoundError:
        edges = DEFAULT_EDGES
    normal = normalize_edges(edges, sessions)
    if write and (edges is DEFAULT_EDGES or normal != edges):
        save_edges(home, normal)
    return normal


def save_edges(home: Path, edges: list[list]) -> None:
    home.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"edges": normalize_edges(edges)}) + "\n"
    atomic_write(graph_path(home), payload, create_mode=0o666)


def _is_isolated(sessions, name: str) -> bool:
    return isinstance(sessions, Mapping) and bool(
        sessions.get(name, {}).get("isolated")
    )


def _visible(sessions):
    if isinstance(sessions, Mapping):
        return {name for name, info in sessions.items() if not info.get("isolated")}
    return set(sessions)


def _neighbors(name, edges):
    """Yield opposite endpoints, retaining wildcards and unknown direct peers."""
    for start, end, *_ in edges:
        if start in (name, ANY):
            yield end
        if end in (name, ANY):
            yield start


def has_edge(
    edges: list[list],
    sender: str,
    recipient: str,
    sessions: Mapping[str, Mapping] | None = None,
) -> bool:
    if _is_isolated(sessions, sender) or _is_isolated(sessions, recipient):
        return False
    return any(peer in (recipient, ANY) for peer in _neighbors(sender, edges))


def allows(edges: list[list], names, sender: str, recipient: str) -> bool:
    return (
        sender not in names
        or recipient not in names
        or has_edge(edges, sender, recipient, names)
    )


def expand(edges: list[list], names) -> list[list[str]]:
    visible = _visible(names)

    def endpoints(name):
        return visible if name == ANY else visible.intersection((name,))

    pairs = {
        tuple(sorted((a, b)))
        for start, end, *_ in edges
        for a in endpoints(start)
        for b in endpoints(end)
        if a != b
    }
    return [list(pair) for pair in sorted(pairs)]


def speaks_to(name: str, edges: list[list], sessions) -> list[str]:
    if _is_isolated(sessions, name):
        return []
    visible = _visible(sessions)
    peers = {
        p for p in _neighbors(name, edges) if p == ANY or not _is_isolated(sessions, p)
    }
    if ANY in peers:
        peers.update(visible)
    return sorted(peers - {name, ANY})


def speaks_with(edges: list[list], a: str, b: str | None, sessions) -> bool:
    """Explicit pairs can name future sessions. Wildcards require two current sessions."""
    if not b:
        return False
    base = b.split("/", 1)[0]
    eligible = (
        pair
        for pair in edges
        if ANY not in pair[:2] or (a in sessions and base in sessions)
    )
    return has_edge(eligible, a, base, sessions)


def contract_text(
    name: str,
    role: str = "worker",
    *,
    codebase_memory: bool = False,
    cwd: str | Path | None = None,
    prompt_overlay: str | Path | None = None,
) -> str:
    parts = [(PROMPTS / "contract-mcp.md").read_text().replace("{name}", name)]
    if role != "worker":
        parts.append((PROMPTS / f"{role}.md").read_text())
    if codebase_memory:
        from flotilla.lifecycle.codebase_memory import prompt_appendix

        parts.append(prompt_appendix(cwd))
    overlay = (
        os.environ.get("FLOTILLA_PROMPT_OVERLAY")
        if prompt_overlay is None
        else str(prompt_overlay)
    )
    if overlay and overlay.strip():
        path = Path(overlay.strip()).expanduser()
        with _suppress(OSError):
            if path.is_file() and (text := path.read_text(encoding="utf-8").strip()):
                parts.append(text)
    return "\n".join(parts)


def manager_start_pairs(
    edges: list[list], name: str, creator: str, peers: list[str], sessions: dict
) -> list[list]:
    """Grant the creator authority while respecting other managers' existing pairs."""
    pairs = list(edges)
    for peer in peers:
        direct = next(
            (i for i, pair in enumerate(pairs) if is_pair(pair, name, peer)), None
        )
        if direct is not None:
            if peer == creator:
                pairs[direct] = [*pairs[direct][:2], {"manages": True}]
            continue
        manages = peer == creator or (
            sessions[peer]["role"] == "manager"
            and any(is_pair(pair, peer, ANY) and pair_manages(pair) for pair in edges)
        )
        pairs.append([name, peer, {"manages": manages}])
    return pairs


def add_speaks_to(
    home: Path, name: str, others: list[str], sessions: dict | None = None
) -> None:
    edges = load_edges(home, sessions) + [[name, other] for other in others]
    save_edges(home, normalize_edges(edges, sessions))


def rename_in_edges(
    home: Path, old: str, new: str, sessions: dict | None = None
) -> None:
    if graph_path(home).exists():
        edges = [
            [new if a == old else a, new if b == old else b, *meta]
            for a, b, *meta in load_edges(home, sessions)
        ]
        save_edges(home, edges)
