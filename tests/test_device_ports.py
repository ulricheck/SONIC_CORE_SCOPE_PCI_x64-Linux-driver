#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""A switch of a device can take one of its inputs away (Mono). Everybody goes on with it. Simulated cards, installed SCOPE devices."""
import glob
import os
import sys
import unittest

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_boards as tb  # noqa: E402,F401
import test_midi_devices as md  # noqa: E402
import pulsar_delay  # noqa: E402

NAME, SWITCH = "Pitch Shifter S", "Mono (use left input)"
FILE = next(iter(glob.glob(os.path.join(md.DEVICES, "**", NAME + ".dev"), recursive=True)), None)


@unittest.skipUnless(FILE, "needs the installed SCOPE devices")
class Ports(unittest.TestCase):
    graph = md.MidiDevices.graph

    def setUp(self):
        pulsar_delay._SIM["slots"].clear()
        self.g = self.graph("scope")
        self.before = len(self.g.nodes)
        self.dev = self.g.load_device(os.path.relpath(FILE, md.DEVICES))
        self.tone = self.g.load("MMOSC6.dsp", 3)
        self.names = [i["name"] for i in self.g.nodes[self.dev].inputs()]
        for i in range(len(self.names)):
            self.g.connect(self.tone, 0, self.dev, i)

    def addresses(self, name):
        """Where the parts behind an input read"""
        return [self.g.nodes[k].mod.inputs[i] for k, i in self.g._dst_eps(self.dev, self.names.index(name))]

    def test_status_with_the_input_gone(self):
        self.g.set_param(self.dev, SWITCH, 1)
        n = next(x for x in self.g.status()["nodes"] if x["id"] == self.dev)
        self.assertEqual([(i["index"], i["name"], i["sync"]) for i in n["inputs"]], [(k, s, True) for k, s in enumerate(self.names)])
        self.assertEqual(self.g._dst_eps(self.dev, self.names.index("InR")), [])

    def test_the_wire_comes_back_with_the_input(self):
        first = self.addresses("InR")
        for v in (1, 0, 1, 0):
            self.g.set_param(self.dev, SWITCH, v)
        self.assertTrue(first)
        self.assertEqual(self.addresses("InR"), first)

    def test_wires_and_unloading_with_the_input_gone(self):
        self.g.set_param(self.dev, SWITCH, 1)
        i = self.names.index("InR")
        self.g.disconnect(self.dev, i)
        self.g.connect(self.tone, 0, self.dev, i)                       # waits for the input
        self.g.unload(self.tone)
        self.g.unload(self.dev)
        self.g.status()
        self.assertEqual(len(self.g.nodes), self.before)


if __name__ == "__main__":
    unittest.main()
