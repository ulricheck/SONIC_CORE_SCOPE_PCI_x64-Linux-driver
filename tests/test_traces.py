#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Signal traces of the daemon in simulation. Needs the imported DSP files, no card:  python3 tests/test_traces.py"""
import base64
import os
import re
import struct
import sys
import unittest
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_boards import DSP_DIR, boot, pulsard  # noqa: E402
import pulsar_delay as pdl  # noqa: E402

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")


class Card:
    """What the kernel does: rings filled with their own sample number, times 1000 for the handle."""

    def __init__(self):
        self.now, self.rings, self.freed = 100, {}, []

    def alloc(self, bar, slot):
        if slot in self.rings.values():
            raise pdl.DelayError("busy")
        h = len(self.rings) + len(self.freed) + 1
        self.rings[h] = slot
        return h

    def free(self, bar, handle, slots=()):
        self.freed.append(self.rings.pop(handle))

    def read(self, bar, handle, start, count):
        assert not count or (handle in self.rings and 0 <= start < pdl.RECORD_LEN and count <= pdl.RECORD_MAX)
        return self.now % pdl.RECORD_LEN, struct.pack("<%dI" % count, *[handle * 100000 + (start + k) % pdl.RECORD_LEN for k in range(count)])


class Traces(unittest.TestCase):
    def setUp(self):
        self.card, self.time = Card(), [50.0]
        for p in (mock.patch.object(pdl, "record_alloc", self.card.alloc), mock.patch.object(pdl, "delay_free", self.card.free),
                  mock.patch.object(pdl, "record_read", self.card.read), mock.patch.object(pulsard.time, "monotonic", lambda: self.time[0])):
            p.start()
            self.addCleanup(p.stop)

    def graph(self, board="scope"):
        b, ok, handles = boot(board, pcm=True)
        self.assertTrue(ok)
        g = pulsard.Graph(b, DSP_DIR, 44100, handles)
        g.start_bridge()
        self.assertTrue(g.start_traces())
        return g

    def run_on(self, samples):
        self.card.now += samples
        self.time[0] += samples / 44100

    def words(self, text):
        raw = base64.b64decode(text)
        return struct.unpack("<%dI" % (len(raw) // 4), raw)

    def test_node(self):
        for board in ("scope", "pulsar2"):
            n = {n["id"]: n for n in self.graph(board).status()["nodes"]}["trace"]
            self.assertEqual((n["kind"], n["fixed"], n["dsp"], len(n["inputs"]), n["outputs"]), ("trace", True, None, 16, []))

    def test_absent_without_the_driver(self):
        b, _, handles = boot("scope", pcm=True)
        g = pulsard.Graph(b, DSP_DIR, 44100, handles)
        with mock.patch.object(pdl, "record_read", side_effect=pdl.DelayError("ENOTTY")):
            self.assertFalse(g.start_traces())
        self.assertNotIn("trace", g.nodes)
        with self.assertRaises(pulsard.GraphError):
            g.trace([0])

    def test_a_wire_is_a_recording(self):
        g = self.graph()
        a, c = g.load("LINVOL.dsp", 3, "a"), g.load("LINVOL.dsp", 9, "c")
        g.connect(a, 0, "trace", 0)
        self.assertEqual(list(self.card.rings.values()), [(g.nodes[a].mod.sync_slots[0] - 0xC000) // 2])
        g.connect(a, 0, "trace", 0)                      # the same again changes nothing
        self.assertEqual(self.card.freed, [])
        g.connect(a, 0, "trace", 5)                      # the same output twice shares its ring
        self.assertEqual((len(self.card.rings), g.trace_rings[5]), (1, g.trace_rings[0]))
        g.disconnect("trace", 5)
        self.assertEqual(self.card.freed, [])
        with self.assertRaises(pulsard.GraphError):
            g.connect(a, 0, "bridge_rec", 0)
        self.assertEqual([w for w in g.wires if w[0] in ("trace", "bridge_rec")], [("trace", 0)])
        g.connect(c, 0, "trace", 0)                      # another source: the old ring goes
        self.assertEqual((len(self.card.rings), len(self.card.freed)), (1, 1))
        g.connect(a, 0, "trace", 5)
        g.unload(a)
        self.assertEqual(len(self.card.rings), 1)
        g.disconnect("trace", 0)
        self.assertEqual((self.card.rings, g.trace_rings), ({}, {}))
        with self.assertRaises(pulsard.GraphError):
            g.connect("bridge_play", 0, "trace", 1)
        g.unload(c)

    def test_reading_goes_on_without_gaps(self):
        g = self.graph()
        a, c = g.load("LINVOL.dsp", 3, "a"), g.load("LINVOL.dsp", 9, "c")
        g.connect(a, 0, "trace", 0)
        g.connect(c, 0, "trace", 7)
        r = g.trace([0, 7, 8])
        self.assertEqual((r["from"], [self.words(x) if x is not None else x for x in r["data"]]), (r["to"], [(), (), None]))
        at = r["to"]
        for n in (2205, 1, 20000, 0, 28000, 30, 2205 * 9):
            self.run_on(n)
            r = g.trace([0, 7], at)
            self.assertEqual((r["from"], r["to"] - at), (at, n))
            for h, x in zip((1, 2), r["data"]):
                self.assertEqual(self.words(x), tuple(h * 100000 + (at + k) % 0x8000 for k in range(n)))
            at = r["to"]
        for late in (40000, 3 * 0x8000, 44100 * 3600):   # looked away for longer than the ring holds
            self.run_on(late)
            r = g.trace([0], at)
            self.assertEqual((r["to"] - at, r["to"] - r["from"], len(self.words(r["data"][0]))), (late, pdl.RECORD_MAX, pdl.RECORD_MAX))
            at = r["to"]
        self.assertEqual(g.trace([0], at + 5000)["from"], at)   # a position of another daemon

    def test_reset_and_projects(self):
        g = self.graph()
        a = g.load("LINVOL.dsp", 3, "a")
        g.connect(a, 0, "trace", 3)
        prj = g.export_project()
        g.reset()
        self.assertEqual(self.card.rings, {})
        self.assertEqual(g.import_project(prj)["errors"], [])
        self.assertEqual(list(g.trace_rings), [3])

    def test_the_kernel_header_says_the_same(self):
        h = open(os.path.join(ROOT, "pulsar_uapi.h")).read()
        for name, value in (("PULSAR_DELAY_RECORD", pdl.KIND_RECORD), ("PULSAR_RECORD_LEN", pdl.RECORD_LEN), ("PULSAR_RECORD_MAX", pdl.RECORD_MAX)):
            self.assertEqual(int(re.search(r"#define %s\s+(\w+)" % name, h)[1], 0), value)
        self.assertEqual(struct.calcsize(pdl._READ_FMT), 24)
        self.assertRegex(h, r"DELAY_READ\s+_IOWR\(PULSAR_IOCTL_MAGIC, 0x13, struct pulsar_delay_read\)")


if __name__ == "__main__":
    unittest.main()
