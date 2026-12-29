#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""A device that needs more than one DSP: parts joined by a control wire stay on one. Simulated cards, installed SCOPE devices."""
import glob
import os
import sys
import unittest

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_boards as tb  # noqa: E402
import test_midi_devices as md  # noqa: E402
import pulsar_delay  # noqa: E402
import pulsard  # noqa: E402


def find(name):
    return next(iter(glob.glob(os.path.join(md.DEVICES, "**", name + ".dev"), recursive=True)), None)


FIT_BOTH = "SC-Ambience", "SC-Inverse"       # the other two have too many wires for the SCOPE SP, whose blocks end earlier


@unittest.skipUnless(find("SC-Plate"), "needs the installed SCOPE devices")
class ControlWires(unittest.TestCase):
    graph = md.MidiDevices.graph

    def parted(self, g, dev):
        """Control wires between two DSPs, and how many DSPs the device is on"""
        n = g.nodes[dev]
        at = {k: g.nodes[i] for k, i in n.dev["inner"].items()}
        bad = [w for w in n.dev["plan"]["wires"] if w["src_key"] in at and w["dst_key"] in at and at[w["src_key"]].mod and at[w["dst_key"]].mod
               and w["out"] < at[w["src_key"]].mod.cls.numAsyncOut and at[w["src_key"]].dsp != at[w["dst_key"]].dsp]
        return len(bad), len({x.dsp for x in at.values() if x.mod})

    def load(self, name, board, busy=()):
        pulsar_delay._SIM["slots"].clear()                              # a new card has all of them
        g = self.graph(board)
        real = g._dsp_cycles
        g._dsp_cycles = lambda d: real(d) + (busy[d % len(busy)] if busy else 0)
        return g, g.load_device(os.path.relpath(find(name), md.DEVICES))

    def test_large_effects_on_an_empty_card(self):
        for name in ("SC-Chorus-Delay", "SC-Ambience", "SC-Inverse", "SC-Plate"):
            for board in ("scope", "pulsar2") if name in FIT_BOTH else ("pulsar2",):
                with self.subTest(name=name, board=board):
                    bad, dsps = self.parted(*self.load(name, board))
                    self.assertEqual(bad, 0)
                    self.assertGreater(dsps, 1)

    def test_its_outputs_can_go_to_other_dsps(self):                      # else it loads and nobody can hear it
        for name in ("SC-Chorus-Delay", *FIT_BOTH, "Hexa Chorus S", "Pitch Shifter S"):
            for board in ("scope", "pulsar2") if name != "SC-Chorus-Delay" else ("pulsar2",):
                with self.subTest(name=name, board=board):
                    g, dev = self.load(name, board)
                    used = {g.nodes[i].dsp for i in g.nodes[dev].dev["inner"].values()} - {None}
                    for i, o in enumerate(g.nodes[dev].outputs()):
                        if o["sync"]:
                            for d in {min(set(range(len(g.rack.dsp))) - used, default=0), min(used)}:
                                g.connect(dev, i, g.load("2NIX.dsp", d), 0)

    def test_refused_if_its_output_would_reach_no_other_dsp(self):        # it fitted, but with its output on a DSP whose slots it had all taken
        with self.assertRaisesRegex(pulsard.GraphError, "its wires to other DSPs"):
            self.load("SC-Chorus-Delay", "scope")

    def test_effects_on_a_busy_card(self):                               # they would fit on one DSP, but none has the room
        for name in ("GRAPHEQ M", "PSY Q", "MasterVerb Pro", "AutoWah S"):
            for busy in ((700, 500, 800, 600), (900, 750, 850)):
                with self.subTest(name=name, busy=busy):
                    bad, dsps = self.parted(*self.load(name, "scope", busy))
                    self.assertEqual(bad, 0)

    def test_a_group_that_fits_nowhere_is_refused(self):
        g = self.graph("pulsar2")
        g._dsp_cycles = lambda d: 1015
        with self.assertRaises(pulsard.GraphError):
            g.load_device(os.path.relpath(find("SC-Plate"), md.DEVICES))
        self.assertFalse([n for n in g.nodes.values() if n.kind == "device"])


if __name__ == "__main__":
    unittest.main()
