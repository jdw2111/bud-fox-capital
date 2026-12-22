"""Unit tests for the clean-room Cold-Graph Compactor (`bfc.coldgraph`)."""

from bfc.coldgraph import GraphEdge, GraphNode, compute_hot_nodes, find_foldable_cold_blocks


def test_hot_nodes_include_live_intent_ancestors():
    nodes = [
        GraphNode(1, "mandate", "open"),
        GraphNode(2, "intent", "done"),
        GraphNode(3, "fact", "confirmed"),
        GraphNode(4, "intent", "running"),  # live frontier
        GraphNode(5, "intent", "done"),     # dead side branch
        GraphNode(6, "fact", "confirmed"),  # dead side branch leaf
    ]
    edges = [
        GraphEdge(1, "spawns", 2),
        GraphEdge(2, "yields", 3),
        GraphEdge(3, "derived_from", 4),
        GraphEdge(1, "spawns", 5),
        GraphEdge(5, "yields", 6),
    ]
    hot = compute_hot_nodes(nodes, edges)
    assert {1, 2, 3, 4}.issubset(hot)
    assert 5 not in hot
    assert 6 not in hot


def test_cold_blocks_respect_debounce_and_min_size():
    nodes = [
        GraphNode(1, "mandate", "met", cold_since_round=1),
        GraphNode(2, "intent", "done", cold_since_round=2),
        GraphNode(3, "fact", "confirmed", cold_since_round=2),
        GraphNode(4, "intent", "done", cold_since_round=7),  # too recent (round 8 - 7 < 6)
        GraphNode(5, "fact", "confirmed", cold_since_round=2),  # isolated singleton
    ]
    edges = [
        GraphEdge(1, "spawns", 2),
        GraphEdge(2, "yields", 3),
        GraphEdge(1, "spawns", 4),
    ]
    blocks = find_foldable_cold_blocks(nodes, edges, current_round=8, debounce_rounds=6, min_block_size=2)
    assert blocks == [[2, 3]]


def test_covers_edges_never_distort_causality():
    nodes = [
        GraphNode(1, "intent", "done", cold_since_round=1),
        GraphNode(2, "fact", "confirmed", cold_since_round=1),
        GraphNode(99, "digest", "active"),
    ]
    edges = [
        GraphEdge(1, "yields", 2),
        GraphEdge(99, "covers", 1),
        GraphEdge(99, "covers", 2),
    ]
    blocks = find_foldable_cold_blocks(nodes, edges, current_round=10, debounce_rounds=6, min_block_size=2)
    assert blocks == [[1, 2]]
