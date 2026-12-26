#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Gliding delay lines of the daemon in simulation. Needs the imported DSP files, no card:  python3 tests/test_delay_lines.py"""
import os
import re
import sys
import unittest
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_boards import DSP_DIR, boot, pulsard  # noqa: E402
import pulsar_delay as pdl  # noqa: E402

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")


class Card:
    def __init__(self):
        self.lines, self.count = {}, 0

    def alloc(self, bar, slot, time_slot, tap):
        used = {s for line in self.lines.values() for s in line}
        if used & {slot, time_slot, tap} or slot == time_slot:
            raise pdl.DelayError("busy")
        self.count += 1
        self.lines[self.count] = (slot, time_slot, tap)
        return self.count

    def free(self, bar, handle, slots=()):
        del self.lines[handle]


class DelayLines(unittest.TestCase):
    def setUp(self):
        self.card = Card()
        for p in (mock.patch.object(pdl, "glide_alloc", self.card.alloc), mock.patch.object(pdl, "delay_free", self.card.free)):
            p.start()
            self.addCleanup(p.stop)

    def graph(self, board="scope"):
        b, ok, handles = boot(board, pcm=True)
        self.assertTrue(ok)
        g = pulsard.Graph(b, DSP_DIR, 44100, handles)
        g.start_bridge()
        self.assertTrue(g.start_traces() and g.start_delay_lines())
        return g

    @staticmethod
    def slot(g, n):
        return (g.nodes[n].mod.sync_slots[0] - 0xC000) // 2

    def test_nodes(self):
        for board in ("scope", "pulsar2"):
            n = {n["id"]: n for n in self.graph(board).status()["nodes"]}
            for k, ins, outs in (("delay_in", 16, 0), ("delay_out", 0, 8)):
                self.assertEqual((n[k]["kind"], n[k]["fixed"], n[k]["dsp"], len(n[k]["inputs"]), len(n[k]["outputs"])), (k, True, None, ins, outs))
            self.assertEqual([p["name"] for p in n["delay_in"]["inputs"][:3]], ["In1", "Time1", "In2"])
            self.assertTrue(all(p["sync"] for p in n["delay_in"]["inputs"] + n["delay_out"]["outputs"]))

    def test_absent_without_the_driver(self):
        b, _, handles = boot("scope", pcm=True)
        g = pulsard.Graph(b, DSP_DIR, 44100, handles)
        with mock.patch.object(pdl, "glide_supported", lambda bar: False):
            self.assertFalse(g.start_delay_lines())
        self.assertNotIn("delay_in", g.nodes)
        self.assertNotIn("delay_out", g.nodes)

    def test_a_line_needs_sound_and_time(self):
        g = self.graph()
        a, t, z = g.load("LINVOL.dsp", 3, "a"), g.load("LINVOL.dsp", 3, "t"), g.load("LINVOL.dsp", 9, "z")
        g.connect("delay_out", 2, z, 0)                  # in any order
        g.connect(a, 0, "delay_in", 4)
        self.assertEqual(self.card.lines, {})
        g.connect(t, 0, "delay_in", 5)
        self.assertEqual(list(self.card.lines.values()), [(self.slot(g, a), self.slot(g, t), pdl.GLIDE_SLOTS[2])])
        self.assertIn({"src": "delay_out", "out": 2, "dst": z, "in": 0}, g.status()["wires"])
        g.connect(t, 0, "delay_in", 5)                   # the same again changes nothing
        self.assertEqual(self.card.count, 1)
        with self.assertRaises(pulsard.GraphError):      # an output goes to the PC once
            g.connect(a, 0, "delay_in", 0)
        with self.assertRaises(pulsard.GraphError):
            g.connect(a, 0, "bridge_rec", 0)
        with self.assertRaises(pulsard.GraphError):
            g.connect(a, 0, "trace", 0)
        self.assertEqual({w for w in g.wires if w[0] in ("delay_in", "bridge_rec", "trace")}, {("delay_in", 4), ("delay_in", 5)})
        u = g.load("LINVOL.dsp", 3, "u")
        g.connect(u, 0, "bridge_rec", 0)
        with self.assertRaises(pulsard.GraphError):
            g.connect(u, 0, "delay_in", 5)
        self.assertEqual(g.wires["delay_in", 5], (t, 0))
        self.assertEqual(len(self.card.lines), 1)
        g.disconnect("delay_in", 5)
        self.assertEqual(self.card.lines, {})
        g.connect(t, 0, "delay_in", 5)
        g.unload(a)
        self.assertEqual(self.card.lines, {})

    def test_another_source(self):
        g = self.graph()
        a, t, u = (g.load("LINVOL.dsp", 3, n) for n in "atu")
        g.connect(a, 0, "delay_in", 0)
        g.connect(t, 0, "delay_in", 1)
        g.connect(u, 0, "delay_in", 1)
        self.assertEqual(list(self.card.lines.values()), [(self.slot(g, a), self.slot(g, u), pdl.GLIDE_SLOTS[0])])
        for bad in (("delay_in", 16), ("delay_in", 99)):
            with self.assertRaises(pulsard.GraphError):
                g.connect(a, 0, *bad)
        with self.assertRaises(pulsard.GraphError):
            g.connect("delay_out", 8, a, 0)
        with self.assertRaises(pulsard.GraphError):      # comes from the PC
            g.connect("delay_out", 0, "delay_in", 2)

    def test_all_eight(self):
        g = self.graph()
        for k in range(16):
            g.connect(g.load("LINVOL.dsp", 2 + k // 4, "n%d" % k), 0, "delay_in", k)
        self.assertEqual(sorted(x[2] for x in self.card.lines.values()), sorted(pdl.GLIDE_SLOTS))
        g.reset()
        self.assertEqual(self.card.lines, {})

    def test_projects(self):
        g = self.graph()
        a, t, z = (g.load("LINVOL.dsp", 3, n) for n in "atz")
        g.connect(a, 0, "delay_in", 6)
        g.connect(t, 0, "delay_in", 7)
        g.connect("delay_out", 3, z, 0)
        prj = g.export_project()
        g.reset()
        self.assertEqual(g.import_project(prj)["errors"], [])
        self.assertEqual([x[2] for x in self.card.lines.values()], [pdl.GLIDE_SLOTS[3]])

    def test_the_kernel_header_says_the_same(self):
        h = open(os.path.join(ROOT, "pulsar_uapi.h")).read()
        self.assertEqual(int(re.search(r"#define PULSAR_DELAY_GLIDE\s+(\w+)", h)[1], 0), pdl.KIND_GLIDE)
        import pulsar_loader as pl
        self.assertFalse(set(pdl.GLIDE_SLOTS) & (set(pl.BRIDGE_PLAY_SLOTS) | set(pl.PLAY_SLOTS)))


if __name__ == "__main__":
    unittest.main()
