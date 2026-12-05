import unittest

from symphony.middle.analysis.cfg import ControlFlowGraph
from symphony.middle.analysis.dominance import build_dominator_tree
from symphony.middle.ir import BasicBlock


class DominanceTests(unittest.TestCase):
    def test_intervals_match_parent_walk(self):
        edges = {
            "entry": ("left", "right"),
            "left": ("join",),
            "right": ("join",),
            "join": ("body", "exit"),
            "body": ("join",),
            "exit": (),
            "unreachable": ("unreachable",),
        }
        blocks = {name: BasicBlock(name, successors=list(targets)) for name, targets in edges.items()}
        for name, targets in edges.items():
            for target in targets:
                blocks[target].predecessors.append(name)
        tree = build_dominator_tree(ControlFlowGraph(list(blocks.values()), blocks))
        for a in blocks:
            for b in blocks:
                candidate = b
                while candidate != a and candidate != tree.idom.get(candidate, candidate):
                    candidate = tree.idom[candidate]
                with self.subTest(a=a, b=b):
                    self.assertEqual(tree.dominates(a, b), candidate == a)
