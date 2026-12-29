#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Load order of the modules of a SCOPE device. Needs no SCOPE files."""
import os
import sys
import unittest
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
import pulsard  # noqa: E402
import scope_device as sd  # noqa: E402


def order(modules, wires):
    return sd._topo({"modules": [{"key": k, "dsp_file": f} for k, f in modules],
                     "wires": [{"src_key": a, "dst_key": b} for a, b in wires]})


class LoadOrder(unittest.TestCase):
    # one pole of a filter: mix = input + part of the mix before, through the pair
    LOOP = [("mix", "s2a"), ("s2a", "a2s"), ("a2s", "gain"), ("gain", "mix"), ("mix", "out")]

    def test_feedback_pair_is_the_delay_of_its_loop(self):
        files = dict(s2a="FMS2A.dsp", a2s="FMA2S.dsp", gain="MIX1.dsp", mix="MIX2.dsp", out="MIX1.dsp")
        for keys in (list(files), list(files)[::-1], ["mix", "out", "s2a", "gain", "a2s"]):
            o = order([(k, files[k]) for k in keys], self.LOOP)
            self.assertEqual(sorted(o), sorted(files))
            at = o.index
            self.assertTrue(at("a2s") < at("gain") < at("mix") < at("s2a"), o)
            self.assertLess(at("mix"), at("out"))

    def test_nested_loops(self):
        files = [("a.s", "FMS2A.dsp"), ("a.a", "FMA2S.dsp"), ("b.s", "fms2a.dsp"), ("b.a", "fma2s.dsp"), ("m1", "MIX2.dsp"), ("m2", "MIX2.dsp")]
        o = order(files, [("m1", "a.s"), ("a.s", "a.a"), ("a.a", "m1"), ("m1", "m2"), ("m2", "b.s"), ("b.s", "b.a"), ("b.a", "m1")]).index
        self.assertTrue(o("a.a") < o("m1") < o("a.s") and o("b.a") < o("m1") < o("m2") < o("b.s"))

    def test_a_pair_outside_a_loop_keeps_its_order(self):
        o = order([("a2s", "FMA2S.dsp"), ("s2a", "FMS2A.dsp"), ("x", "MIX1.dsp")], [("x", "s2a"), ("s2a", "a2s")])
        self.assertEqual(o, ["x", "s2a", "a2s"])

    def test_a_loop_without_a_pair_still_loads(self):
        self.assertEqual(sorted(order([("a", "MIX1.dsp"), ("b", "MIX1.dsp")], [("a", "b"), ("b", "a")])), ["a", "b"])

    def test_a_program_can_tell(self):
        """Before, some filters oscillated at full level: a program may refuse to load them"""
        self.assertIs(pulsard.Graph.status(mock.MagicMock())["feedback_order"], True)


if __name__ == "__main__":
    unittest.main()
