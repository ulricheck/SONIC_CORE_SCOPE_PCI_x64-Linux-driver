#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""The 12 or so sync outputs a DSP can send to other DSPs, taken back when nobody reads them any more. In simulation.
Needs the imported DSP files, no card:  python3 tests/test_sync_slots.py"""
import os
import sys
import unittest
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_boards import DSP_DIR, boot, pulsard  # noqa: E402
import pulsar_delay as pdl  # noqa: E402

A, B, C = 5, 6, 7


class Slots(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(pdl, "record_read", lambda *a: (0, b"")), mock.patch.object(pdl, "record_alloc", lambda bar, slot: slot), mock.patch.object(pdl, "delay_free", lambda *a: None)
        for q in p:
            q.start()
            self.addCleanup(q.stop)
        b, ok, handles = boot("scope", pcm=True)
        self.assertTrue(ok)
        self.g = pulsard.Graph(b, DSP_DIR, 44100, handles)
        self.g.start_bridge()
        self.g.start_traces()
        self.ops, run = [], self.g.execute

        def execute(ops):
            self.ops += ops
            return run(ops)
        self.g.execute = execute
        self.room = self.g._sync_slots_left(A)

    def module(self, dsp, name="MIX1.dsp"):
        return self.g.load(name, dsp, name)

    def mod(self, nid):
        return self.g.nodes[nid].mod

    def fill(self):
        """Every slot of DSP A in use by a reader on DSP B."""
        pairs = [(self.module(A), self.module(B)) for _ in range(self.room)]
        for s, r in pairs:
            self.g.connect(s, 0, r, 0)
        self.assertEqual(self.g._sync_slots_left(A), 0)
        return pairs

    def slot(self, nid):
        return self.mod(nid).sync_slots[0]

    def home(self, nid):
        m = self.mod(nid)
        return m.seg_mod + m.cls.off_sync_out(0)

    def test_full_is_still_refused(self):
        self.fill()
        with self.assertRaisesRegex(Exception, "sync block full"):
            self.g.connect(self.module(A), 0, self.module(B), 0)

    def test_status_says_how_many(self):
        self.assertEqual([d["sync_slots"] for d in self.g.status()["dsps"]], [18] * 13 + [30])

    def test_the_bus_is_not_overfilled(self):
        """At 96 kHz it carries fewer words in a sample than the blocks have room for."""
        used = lambda: sum(d.tcb_count - 3 for d in self.g.rack.dsp)
        self.assertEqual(self.g.bus_words(44100), 472)
        self.assertEqual(self.g.bus_words(48000), 417)
        self.assertGreater(self.g.bus_words(48000), 128 + 13 * 18 + 30)       # so there the blocks are the limit
        with mock.patch.object(self.g, "bus_words", lambda rate=None, n=self.g.pc_window() + used() + 2: n):
            self.g.connect(self.module(A), 0, self.module(B), 0)
            with self.assertRaisesRegex(Exception, "bus between the DSPs is full"):
                self.g.connect(self.module(A), 0, self.module(B), 0)

    def test_a_pulled_wire_gives_its_slot(self):
        pairs = self.fill()
        s, r = pairs[3]
        was = self.slot(s)
        self.g.disconnect(r, 0)
        self.assertEqual(self.slot(s), was)                       # nothing is moved before somebody needs it
        self.assertEqual(self.g._sync_slots_left(A), 1)           # but it counts as free
        new, far = self.module(A), self.module(C)
        self.ops.clear()
        self.g.connect(new, 0, far, 0)
        self.assertEqual((self.slot(new), self.mod(far).inputs[0], self.slot(s)), (was, was, -1))
        writes = [o for o in self.ops if o[0] == "patch"]
        self.assertIn(("patch", A, self.mod(s).syncout_sites[0], self.home(s)), [o[:4] for o in writes])
        self.assertLess([o[3] for o in writes].index(self.home(s)), [o[3] for o in writes].index(was))   # never two writers of a slot
        self.assertEqual([self.slot(p) for p, _ in pairs if p != s].count(-1), 0)

    def test_readers_on_the_same_dsp_go_along(self):
        s, r = self.fill()[0]
        near = self.module(A)
        self.g.connect(s, 0, near, 0)
        self.assertEqual(self.mod(near).inputs[0], self.slot(s))
        self.g.disconnect(r, 0)
        self.g.connect(self.module(A), 0, self.module(B), 0)
        self.assertEqual(self.mod(near).inputs[0], self.home(s))

    def test_and_back_to_another_dsp(self):
        pairs = self.fill()
        for _, r in pairs[:2]:
            self.g.disconnect(r, 0)
        new = self.module(A)
        self.g.connect(new, 0, self.module(B), 0)
        back = next(s for s, _ in pairs[:2] if self.slot(s) < 0)
        far = self.module(C)
        self.g.connect(back, 0, far, 0)
        self.assertGreater(self.slot(back), 0)
        self.assertEqual(self.mod(far).inputs[0], self.slot(back))
        used = [x for m in self.g.rack.dsp[A].modules for x in m.sync_slots if x >= 0]
        self.assertEqual(len(used), len(set(used)))

    def test_what_the_pc_records_stays(self):
        pairs = self.fill()
        for k, (node, i) in enumerate((("trace", 0), ("bridge_rec", 2))):
            s, r = pairs[k]
            self.g.connect(s, 0, node, i)
            self.g.disconnect(r, 0)
        self.assertEqual(self.g._sync_slots_left(A), 0)
        with self.assertRaisesRegex(Exception, "sync block full"):
            self.g.connect(self.module(A), 0, self.module(B), 0)
        self.g.disconnect("trace", 0)
        self.g.connect(self.module(A), 0, self.module(B), 0)

    def test_peek_reads_where_the_output_is_now(self):
        s, r = self.module(A), self.module(B)
        words = {(A, self.home(s)): 11, (A, self.home(s) + 1): 12}
        self.g.b.get_value = lambda d, a: words.get((d, a), 0)
        self.assertEqual([w["value"] for w in self.g.peek({"id": s})], [11])
        self.g.connect(s, 0, r, 0)                                # moved, its own word stays behind
        words[A, self.slot(s)] = 22
        self.assertEqual([(w["addr"], w["value"]) for w in self.g.peek({"id": s, "pad": "so", "index": 0, "count": 2})],
                         [(self.slot(s), 22), (self.home(s) + 1, 12)])

    def test_edits_without_end(self):
        """Cables pulled and plugged for a long time, as in a modular patch."""
        sources, readers = [self.module(A) for _ in range(2 * self.room)], [self.module(B) for _ in range(self.room - 1)]   # a new wire comes before the old one goes
        for turn in range(6):
            for k, r in enumerate(readers):
                self.g.connect(sources[(turn * 5 + k) % len(sources)], 0, r, 0)
        for k, r in enumerate(readers):
            s = sources[(5 * 5 + k) % len(sources)]
            self.assertEqual(self.mod(r).inputs[0], self.slot(s))

    def test_the_card_s_own_modules_keep_theirs(self):
        fixed = {n.mod for n in self.g.nodes.values() if n.mod is not None and n.fixed}
        before = [(m.name, list(m.sync_slots)) for m in fixed]
        for d in range(len(self.g.rack.dsp)):
            for m, j in self.g._idle_slots(d):
                self.assertNotIn(m, fixed)
        self.assertEqual(before, [(m.name, list(m.sync_slots)) for m in fixed])


if __name__ == "__main__":
    unittest.main()
