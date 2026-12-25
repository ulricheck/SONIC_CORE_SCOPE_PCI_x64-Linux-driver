#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""SCOPE devices with a MIDI input, built on simulated cards. Needs the installed DSP modules and devices.
The simulated cards execute no DSP code; the licence stub only lets the loader run its normal path."""
import os
import sys
import unittest

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_boards as tb  # noqa: E402
import pulsard  # noqa: E402

DEVICES = "/var/lib/snd-pulsar/devices"
EZ, MINI, MKII, BIG = ("Synths/%s.dev" % n for n in ("EZSynth", "miniscope", "miniscope MKII", "MINIMAX"))
FX = "Effects/Mono/Dynamic"


class Lic:
    entries = []

    def find(self, seg_id):
        return self

    def unlock_values(self, seg_id):
        return 1, 2, None


@unittest.skipUnless(os.path.exists(os.path.join(DEVICES, EZ)), "needs the installed SCOPE devices")
class MidiDevices(unittest.TestCase):
    def graph(self, board="scope", licence=True):
        b, _, handles = tb.boot(board, pcm=True, rate=44100)
        g = pulsard.Graph(b, tb.DSP_DIR, 44100, handles)
        g.devices_dir = DEVICES
        g.midi_dsp = 2
        g.start_midi(2, client=False)
        if licence:
            g.set_licence(Lic())
        return g

    @staticmethod
    def inner(g, dev, name):
        return [g.nodes[n].mod for k, n in g.nodes[dev].dev["inner"].items() if k.split("/")[-1] == name]

    def test_whole_synth_sits_beside_the_midi_input(self):
        for board in ("scope", "pulsar2"):
            for file in (EZ, MINI, MKII):
                g = self.graph(board)
                dev = g.load_device(file)
                self.assertEqual({g.nodes[n].dsp for n in g.nodes[dev].dev["inner"].values()}, {2})
                self.assertEqual(g.nodes[dev].dev["dsps"], [2])

    def test_midi_reaches_the_note_input_without_leaving_the_dsp(self):
        g = self.graph()
        dev = g.load_device(EZ)
        sent, run = [], g.execute
        g.execute = lambda ops: (sent.extend(ops), run(ops))
        g.connect("pc_midi", 0, dev, g.nodes[dev].dev["in_names"].index("MIDI"))
        src = g.nodes["pc_midi"].mod
        out = src.seg_mod + src.cls.off_async_out(0)
        pads = {g.nodes[n].mod.seg_mod + g.nodes[n].mod.cls.off_input(i) for n, i in g._dst_eps(dev, 0)}
        self.assertEqual(len(pads), 1)
        self.assertEqual({(op[1], op[2]) for op in sent if op[0] == "set" and op[3] == out}, {(2, a) for a in pads})
        self.assertEqual({op[1] for op in sent}, {2})

    def test_moved_switches_leave_nothing_behind(self):
        for file in (EZ, MINI, MKII):
            g = self.graph()
            before = g.dsp_load()
            dev = g.load_device(file)
            switches = [q for q in g.nodes[dev].dev["params_list"] if any(t.get("kind") == "switch" for t in q["targets"])]
            self.assertGreater(len(switches), 1)
            seen = []
            for _ in range(2):              # the first round may reserve a value slot per input set for the first time
                for q in switches:
                    for v in (q["min"], q["max"], q["default"]):
                        g.set_param(dev, q["name"], v)
                seen.append(g.dsp_load())
            self.assertEqual(seen[0], seen[1], file)
            g.unload(dev)
            self.assertEqual(g.dsp_load(), before, file)

    def test_one_voice_unless_asked(self):
        g = self.graph()
        one = g.load_device(EZ)
        self.assertEqual([m.voices for m in self.inner(g, one, "Mixer 16")], [1])
        self.assertEqual(len(self.inner(g, one, "MM Osc 6")), 1)
        g.unload(one)
        two = g.load_device(EZ, voices=2)
        self.assertEqual([m.voices for m in self.inner(g, two, "MVC Easy 16")], [2])
        self.assertEqual(len(self.inner(g, two, "MM Osc 6#v1")), 1)
        with self.assertRaises(pulsard.GraphError):
            g.load_device(EZ, voices=0)

    def test_load_of_the_dsp_matches_the_plan(self):
        for file, voices in ((EZ, 1), (EZ, 2), (MINI, 1)):
            g = self.graph()
            before = g.dsp_load()[2]["cycles"]
            dev = g.load_device(file, voices=voices)
            self.assertEqual(g.dsp_load()[2]["cycles"] - before, g.nodes[dev].dev["plan"]["dsp_cycles"])

    def test_stored_tables_are_uploaded_and_the_tuning_is_left_alone(self):
        g = self.graph()
        sent = []
        run = g.execute
        g.execute = lambda ops: (sent.extend(ops), run(ops))
        dev = g.load_device(MINI)
        mvc, = self.inner(g, dev, "Midi Voice Control 162")
        self.assertEqual(sorted(mvc.tables), [6, 7])            # velocity, aftertouch; 1 = tuning, all zero in the file
        stored = {(t["key"].split("/")[-1], t["in"]): t["values"] for t in g.nodes[dev].dev["plan"]["tables"]}
        addr, n = mvc.tables[6]
        data = [op for op in sent if op[0] == "data" and op[2] == addr]
        self.assertEqual(data[0][3], [v & 0xFFFFFFFF for v in stored["Midi Voice Control 162", 6]])
        self.assertEqual(n, 128)

    def test_unload_gives_everything_back(self):
        for file in (EZ, MINI, MKII):
            g = self.graph()
            before = g.dsp_load()
            for _ in range(3):
                dev = g.load_device(file, voices=1)
                g.connect("pc_midi", 0, dev, 0)
                g.connect(dev, 0, "n2", 0)
                g.unload(dev)
                g.connect("n4", 0, "n2", 0)
            after = g.dsp_load()
            self.assertEqual(after, before)
            self.assertFalse([n for n in g.nodes.values() if not n.fixed])

    def test_too_big_or_elsewhere_is_refused_and_leaves_nothing(self):
        g = self.graph()
        before = g.dsp_load()
        with self.assertRaisesRegex(pulsard.GraphError, "one DSP"):
            g.load_device(BIG)
        with self.assertRaisesRegex(pulsard.GraphError, "one DSP"):
            g.load_device(EZ, voices=16)
        first = g.load_device(MINI)
        with self.assertRaisesRegex(pulsard.GraphError, "one DSP"):
            g.load_device(MINI, voices=2, dsp=2)
        g.unload(first)
        self.assertEqual(g.dsp_load(), before)

    def test_controller_filter_is_left_out_and_reads_as_zero(self):
        """M_C_IO7 needs setup messages from a SCOPE host script. Without them its outputs stay 0 and it only takes memory."""
        import scope_device as sd
        for file in (EZ, MINI, MKII):
            g = self.graph()
            full = sd.voice_plan(os.path.join(DEVICES, file), 1, tb.DSP_DIR)
            gone = {m["key"] for m in full["modules"] if m["dsp_file"] == "M_C_IO7.dsp"}
            self.assertEqual(len(gone), 1, file)
            dev = g.load_device(file)
            p, inner = g.nodes[dev].dev["plan"], g.nodes[dev].dev["inner"]
            self.assertEqual(set(inner), {m["key"] for m in full["modules"]} - gone)
            self.assertEqual([q["name"] for q in p["ports"]], [q["name"] for q in full["ports"]])
            for w in full["wires"]:
                if w["src_key"] in gone:
                    self.assertEqual(g.values[inner[w["dst_key"]], w["in"]], 0)
            out = g.nodes[dev].dev["out_names"].index("MIDI")
            with self.assertRaisesRegex(pulsard.GraphError, "MIDI output"):
                g.connect(dev, out, "n2", 0)

    def test_two_synths_side_by_side(self):
        for files in ((EZ, MINI), (MINI, EZ)):
            g = self.graph()
            before = g.dsp_load()
            devs = [g.load_device(f) for f in files]
            for d in devs:
                g.connect("pc_midi", 0, d, 0)
                for q in list(g.nodes[d].dev["params_list"]):
                    g.set_param(d, q["name"], q["max"])
            self.assertEqual(g.dsp_load()[2]["cycles"] - before[2]["cycles"], 265 + 480)
            g.unload(devs[0])
            self.assertEqual(g.wires[(devs[1], 0)], ("pc_midi", 0))
            g.unload(devs[1])
            self.assertEqual(g.dsp_load(), before)

    def test_synths_on_other_dsps_get_their_own_midi_input(self):
        g = self.graph()
        before = g.dsp_load()
        sent, run = [], g.execute
        g.execute = lambda ops: (sent.extend(ops), run(ops))
        devs = {d: g.load_device(MINI, dsp=d) for d in (2, 3, 9)}
        for n in devs.values():
            g.connect("pc_midi", 0, n, 0)
        for d, n in devs.items():
            self.assertEqual({g.nodes[x].dsp for x in g.nodes[n].dev["inner"].values()}, {d})
            self.assertEqual(g.wires[n, 0], ("pc_midi", 0))
            (reader, i), = g._dst_eps(n, 0)
            m = g.nodes[reader].mod
            pad = m.seg_mod + m.cls.off_input(i)
            word = [op for op in sent if op[0] == "set" and op[1:3] == (d, pad)][-1][3]
            src = g.midi_fifo.fifos[d].mod
            self.assertEqual((src.dsp, word), (d, src.seg_mod + src.cls.off_async_out(0)))
        self.assertEqual([n for n in g.status()["nodes"] if n["title"] == "PC MIDI In" and n["id"] != "pc_midi"], [])
        g.unload(devs[3])
        self.assertEqual(sorted(g.midi_fifo.fifos), [2, 9])
        g.disconnect(devs[9], 0)
        self.assertEqual(sorted(g.midi_fifo.fifos), [2])
        g.connect("pc_midi", 0, devs[9], 0)
        for d in (2, 9):
            g.unload(devs[d])
        self.assertEqual(g.dsp_load(), before)

    def test_notes_go_to_every_copy_and_never_into_a_removed_one(self):
        g = self.graph()
        a, b = g.load_device(EZ, dsp=2), g.load_device(EZ, dsp=5)
        for n in (a, b):
            g.connect("pc_midi", 0, n, 0)
        wrote, real = [], g.b.set_value
        g.b.set_value = lambda d, addr, v: (wrote.append((d, addr, v)), real(d, addr, v))
        g.midi_fifo.send([0x903C64])
        self.assertEqual(sorted({d for d, _, v in wrote if v == 0x903C64}), [2, 5])
        removed = g.midi_fifo.fifos[5]
        g.unload(b)
        del wrote[:]
        removed.send([0x803C00])            # the MIDI thread may still hold it
        g.midi_fifo.send([0x803C00])
        self.assertEqual({d for d, _, _ in wrote}, {2})

    def test_a_switch_keeps_the_synth_on_its_dsp(self):
        g = self.graph()
        dev = g.load_device(EZ, dsp=4)
        g.connect("pc_midi", 0, dev, 0)
        for v in (0, 1, 0):
            g.set_param(dev, "PW Man/LFO", v)
            self.assertEqual({g.nodes[x].dsp for x in g.nodes[dev].dev["inner"].values()}, {4})
        g._rebuild(g.nodes[dev])
        self.assertEqual({g.nodes[x].dsp for x in g.nodes[dev].dev["inner"].values()}, {4})
        self.assertEqual(sorted(g.midi_fifo.fifos), [2, 4])

    def test_without_a_wish_the_next_free_dsp_is_taken(self):
        g = self.graph()
        where = [g.nodes[g.load_device(MINI)].dsp for _ in range(5)]
        self.assertEqual(where[:2], [2, 2])
        self.assertTrue(2 not in where[2:] and 0 not in where and 1 not in where, where)

    def test_a_dsp_without_memory_is_skipped(self):
        g = self.graph()
        room = g.dsp_load()[2]["dm_free"] - 500
        block = g.rack.dsp[2].dm.alloc(room)
        before = g.dsp_load()
        dev = g.load_device(EZ)
        self.assertEqual(g.nodes[dev].dev["dsps"], [3])
        with self.assertRaises(Exception):
            g.load_device(EZ, dsp=2)            # a wish is not changed
        g.unload(dev)
        self.assertEqual(g.dsp_load(), before)
        g.rack.dsp[2].dm.free(block)

    def test_heap_goes_back_to_an_earlier_state(self):
        import pulsar_modules as pm
        h = pm.Heap(0x100, 20000)
        got = [h.alloc(5) for _ in range(3000)]
        for a in got[::3]:
            h.free(a)
        shared = h.alloc_fixed(got[1], 5)
        self.assertEqual(shared, got[1])
        state, twin = h.save(), pm.Heap(0x100, 20000)
        twin.restore(state)
        for a in got[1::3]:
            h.free(a)
        h.alloc(4000)
        h.restore(state)
        self.assertEqual(h.save(), state)
        tail = [[x.alloc(n) for n in (3, 5, 11, 900)] for x in (h, twin)]
        self.assertEqual(tail[0], tail[1])

    def test_licence_is_asked_for_everything_in_the_file(self):
        import pulsar_license as plic
        import pulsar_modules as pm
        self.assertFalse(plic.needs_unlock(pm.ModuleClass(os.path.join(tb.DSP_DIR, "M_C_IO7.dsp"))))
        g, asked = self.graph(), []
        check = g.unlicensed
        g.unlicensed = lambda p: (asked.append({m["dsp_file"] for m in p["modules"]}), check(p))[1]
        g.load_device(EZ)
        self.assertTrue(asked)
        for files in asked:
            self.assertIn("M_C_IO7.dsp", files)

    def test_licence_is_still_needed(self):
        g = self.graph(licence=False)
        with self.assertRaisesRegex(pulsard.GraphError, "licence"):
            g.load_device(EZ)

    def test_every_control_can_be_moved(self):
        for file, voices in ((EZ, 2), (MINI, 1), (MKII, 1)):
            g = self.graph()
            dev = g.load_device(file, voices=voices)
            for q in list(g.nodes[dev].dev["params_list"]):
                lo, hi = (q["val_min"], q["val_max"]) if q.get("min") is None else (q["min"], q["max"])
                for v in (lo, hi, q.get("default")):
                    if v is not None:
                        g.set_param(dev, q["name"], v)
            self.assertEqual(g.nodes[dev].dev["dsps"], [2], file)
            self.assertEqual({m.voices for m in self.inner(g, dev, "Mixer 16")}, {voices})

    def test_control_that_appears_with_a_switch_reports_its_default(self):
        g = self.graph()
        a = g.load_device(EZ)
        self.assertNotIn("PW Width Pot", g.nodes[a].dev["params"])
        g.set_param(a, "PW Man/LFO", 0)
        self.assertEqual(g.nodes[a].dev["params"]["PW Width Pot"], 2147483647.0)
        g.set_param(a, "PW Width Pot", 5)
        for v in (1, 0):
            g.set_param(a, "PW Man/LFO", v)
        self.assertEqual(g.nodes[a].dev["params"]["PW Width Pot"], 5)

    def test_project_keeps_the_voices(self):
        g = self.graph()
        dev = g.load_device(EZ, voices=2)
        g.connect("pc_midi", 0, dev, 0)
        prj = g.export_project()
        h = self.graph()
        r = h.import_project(prj)
        self.assertEqual(r["errors"], [])
        new = r["ids"][dev]
        self.assertEqual([m.voices for m in self.inner(h, new, "Mixer 16")], [2])
        self.assertEqual(h.wires[(new, 0)], ("pc_midi", 0))

    def test_effects_are_loaded_as_before(self):
        g = self.graph()
        f = sorted(x for x in os.listdir(os.path.join(DEVICES, FX)) if x.endswith(".dev"))[0]
        dev = g.load_device(os.path.join(FX, f))
        self.assertNotIn("voices", g.nodes[dev].dev["plan"])
        with self.assertRaisesRegex(pulsard.GraphError, "voices"):
            g.load_device(os.path.join(FX, f), voices=2)

    def test_list_offers_what_fits(self):
        row = pulsard._survey_one(os.path.join(DEVICES, EZ), tb.DSP_DIR, DEVICES)
        self.assertEqual((row["midi"], row["cycles"], row["voices_max"]), (True, 265, 16))
        big = pulsard._survey_one(os.path.join(DEVICES, BIG), tb.DSP_DIR, DEVICES)
        g = self.graph()
        g._pc_delay_ok = True
        g._devices = [row, big]
        self.assertEqual([r["name"] for r in g._devices_usable()], ["EZSynth"])


if __name__ == "__main__":
    unittest.main()
