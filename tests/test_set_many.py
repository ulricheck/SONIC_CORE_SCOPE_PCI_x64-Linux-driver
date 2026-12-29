#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Values for many inputs in one request, in simulation. Needs the imported DSP files, no card:  python3 tests/test_set_many.py"""
import os
import sys
import unittest

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_boards import DSP_DIR, boot, pulsard  # noqa: E402


class SetMany(unittest.TestCase):
    def setUp(self):
        b, ok, handles = boot("scope", pcm=True)
        self.assertTrue(ok)
        self.g = pulsard.Graph(b, DSP_DIR, 44100, handles)
        self.ids = [self.g.load("ASYN2SYN.dsp") for _ in range(3)]
        for i in self.ids:
            self.g.set_value(i, 0, 0)
        self.sent = []
        self.g.b.set_value = lambda dsp, addr, v: self.sent.append((dsp, addr, v))

    def place(self, i):
        mod = self.g.nodes[i].mod
        return mod.dsp, mod.value_slots[0]

    def test_each_value_to_its_input_in_order(self):
        self.g.set_many([[i, 0, 10 + k] for k, i in enumerate(self.ids)] + [[self.ids[0], 0, -1]])
        self.assertEqual(self.sent, [(*self.place(i), 10 + k) for k, i in enumerate(self.ids)] + [(*self.place(self.ids[0]), 0xFFFFFFFF)])

    def test_status_and_project_keep_the_value_of_set(self):              # what moves all the time is not part of the graph
        self.g.set_many([[i, 0, 7] for i in self.ids])
        self.assertEqual([v["value"] for v in self.g.status()["values"] if v["id"] in self.ids], [0, 0, 0])

    def test_only_inputs_that_have_a_value(self):                         # so it never takes memory
        new = self.g.load("ASYN2SYN.dsp")
        self.sent.clear()
        self.assertRaises(pulsard.GraphError, self.g.set_many, [[self.ids[0], 0, 5], [new, 0, 5]])
        self.assertEqual(self.sent, [])

    def test_all_or_nothing(self):
        fixed = next(i for i, n in self.g.nodes.items() if n.fixed and n.kind == "module")
        self.sent.clear()
        for bad in (["nothing", 0, 1], [self.ids[1], 99, 1], [self.ids[1], -1, 1], [fixed, 0, 1]):
            self.assertRaises(pulsard.GraphError, self.g.set_many, [[self.ids[0], 0, 5], bad])
        self.assertEqual(self.sent, [])

    def test_does_not_take_over_a_wire(self):                              # it may come late, when the patch has changed
        mix = self.g.load("LINVOL.dsp")
        self.g.connect(self.ids[0], 0, mix, 0)
        self.sent.clear()
        self.assertRaises(pulsard.GraphError, self.g.set_many, [[mix, 0, 5]])
        self.assertEqual(self.sent, [])
        self.assertIn((mix, 0), self.g.wires)

    def test_is_offered_and_not_saved_each_time(self):
        self.assertTrue(self.g.status()["set_many"])
        self.assertNotIn("set_many", pulsard.MUTATING)


if __name__ == "__main__":
    unittest.main()
