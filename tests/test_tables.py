#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""An atom that is nothing but a table, loaded with other words. In simulation.
Needs the imported DSP files, no card:  python3 tests/test_tables.py"""
import argparse
import base64
import contextlib
import io
import os
import sys
import unittest

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools"))
import pulsar_loader as pl  # noqa: E402
import pulsard  # noqa: E402

DSP_DIR = os.environ.get("PULSAR_DSP_DIR", "/var/lib/snd-pulsar/dsp")
FILE, WORDS = "WT01.dsp", 2048


def words(seed):
    return [seed * 0x1010101 + i for i in range(WORDS)]


def table(seed):
    return base64.b64encode(b"".join(w.to_bytes(4, "big") for w in words(seed))).decode()


@unittest.skipUnless(os.path.exists(os.path.join(DSP_DIR, FILE)), "needs the imported DSP files")
class Tables(unittest.TestCase):
    def setUp(self):
        a = argparse.Namespace(dry_run=True, log=os.devnull, resource=None, dsp_dir=DSP_DIR, verbose=False, board="pulsar2",
                               bus_master=True, irq=True, no_finish=False, rate=44100, clock="internal", pcm=True, tone=None,
                               volume=-30.0, monitor=None)
        with contextlib.redirect_stdout(io.StringIO()):
            b, ok, handles = pl.boot_card(a, None)
        self.assertTrue(ok)
        self.g = pulsard.Graph(b, DSP_DIR, 44100, handles)
        self.ops, run = [], self.g.execute

        def execute(ops):
            self.ops += ops
            return run(ops)
        self.g.execute = execute

    def free(self, dsp=3):
        return self.g.status()["dsps"][dsp]["dm_free"]

    def sent(self):
        return [o[3] for o in self.ops if o[0] == "data" and len(o[3]) == WORDS]

    def test_the_words_reach_the_dsp(self):
        self.g.load(FILE + "#mine", 3, "t", table=table(1))
        self.assertEqual(self.sent(), [words(1)])

    def test_the_node_carries_the_whole_name(self):
        nid = self.g.load(FILE + "#mine", 3, "t", table=table(1))
        n, = [n for n in self.g.status()["nodes"] if n["id"] == nid]
        self.assertEqual(n["file"], FILE + "#mine")
        self.assertTrue(self.g.status()["tables"])

    def test_equal_ones_share_the_memory_others_do_not(self):
        self.g.load(FILE, 3)
        a = self.free()
        self.g.load(FILE + "#a", 3, table=table(1))
        b = self.free()
        self.g.load(FILE + "#a", 3, table=table(1))
        c = self.free()
        self.assertGreaterEqual(a - b, WORDS)
        self.assertLess(b - c, 20)
        self.assertEqual(len(self.sent()), 2)

    def test_one_name_is_one_table(self):
        self.g.load(FILE + "#a", 3, table=table(1))
        with self.assertRaisesRegex(pulsard.GraphError, "another table"):
            self.g.load(FILE + "#a", 4, table=table(2))

    def test_what_is_refused(self):
        for file, t, why in ((FILE + "#a", None, "table"), (FILE, table(1), "name"), (FILE + "#a", table(1)[:-8], "words"),
                             (FILE + "#a", "?", "base64"), ("MIX1.dsp#a", table(1), "not a table"),
                             (FILE + "#a b", table(1), "name"), (FILE + "#", table(1), "name")):
            with self.subTest(file=file, why=why), self.assertRaisesRegex(pulsard.GraphError, why):
                self.g.load(file, 3, table=t)
        self.assertEqual(self.sent(), [])

    def test_a_project_brings_it_back(self):
        self.g.load(FILE + "#mine", 3, "t", table=table(7))
        p = self.g.export_project()
        self.ops.clear()
        self.g.import_project(p)
        self.assertEqual(self.sent(), [words(7)])
        self.assertEqual([dict(m, id="") for m in self.g.export_project()["modules"]], [dict(m, id="") for m in p["modules"]])

    def test_the_installed_file_stays_as_it_is(self):
        self.g.load(FILE, 3)
        self.g.load(FILE + "#a", 4, table=table(1))
        self.g.load(FILE, 5)
        self.assertEqual(self.sent()[0], self.sent()[2])
        self.assertNotEqual(self.sent()[0], self.sent()[1])


if __name__ == "__main__":
    unittest.main()
