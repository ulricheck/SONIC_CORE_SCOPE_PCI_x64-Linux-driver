#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Board types in simulation. Needs the imported DSP files, no card:  python3 tests/test_boards.py"""
import argparse
import contextlib
import io
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools"))
import pulsar_boards as boards  # noqa: E402
import pulsar_loader as pl  # noqa: E402
import pulsar_modules as pm  # noqa: E402
import pulsar_license as plic  # noqa: E402
import pulsar_midi  # noqa: E402
import pulsard  # noqa: E402
import sc_decode  # noqa: E402

DSP_DIR = os.environ.get("PULSAR_DSP_DIR") or "/var/lib/snd-pulsar/dsp"


class NoHardware:
    def __init__(self, path):
        raise AssertionError("a test tried to open " + path)


pl.Bar = NoHardware


def boot(board, bar=None, **kw):
    a = argparse.Namespace(dry_run=True, log=os.devnull, resource=None, dsp_dir=DSP_DIR, verbose=False, board=board,
                           bus_master=True, irq=True, no_finish=False, rate=48000, clock="internal", pcm=False,
                           tone=None, volume=-30.0, monitor=None)
    vars(a).update(kw)
    with contextlib.redirect_stdout(io.StringIO()):
        return pl.boot_card(a, bar)


def os_word(path, name):
    """Preset value of a 32-bit variable of an OS image."""
    obj, _ = sc_decode.load(path)
    addr = next(s.value for s in obj.symbols if s.name == name and s.scnum > 0)
    for s in obj.sections:
        if s.space != "PM" and s.size > 0 and s.vaddr <= addr < s.vaddr + s.size // s.wordsize:
            o = (addr - s.vaddr) * s.wordsize
            return int.from_bytes(s.data[o:o + 4], "big")
    raise KeyError(name)


class FakeCard:
    """A card that is not simulated, as far as Board can tell; records writes."""

    def __init__(self, board_id):
        self.board_id, self.writes = board_id, []

    def rd(self, idx):
        return self.board_id << 8 if idx == 0 else 0

    def wr(self, idx, val):
        self.writes.append((idx, val))


class Types(unittest.TestCase):
    def test_id_selects_the_type(self):
        self.assertIs(boards.from_raw_id(0x4600), boards.PULSAR2)
        self.assertIs(boards.from_raw_id(0x0200), boards.SCOPE)
        self.assertIsNone(boards.from_raw_id(0x0300))

    def test_images_agree_with_the_table(self):
        for t in (boards.PULSAR2, boards.SCOPE):
            for d in range(t.num_dsp):
                p = t.os_image(DSP_DIR, d)
                self.assertEqual(os_word(p, "numDSP"), t.num_dsp, p)
                self.assertIn(os_word(p, "dspID"), (d, 15), p)      # 15 = generic image, the loader sets the id

    def test_scope_uses_the_images_sim2k_picks(self):
        self.assertEqual([os.path.basename(boards.SCOPE.os_image("", d)) for d in range(14)],
                         ["scopeos0.21k", "scopeos.21k", "scopeos2.21k"] + ["scopeos.21k"] * 11)

    def test_helper_dsps_have_the_code_they_need(self):
        for t in (boards.PULSAR2, boards.SCOPE):
            names = lambda d: {s.name for s in sc_decode.load(t.os_image(DSP_DIR, d))[0].symbols if s.scnum > 0}
            self.assertLessEqual({"ucInit", "ucCmdOut", "ucMagicDest"}, names(t.uc_dsp))
            self.assertLessEqual({"setSyncPlate", "syncPlateFound"}, names(t.sync_dsp))


class ProbedCard(pl.SimBar):
    """Answers GetValue like running DSPs: first the DSP number, then (DSP0 only) the plate id."""

    def __init__(self, board, plate=3, dead=None):
        self.trace, self.status, self.board_id = io.StringIO(), 0, board.board_id
        super().__init__(self.trace, board)
        self.plate, self.dead, self.asked = plate, dead, [0] * 16

    def rd(self, idx):
        if idx == 0:
            return (self.board_id << 8) | self.status
        d, odd = divmod(idx - pl.SRAM - pl.ACK_BASE, 2)
        if 0 <= d < self.num_dsp and odd:
            self.asked[d] += 1
            return d if self.asked[d] == 1 else self.plate
        return 0 if d == self.dead and not odd else super().rd(idx)

    def writes(self, reg):
        return [int(l.split()[2], 16) for l in self.trace.getvalue().splitlines() if l.startswith("W %06x " % (4 * reg))]


class Probe(unittest.TestCase):
    def probe(self, card, resource="/dev/snd/given"):
        out = io.StringIO()
        a = argparse.Namespace(resource=resource, dry_run=False, log=None, dsp_dir=DSP_DIR, verbose=False)
        with contextlib.redirect_stdout(out):
            rc = pl.cmd_probe(a, card)
        return rc, out.getvalue()

    def test_reports_dsps_and_plate(self):
        rc, text = self.probe(ProbedCard(boards.SCOPE))
        self.assertEqual(rc, 0, text)
        self.assertIn("14 of 14 DSPs", text)
        self.assertIn("PPlatePlus", text)

    def test_leaves_plate_interrupts_and_host_memory_alone(self):
        card = ProbedCard(boards.SCOPE)
        self.probe(card)
        self.assertFalse([v for v in card.writes(5) if v & 0xD00], "plate config line toggled")
        self.assertFalse([v for v in card.writes(1) if v], "block interrupt enabled")
        self.assertFalse([v for v in card.writes(0) if v & 0x80], "bus master enabled")

    def test_silent_dsp_fails_without_asking_for_the_plate(self):
        card = ProbedCard(boards.SCOPE, dead=9)
        rc, text = self.probe(card)
        self.assertEqual(rc, 1)
        self.assertIn("13 of 14 DSPs", text)
        self.assertEqual(card.asked[0], 1)

    def test_needs_an_explicit_device(self):
        card = ProbedCard(boards.SCOPE)
        with self.assertRaisesRegex(pl.LoaderError, "--resource"):
            self.probe(card, None)
        self.assertEqual(card.trace.getvalue(), "")


class Peek(unittest.TestCase):
    """Questions to DSPs that already run."""

    def peek(self, card, resource="/dev/snd/given", dsps=range(14)):
        out = io.StringIO()
        a = argparse.Namespace(resource=resource, dry_run=False, log=None, dsp_dir=DSP_DIR, verbose=False,
                               dsp=list(dsps), sym=["dspID"], repeat=1)
        with contextlib.redirect_stdout(out):
            rc = pl.cmd_peek(a, card)
        return rc, out.getvalue()

    def test_asks_an_untested_card_without_resetting_it(self):
        card = ProbedCard(boards.SCOPE)
        rc, text = self.peek(card)
        self.assertFalse(rc)
        self.assertEqual(text.count("dspID"), 14, text)
        written = {int(l.split()[1], 16) for l in card.trace.getvalue().splitlines()}
        self.assertEqual({a for a in written if a < 0x80000}, {0x0C})      # only the FIFO write index

    def test_goes_on_after_a_silent_dsp(self):
        rc, text = self.peek(ProbedCard(boards.SCOPE, dead=9))
        self.assertEqual(rc, 1)
        self.assertEqual(text.count("= 0x"), 13, text)
        self.assertRegex(text, "DSP9: .*timeout")

    def test_untested_card_must_be_named(self):
        card = ProbedCard(boards.SCOPE)
        with self.assertRaises(pl.LoaderError):
            self.peek(card, None)
        self.assertEqual(card.trace.getvalue(), "")


class Counter(unittest.TestCase):
    def test_rate_survives_the_wrap_at_15_bits(self):
        class Clock:
            def __init__(self, hz):
                self.hz = hz

            def rd(self, idx):
                return int(time.monotonic() * self.hz) & 0x7FFF

        for hz in (44100, 48000, 96000):
            self.assertAlmostEqual(pl.count_rate(Clock(hz), 0.8), hz, delta=hz * 0.01)


class ClockSource(unittest.TestCase):
    """The card follows another clock, or goes back to its own when that clock does not run."""

    def card(self, name="pulsar2", runs=lambda b: True):
        b, _, _ = boot(name)
        b.words = []
        write = b.write_audio_cfg

        def record(cfg, *a):
            b.words.append((cfg, b.shadow[5] & 0x1001, bool(b.shadow[0] & 0x10)))
            write(cfg, *a)
        b.write_audio_cfg = record
        b.clock_runs = lambda: runs(b)
        b.count_clock = lambda: 48000.0
        return b

    def switch(self, b, source):
        with contextlib.redirect_stdout(io.StringIO()):
            return b.clock_source(source, 48000)

    def test_bus_clock_bypasses_the_plate(self):
        for name in ("pulsar2", "scope"):
            b = self.card(name)
            r = self.switch(b, "bus")
            self.assertEqual((r["source"], r["running"]), ("bus", True))
            self.assertEqual(b.words, [(0x484, 0x1000, False)])          # written while the clock is stopped
            self.assertEqual(b.shadow[5] & 0x1001, 0x1000)
            self.assertTrue(b.shadow[0] & 0x10)                          # and started again

    def test_word_clock(self):
        b = self.card()
        self.assertEqual(self.switch(b, "word")["source"], "word")
        self.assertEqual(b.words, [(0x403, 0, False)])

    def test_way_back_sends_no_setup_messages(self):
        """On both cards the rate setup stopped the DSPs of a running card, the plain switch never did."""
        b = self.card()
        self.switch(b, "word")
        b.sysmsg = None
        self.assertTrue(self.switch(b, "internal")["running"])

    def test_own_clock_at_the_rate_of_the_daemon(self):
        b = self.card()
        with contextlib.redirect_stdout(io.StringIO()):
            b.clock_source("internal", 44100)
        self.assertEqual(b.words, [(0x404, 0, False)])

    def test_dead_source_returns_to_the_own_clock(self):
        b = self.card(runs=lambda b: not b.shadow[5] & 0x1000)
        r = self.switch(b, "bus")
        self.assertEqual((r["source"], r["running"], r["tried"]), ("internal", True, "bus"))
        self.assertEqual(b.words[-1][:2], (0x402, 0))
        self.assertTrue(b.shadow[0] & 0x10)

    def test_silent_dsp_counts_as_a_dead_source(self):
        def runs(b):
            if b.shadow[5] & 0x1000:
                raise pl.LoaderError("timeout")
            return True
        self.assertEqual(self.switch(self.card(runs=runs), "bus")["source"], "internal")

    def test_error_while_switching_returns_to_the_own_clock(self):
        b = self.card()
        resync = b.resync_clock

        def fail():
            if b.shadow[5] & 0x1000:
                raise pl.LoaderError("fifo stuck")
            resync()
        b.resync_clock = fail
        r = self.switch(b, "bus")
        self.assertEqual((r["source"], r["tried"]), ("internal", "bus"))
        self.assertEqual(b.shadow[5] & 0x1000, 0)

    def test_card_that_stays_dead_is_reported(self):
        self.assertFalse(self.switch(self.card(runs=lambda b: False), "bus")["running"])

    def test_back_to_the_own_clock(self):
        b = self.card()
        self.switch(b, "bus")
        self.assertEqual(self.switch(b, "internal")["source"], "internal")
        self.assertEqual(b.words[-1][:2], (0x402, 0))

    def test_unknown_source_changes_nothing(self):
        b = self.card()
        self.assertRaises(pl.LoaderError, self.switch, b, "adat")
        self.assertEqual(b.words, [])

    def test_daemon_needs_permission(self):
        b, _, handles = boot("pulsar2", pcm=True)
        g = pulsard.Graph(b, DSP_DIR, 48000, handles)
        self.assertRaises(pulsard.GraphError, g.clock, "bus")
        g.clock_tests = True
        b.clock_source = lambda s, r: {"source": s, "rate": r}
        self.assertEqual(g.clock("bus"), {"source": "bus", "rate": 48000})


class Find(unittest.TestCase):
    def test_skips_cards_that_cannot_be_booted(self):
        with tempfile.TemporaryDirectory() as root:
            for n, pci_id in ((0, None), (1, "0x0200"), (2, "0x0600")):
                pci = os.path.join(root, "pci%d" % n)
                os.makedirs(os.path.join(pci, "card"))
                os.makedirs(os.path.join(root, "class", "hwC%dD0" % n))
                os.symlink(os.path.join(pci, "card"), os.path.join(root, "class", "hwC%dD0" % n, "device"))
                for f, v in (("vendor", "0x14b5" if pci_id else "0x8086"), ("device", pci_id or "0x1234")):
                    with open(os.path.join(pci, f), "w") as h:
                        h.write(v + "\n")
            self.assertEqual(pl.find_hwdep(os.path.join(root, "class")), "/dev/snd/hwC2D0")
            os.rename(os.path.join(root, "class", "hwC2D0"), os.path.join(root, "gone"))
            self.assertIsNone(pl.find_hwdep(os.path.join(root, "class")))


class Boot(unittest.TestCase):
    def test_scope_boots_all_dsps(self):
        b, ok, _ = boot("scope")
        self.assertTrue(ok)
        self.assertEqual((b.type, len(b.syms), b.state), (boards.SCOPE, 14, [2] * 14))

    def test_scope_sets_the_async_fifo_limit(self):
        seen = []
        orig = pl.Board.set_value
        pl.Board.set_value = lambda b, dsp, addr, val: (seen.append((dsp, addr, val)), orig(b, dsp, addr, val))[1]
        try:
            for name, want in (("scope", 14), ("pulsar2", 0)):
                seen.clear()
                b, _, _ = boot(name)
                hits = {(d, v) for d, a, v in seen if a == b.syms[d]["fifoFulSize"]}
                self.assertEqual(hits, {(d, 0x39) for d in range(want)})
        finally:
            pl.Board.set_value = orig

    def test_pulsar2_stays_the_default(self):
        b, ok, _ = boot(None)
        self.assertTrue(ok)
        self.assertEqual((b.type, len(b.syms)), (boards.PULSAR2, 6))

    def test_untested_type_is_refused_on_a_card(self):
        card = FakeCard(boards.SCOPE.board_id)
        with self.assertRaisesRegex(pl.LoaderError, "simulation"):
            boot(None, dry_run=False, bar=card)
        self.assertEqual(card.writes, [])

    def test_untested_type_boots_when_asked_for_by_name(self):
        ask = dict(dry_run=False, untested=True, bus_master=False, irq=False)
        card = ProbedCard(boards.SCOPE, plate=2)
        with self.assertRaisesRegex(pl.LoaderError, "simulation"):
            boot(None, bar=card, **ask)
        self.assertEqual(card.trace.getvalue(), "")
        card.status = 0x20 | 1                          # clock stopped, ring at DSP 1
        b, ok, _ = boot(None, bar=card, resource="/dev/snd/given", **ask)
        self.assertTrue(ok)
        self.assertEqual(b.plate_rate, 48000)
        self.assertFalse([v for v in card.writes(1) if v], "block interrupt enabled")
        self.assertFalse([v for v in card.writes(0) if v & 0x80], "bus master enabled")

    def test_audio_graph_needs_a_p_plate(self):
        ask = dict(dry_run=False, untested=True, resource="/dev/snd/given", pcm=True)
        for plate, good in ((2, True), (3, True), (0x19, True), (4, False), (0x3F, False)):
            card = ProbedCard(boards.SCOPE, plate=plate)
            card.status = 0x20 | 1
            if good:
                self.assertIn("ano", boot(None, bar=card, **ask)[2])
                continue
            with self.assertRaisesRegex(pl.LoaderError, "I/O plate"):
                boot(None, bar=card, **ask)

    def test_playback_memory_is_cleared_before_it_can_be_heard(self):
        for name in ("pulsar2", "scope"):
            bar = pl.SimBar(io.StringIO(), boards.TYPES[name])
            windows = [pl.SRAM + 0x80 * s + k for s in pl.PLAY_SLOTS for k in range(0x80)]
            for w in windows:
                bar.w[w] = 0x5EADBEEF                      # power-on content
            dirty = []
            orig = pm.execute
            pm.execute = lambda b, ops: (dirty.append(any(bar.w[w] for w in windows)), orig(b, ops))[1]
            try:
                boot(name, bar=bar, pcm=True)
            finally:
                pm.execute = orig
            self.assertTrue(dirty)
            self.assertFalse(any(dirty))

    def test_unknown_id_is_refused(self):
        card = FakeCard(3)
        with self.assertRaisesRegex(pl.LoaderError, "board id 3"):
            boot(None, dry_run=False, bar=card)
        self.assertEqual(card.writes, [])


class Daemon(unittest.TestCase):
    def graph(self, board):
        b, _, handles = boot(board, pcm=True)
        return pulsard.Graph(b, DSP_DIR, 48000, handles)

    def test_every_card_has_its_own_names(self):
        self.assertEqual(pulsard.card_names(boards.PULSAR2),
                         ("/run/pulsard.sock", "/var/lib/snd-pulsar/current-project.json", "Pulsar2 MIDI"))
        self.assertFalse(set(pulsard.card_names(boards.PULSAR2)) & set(pulsard.card_names(boards.SCOPE)))

    def test_automatic_placement_uses_all_dsps(self):
        for name, order in (("pulsar2", [2, 3, 4, 5, 1, 0]), ("scope", list(range(2, 14)) + [1, 0])):
            g = self.graph(name)
            self.assertEqual(list(g.dsp_order), order)
            used = [g.nodes[g.load("LINVOL.dsp")].dsp for _ in range(len(order) - 2)]
            self.assertEqual(used, order[:-2])

    def test_status_tells_the_board(self):
        self.assertEqual([self.graph(n).status()["board"] for n in ("pulsar2", "scope")], ["pulsar2", "scope"])

    def test_licence_goes_through_the_right_dsp(self):
        class Lic:
            def unlock_values(self, seg_id):
                return 1, 2, None

        cls = next(c for c in (pm.ModuleClass(os.path.join(DSP_DIR, f)) for f in ("SC-EQ6M.dsp", "SC-LA2M.dsp"))
                   if plic.needs_unlock(c))
        for name, uc in (("pulsar2", 5), ("scope", 2)):
            g = self.graph(name)
            g.set_licence(Lic())
            seen = []
            g.execute = lambda ops: seen.extend(ops)
            g.load(cls.name, dsp=4)
            magic = [op for op in seen if op[0] == "set" and "uC command" in str(op[-1])]
            self.assertEqual([op[1] for op in magic], [uc])
            self.assertEqual(magic[0][2], g.b.syms[uc]["ucCmdOut"])

    def test_midi_source_loads(self):
        for name in ("pulsar2", "scope"):
            g = self.graph(name)
            mod, ops, info = pulsar_midi.midi_source_ops(g.rack, 2, DSP_DIR)
            self.assertTrue(ops)


class Linker(unittest.TestCase):
    def test_wire_from_the_last_scope_dsp(self):
        rack = pm.Rack(DSP_DIR, boards.SCOPE)
        self.assertEqual(len(rack.dsp), 14)
        load = lambda n, d: rack.load(os.path.join(DSP_DIR, n), d)[0]
        osc, vca = load("MMOSC6.dsp", 13), load("LINVOL.dsp", 4)
        rack.connect(osc, 0, vca, 0)
        self.assertEqual(vca.inputs[0], osc.sync_slots[0])
        self.assertTrue(rack.dsp[13].tcb_base < vca.inputs[0] < pm.SYNCPC_LIMIT)

    def test_sync_blocks_fill_the_area_and_never_meet(self):
        for t, each, last in ((boards.PULSAR2, 28, 156), (boards.SCOPE, 18, 30)):
            dsps = pm.Rack(DSP_DIR, t).dsp
            self.assertEqual([d.tcb_room() for d in dsps], [each] * (t.num_dsp - 1) + [last])
            end = pm.COMM_BASE
            for d in dsps:
                self.assertEqual((d.tcb_base >= end, d.tcb_base % 2), (True, 0))
                count = 3 + d.tcb_room()
                end = d.tcb_base + 2 * count + 2                  # header, slots and end mark, two words each
                self.assertLess(count - 3 if d is not dsps[-1] else 0, 32)   # the length in a bus header has five bits
            self.assertLessEqual(end, pm.SYNCPC_LIMIT)

    def test_boot_tells_every_dsp_its_block(self):
        for name in ("pulsar2", "scope"):
            t = boards.TYPES[name]
            b, ok, handles = boot(name, pcm=True)
            self.assertTrue(ok)
            sent = []
            with mock.patch.object(b, "sysmsg", lambda d, kind, a, addr, *more: sent.append((d, kind, a, addr)) or True):
                b.tcb_init()
            # from the last DSP down: a block that moves up never lands on one that has not moved yet
            self.assertEqual(sent, [(d, 0xB, 3, pm.COMM_BASE + t.sync_span * d) for d in reversed(range(t.num_dsp))])

    def test_only_the_last_dsp_reaches_the_pc_window(self):
        for t in (boards.PULSAR2, boards.SCOPE):
            lim = [d.tcb_base_limit() for d in pm.Rack(DSP_DIR, t).dsp]
            self.assertEqual([x == pm.SYNCPC_LIMIT for x in lim], [False] * (t.num_dsp - 1) + [True])


if __name__ == "__main__":
    unittest.main()
