"""Pure-Python Cold-Graph Compaction algorithm (clean-room port of ARTEX coldgraph).

Keeps active research theses hot while automatically identifying cold, settled
historical branches (older than R planner rounds) that can be folded into
compact `digest` nodes linked via `covers` edges—preventing context bloat across
months of multi-quarter S&P 500 + Biotech coverage.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass


@dataclass(frozen=True)
class GraphNode:
    id: int
    kind: str
    state: str
    cold_since_round: int | None = None


@dataclass(frozen=True)
class GraphEdge:
    src: int
    rel: str
    dst: int


LIVE_INTENT_STATES = frozenset({"open", "running", "paused"})
FOLDABLE_KINDS = frozenset({"intent", "fact"})


def compute_hot_nodes(nodes: list[GraphNode], edges: list[GraphEdge]) -> set[int]:
    """A node is HOT iff it is a live intent/mandate/open hypothesis or an ancestor of one."""
    by_id = {n.id: n for n in nodes}
    parents: dict[int, list[int]] = {n.id: [] for n in nodes}

    for e in edges:
        if e.rel == "covers":  # derived view layer, excluded from causality
            continue
        if e.src in by_id and e.dst in by_id:
            parents[e.dst].append(e.src)

    hot: set[int] = set()
    queue: deque[int] = deque()

    for n in nodes:
        is_seed_hot = (
            (n.kind == "intent" and n.state in LIVE_INTENT_STATES)
            or (n.kind == "mandate" and n.state == "open")
            or (n.kind == "hypothesis" and n.state in ("open", "reopened"))
            or (n.kind == "trade_idea" and n.state in ("proposed", "approved"))
        )
        if is_seed_hot:
            hot.add(n.id)
            queue.append(n.id)

    while queue:
        cur = queue.popleft()
        for parent_id in parents.get(cur, ()):
            if parent_id not in hot:
                hot.add(parent_id)
                queue.append(parent_id)

    return hot


def find_foldable_cold_blocks(
    nodes: list[GraphNode],
    edges: list[GraphEdge],
    *,
    current_round: int,
    debounce_rounds: int = 6,
    min_block_size: int = 2,
) -> list[list[int]]:
    """Groups continuously-cold foldable nodes (>= debounce_rounds) into connected blocks."""
    hot = compute_hot_nodes(nodes, edges)
    eligible: set[int] = set()

    for n in nodes:
        if n.id in hot:
            continue
        if n.kind not in FOLDABLE_KINDS:
            continue
        if n.cold_since_round is None:
            continue
        if (current_round - n.cold_since_round) >= debounce_rounds:
            eligible.add(n.id)

    if not eligible:
        return []

    # Build undirected adjacency among eligible cold nodes
    adj: dict[int, set[int]] = {nid: set() for nid in eligible}
    for e in edges:
        if e.rel == "covers":
            continue
        if e.src in eligible and e.dst in eligible:
            adj[e.src].add(e.dst)
            adj[e.dst].add(e.src)

    visited: set[int] = set()
    blocks: list[list[int]] = []

    for nid in sorted(eligible):
        if nid in visited:
            continue
        comp: list[int] = []
        q: deque[int] = deque([nid])
        visited.add(nid)
        while q:
            cur = q.popleft()
            comp.append(cur)
            for nb in sorted(adj[cur]):
                if nb not in visited:
                    visited.add(nb)
                    q.append(nb)
        if len(comp) >= min_block_size:
            blocks.append(sorted(comp))

    return blocks
