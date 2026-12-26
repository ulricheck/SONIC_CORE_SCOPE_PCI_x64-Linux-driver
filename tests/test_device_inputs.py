#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Inputs of modules inside a SCOPE device that a program may drive (load_device "open"), on simulated cards.
Needs the installed DSP modules and devices."""
import os
import sys
import unittest

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_midi_devices as md  # noqa: E402
import pulsard  # noqa: E402

EZ, MINI = md.EZ, md.MINI
OSC, PEG, AEG, PM = ("EZSynth/Layout/" + n for n in ("MM Osc 6", "ADSR Pitch EG 5", "ADSR EG 5", "PM 2 R5"))
MVC, LIC = "EZSynth/Layout/MVC Easy 16", "EZSynth/  Synthesizer Package I"
OPEN = [{"name": "V/OCT", "to": [[OSC, 0]]}, {"name": "GATE", "to": [[PEG, 0], [AEG, 0]]}, {"name": "CUTOFF", "to": [[PM, 1 + 1]]}]


@unittest.skipUnless(os.path.exists(os.path.join(md.DEVICES, EZ)), "needs the installed SCOPE devices")
class DeviceInputs(unittest.TestCase):
    graph = md.MidiDevices.graph

    def setUp(self):
        self.g = self.graph()
        self.pad, run = {}, self.g.execute          # what was written last to each address

        def execute(ops):
            for op in ops:
                if op[0] == "set":
                    self.pad[op[1], op[2]] = op[3]
            return run(ops)
        self.g.execute = execute
        self.before = self.g.dsp_load()

    def load(self, file=EZ, opened=OPEN, **kw):
        dev = self.g.load_device(file, 5, open=opened, **kw)
        self.g.connect("pc_midi", 0, dev, 0)
        return dev

    def reads(self, dev, key, i):
        m = self.g.nodes[self.g.nodes[dev].dev["inner"][key]].mod
        return self.pad.get((m.dsp, m.seg_mod + m.cls.off_input(i)))

    def out(self, nid, k, sync):
        m = self.g.nodes[nid].mod
        return m.seg_mod + (m.cls.off_sync_out(k) if sync else m.cls.off_async_out(k))

    def gate(self, title="gate"):
        return self.g.load("ASYNADD.dsp", 5, title)

    def test_ports_come_after_those_of_the_device(self):
        dev = self.load()
        n = self.g.nodes[dev].describe()
        self.assertEqual([(q["name"], q["sync"]) for q in n["inputs"]],
                         [("MIDI", False), ("V/OCT", True), ("GATE", False), ("CUTOFF", True)])
        self.assertEqual(n["file"], EZ)
        self.assertIs(self.g.status()["device_inputs"], True)

    def test_without_a_wire_the_device_is_as_before(self):
        a, b = self.load(), self.g.load_device(EZ, 4)
        for key, i in ((OSC, 0), (PEG, 0), (AEG, 0)):
            self.assertIsNotNone(self.reads(a, key, i))
        self.assertEqual(self.g.nodes[a].dev["plan"]["wires"], self.g.nodes[b].dev["plan"]["wires"])

    def test_a_wire_takes_over_and_gives_back(self):
        dev = self.load()
        own = {k: self.reads(dev, *k) for k in ((OSC, 0), (PEG, 0), (AEG, 0))}
        osc, gate = self.g.load("GPM2CFR5.dsp", 5), self.gate()
        self.g.connect(osc, 0, dev, 1)
        self.g.connect(gate, 0, dev, 2)
        self.assertEqual(self.reads(dev, OSC, 0), self.out(osc, 0, True))
        self.assertEqual([self.reads(dev, k, 0) for k in (PEG, AEG)], [self.out(gate, 0, False)] * 2)
        self.g.disconnect(dev, 1)
        self.assertEqual(self.reads(dev, OSC, 0), own[OSC, 0])
        self.g.unload(gate)                           # its wire goes with it
        self.assertEqual([self.reads(dev, k, 0) for k in (PEG, AEG)], [own[PEG, 0], own[AEG, 0]])
        self.g.unload(dev)
        self.g.unload(osc)
        self.assertEqual(self.g.dsp_load(), self.before)

    def test_an_unused_input_falls_silent_again(self):
        dev = self.load()
        lfo = self.g.load("TINYLFO.dsp", 5)
        before = self.reads(dev, PM, 2)
        self.g.connect(lfo, 0, dev, 3)
        self.assertEqual(self.reads(dev, PM, 2), self.out(lfo, 0, True))
        self.g.disconnect(dev, 3)
        self.assertNotEqual(self.reads(dev, PM, 2), self.out(lfo, 0, True))
        self.assertTrue(before is None or self.reads(dev, PM, 2) == before)

    def test_switches_and_a_rebuild_keep_both_kinds(self):
        dev = self.load()
        osc = self.g.load("GPM2CFR5.dsp", 5)
        self.g.connect(osc, 0, dev, 1)
        for again in (lambda: [self.g.set_param(dev, "PW Man/LFO", v) for v in (0, 1)],
                      lambda: [self.g.set_param(dev, "Power On/Off", v) for v in (0, 1)],
                      lambda: self.g._rebuild(self.g.nodes[dev])):
            again()
            self.assertEqual(self.reads(dev, OSC, 0), self.out(osc, 0, True))
            mvc = self.g.nodes[dev].dev["inner"][MVC]
            own = next(w["out"] for w in self.g.nodes[dev].dev["plan"]["wires"] if (w["dst_key"], w["in"]) == (PEG, 0))
            self.assertEqual(self.reads(dev, PEG, 0), self.out(mvc, own, False))

    def test_refused(self):
        for what, opened in {"licence": [{"name": "A", "to": [[LIC, 0]]}],
                             "licence ": [{"name": "A", "to": [["EZSynth/Layout/Mix1", 1]]}],      # fed by it
                             "control": [{"name": "A", "to": [[PM, 0]]}],                          # the cutoff knob
                             "no module": [{"name": "A", "to": [["EZSynth/Layout/Nothing", 0]]}],
                             "no input": [{"name": "A", "to": [[OSC, 4]]}],
                             "same kind": [{"name": "A", "to": [[OSC, 0], [PEG, 0]]}],
                             "already": [{"name": "MIDI", "to": [[OSC, 0]]}],
                             "already ": [{"name": "A", "to": [[OSC, 0]]}, {"name": "B", "to": [[OSC, 0]]}],
                             "already  ": [{"name": "A", "to": [[MVC, 0]]}],
                             "names": [{"name": "A", "to": []}], "names ": [{"to": [[OSC, 0]]}], "names  ": "V/OCT"}.items():
            with self.assertRaisesRegex(pulsard.GraphError, what.strip(), msg=str(opened)):
                self.g.load_device(EZ, 5, open=opened)
            self.assertEqual(self.g.dsp_load(), self.before)
        with self.assertRaisesRegex(pulsard.GraphError, "one voice"):
            self.g.load_device(EZ, 5, voices=2, open=OPEN)

    def test_licence_is_still_needed(self):
        g = self.graph(licence=False)
        with self.assertRaisesRegex(pulsard.GraphError, "licence"):
            g.load_device(EZ, 5, open=OPEN)

    def test_project_keeps_them(self):
        dev = self.load()
        osc = self.g.load("GPM2CFR5.dsp", 5)
        self.g.connect(osc, 0, dev, 1)
        h = self.graph()
        r = h.import_project(self.g.export_project())
        self.assertEqual(r["errors"], [])
        self.assertEqual(h.wires[r["ids"][dev], 1], (r["ids"][osc], 0))

    def test_three_oscillators_at_once(self):
        k = "miniscope/Layout/Pitch Modulator 2CF R5"
        dev = self.load(MINI, [{"name": "V/OCT", "to": [[k + "'" * i, 0] for i in range(3)]}])
        osc = self.g.load("GPM2CFR5.dsp", 5)
        self.g.connect(osc, 0, dev, 1)
        self.assertEqual({self.reads(dev, k + "'" * i, 0) for i in range(3)}, {self.out(osc, 0, True)})


if __name__ == "__main__":
    unittest.main()
