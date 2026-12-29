#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Bridge channels of the daemon in simulation. Needs the imported DSP files, no card:  python3 tests/test_bridge.py"""
import os
import re
import struct
import sys
import unittest
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_boards import DSP_DIR, boot, pl, pulsard  # noqa: E402

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")


class Bridge(unittest.TestCase):
    def graph(self, board="scope", bridge=True):
        b, ok, handles = boot(board, pcm=True)
        self.assertTrue(ok)
        g = pulsard.Graph(b, DSP_DIR, 48000, handles)
        self.told = []
        if bridge:
            patch = mock.patch.object(pl, "set_bridge", lambda bar, play, cap: self.told.append((list(play), list(cap))))
            patch.start()
            self.addCleanup(patch.stop)
            g.start_bridge()
        return g

    def load(self, g, dsp, name="LINVOL.dsp"):
        return g.load(name, dsp, "x")

    def cap(self):
        return self.told[-1][1]

    def test_nodes_and_first_route(self):
        for board in ("scope", "pulsar2"):
            g = self.graph(board)
            st = {n["id"]: n for n in g.status()["nodes"]}
            self.assertEqual(len(st["bridge_play"]["outputs"]), 64)
            self.assertEqual(len(st["bridge_rec"]["inputs"]), 64)
            self.assertTrue(all(st[k]["fixed"] and st[k]["dsp"] is None for k in ("bridge_play", "bridge_rec")))
            self.assertEqual(self.told, [([0x182 + k for k in range(64)], [0] * 64)])

    def test_absent_without_the_driver(self):
        g = self.graph(bridge=False)
        for no in (OSError(25, "ENOTTY"), OSError(22, "EINVAL")):
            with mock.patch.object(pl, "set_bridge", side_effect=no):
                self.assertFalse(g.start_bridge())
        self.assertNotIn("bridge_play", g.nodes)

    def test_a_driver_with_sixteen(self):
        g = self.graph(bridge=False)
        told = []

        def old(bar, play, cap):
            if len(pl.bridge_ioctl(play, cap)[1]) != 76:     # the size is part of the request
                raise OSError(25, "ENOTTY")
            told.append(list(cap))
        with mock.patch.object(pl, "set_bridge", side_effect=old):
            self.assertTrue(g.start_bridge())
            a = self.load(g, 3)
            g.connect("bridge_play", 15, a, 0)
            g.connect(a, 0, "bridge_rec", 15)
            with self.assertRaises(pulsard.GraphError):
                g.connect("bridge_play", 16, a, 0)
        st = {n["id"]: n for n in g.status()["nodes"]}
        self.assertEqual((len(st["bridge_play"]["outputs"]), len(st["bridge_rec"]["inputs"])), (16, 16))
        self.assertTrue(told[-1][15])

    def test_waits_for_a_program_that_lets_go(self):
        g = self.graph(bridge=False)
        with mock.patch.object(pl, "set_bridge", side_effect=[OSError(16, "busy"), OSError(16, "busy"), None]) as m, \
                mock.patch.object(pulsard.time, "sleep"):
            self.assertTrue(g.start_bridge())
        self.assertEqual(m.call_count, 3)

    def test_to_the_dsps(self):
        g = self.graph()
        a, b = self.load(g, 3), self.load(g, 9)
        with mock.patch.object(g.rack, "link_input", wraps=g.rack.link_input) as link:
            g.connect("bridge_play", 0, a, 0)
            g.connect("bridge_play", 63, b, 0)
        self.assertEqual([c.args[2] for c in link.call_args_list], [0xC304, 0xC382])
        self.assertEqual(len(self.told), 1)              # the card sends every channel anyway
        with self.assertRaises(pulsard.GraphError):
            g.connect("bridge_play", 64, a, 0)
        g.disconnect(a, 0)
        g.unload(b)
        self.assertFalse([w for w in g.wires.values() if w[0] == "bridge_play"])

    def test_from_the_dsps(self):
        g = self.graph()
        a, b = self.load(g, 3), self.load(g, 9)
        g.connect(a, 0, "bridge_rec", 0)
        g.connect(b, 0, "bridge_rec", 63)
        for ch, nid in ((0, a), (63, b)):
            self.assertEqual(self.cap()[ch], (g.nodes[nid].mod.sync_slots[0] - 0xC000) // 2)
            self.assertTrue(0x40 <= self.cap()[ch] < 0x180)
        self.assertEqual(self.cap()[1:63], [0] * 62)
        self.assertIn({"src": b, "out": 0, "dst": "bridge_rec", "in": 63}, g.status()["wires"])
        g.connect(b, 0, "bridge_rec", 63)                # the same again
        with self.assertRaisesRegex(pulsard.GraphError, "one channel"):
            g.connect(a, 0, "bridge_rec", 1)
        self.assertNotIn(("bridge_rec", 1), g.wires)
        g.disconnect("bridge_rec", 63)
        self.assertEqual(self.cap()[63], 0)
        n = len(self.told)
        g.unload(a)
        self.assertEqual(self.told[n][1], [0] * 64)       # silent before the module goes
        g.connect(b, 0, "bridge_rec", 0)

    def test_what_cannot_go_to_the_pc(self):
        g = self.graph()
        a = self.load(g, 3)
        ani = next(k for k, n in g.nodes.items() if n.title == "Analog In 1/2")
        for src in ("pc_play", "bridge_play"):            # comes from the PC
            with self.assertRaises(pulsard.GraphError):
                g.connect(src, 0, "bridge_rec", 0)
        with self.assertRaisesRegex(pulsard.GraphError, "one channel"):   # the stereo device has it
            g.connect(ani, 0, "bridge_rec", 0)
        with self.assertRaises(pulsard.GraphError):
            g.connect(a, 0, "bridge_rec", 64)
        with self.assertRaises(pulsard.GraphError):
            g.set_value("bridge_rec", 0, 1)
        with self.assertRaises(pulsard.GraphError):
            g.connect(a, 0, "bridge_play", 0)
        self.assertEqual(len(self.told), 1)
        self.assertFalse([k for k in g.wires if k[0] == "bridge_rec"])

    def test_a_refusal_of_the_driver_changes_nothing(self):
        g = self.graph()
        a, b = self.load(g, 3), self.load(g, 4)
        g.connect(a, 0, "bridge_rec", 2)
        with mock.patch.object(pl, "set_bridge", side_effect=OSError(16, "busy")):
            with self.assertRaises(OSError):
                g.connect(b, 0, "bridge_rec", 2)
        self.assertEqual(g.wires["bridge_rec", 2], (a, 0))
        g.connect(b, 0, "bridge_rec", 3)
        self.assertEqual(self.cap()[2], (g.nodes[a].mod.sync_slots[0] - 0xC000) // 2)

    def test_reset_and_projects(self):
        g = self.graph()
        a, b = self.load(g, 3), self.load(g, 4)
        g.connect("bridge_play", 4, a, 0)
        g.connect(a, 0, "bridge_rec", 7)
        p = g.export_project()
        g.reset()
        self.assertEqual(self.cap(), [0] * 64)
        self.assertFalse(g.import_project(p)["errors"])
        self.assertTrue(self.cap()[7])
        self.assertIn("bridge_play", [w[0] for w in g.wires.values()])
        other = self.graph(bridge=False)                  # a daemon without a bridge reads it, and says what is missing
        self.assertEqual(len(other.import_project(p)["errors"]), 2)

    def test_ioctl_matches_the_header(self):
        with open(os.path.join(ROOT, "pulsar_uapi.h")) as f:
            h = f.read()
        n = int(re.search(r"PULSAR_BRIDGE_CHANNELS (\d+)", h).group(1))
        self.assertEqual(n, len(pl.BRIDGE_PLAY_SLOTS))
        req, buf = pl.bridge_ioctl(pl.BRIDGE_PLAY_SLOTS, [0] * 63 + [0x70])
        self.assertEqual(len(buf), 12 + 4 * n)
        self.assertEqual(req, 1 << 30 | len(buf) << 16 | ord("P") << 8 | 5)
        v = struct.unpack("<II64H64HI", buf)
        self.assertEqual((v[0], v[1], v[2], v[65], v[129], v[130]), (64, 64, 0x182, 0x1C1, 0x70, 0))


if __name__ == "__main__":
    unittest.main()
