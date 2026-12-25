#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Board types in simulation. Needs the imported DSP files, no card:  python3 tests/test_boards.py"""
import argparse
import contextlib
import io
import os
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools"))
import pulsar_boards as boards  # noqa: E402
import pulsar_loader as pl  # noqa: E402
import pulsar_modules as pm  # noqa: E402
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

    def test_helper_dsps_have_the_code_they_need(self):
        for t in (boards.PULSAR2, boards.SCOPE):
            names = lambda d: {s.name for s in sc_decode.load(t.os_image(DSP_DIR, d))[0].symbols if s.scnum > 0}
            self.assertLessEqual({"ucInit", "ucCmdOut", "ucMagicDest"}, names(t.uc_dsp))
            self.assertLessEqual({"setSyncPlate", "syncPlateFound"}, names(t.sync_dsp))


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

    def test_pulsar2_stays_the_default(self):
        b, ok, _ = boot(None)
        self.assertTrue(ok)
        self.assertEqual((b.type, len(b.syms)), (boards.PULSAR2, 6))

    def test_untested_type_is_refused_on_a_card(self):
        card = FakeCard(boards.SCOPE.board_id)
        with self.assertRaisesRegex(pl.LoaderError, "simulation"):
            boot(None, dry_run=False, bar=card)
        self.assertEqual(card.writes, [])

    def test_no_audio_graph_for_an_unknown_plate(self):
        for kw in ({"pcm": True}, {"tone": 440.0}):
            with self.assertRaisesRegex(pl.LoaderError, "I/O plate"):
                boot("scope", **kw)

    def test_unknown_id_is_refused(self):
        card = FakeCard(3)
        with self.assertRaisesRegex(pl.LoaderError, "board id 3"):
            boot(None, dry_run=False, bar=card)
        self.assertEqual(card.writes, [])


class Linker(unittest.TestCase):
    def test_wire_from_the_last_scope_dsp(self):
        rack = pm.Rack(DSP_DIR, boards.SCOPE)
        self.assertEqual(len(rack.dsp), 14)
        load = lambda n, d: rack.load(os.path.join(DSP_DIR, n), d)[0]
        osc, vca = load("MMOSC6.dsp", 13), load("LINVOL.dsp", 4)
        rack.connect(osc, 0, vca, 0)
        self.assertEqual(vca.inputs[0], osc.sync_slots[0])
        self.assertTrue(pm.COMM_BASE + 13 * pm.TCB_SPAN <= vca.inputs[0] < pm.SYNCPC_LIMIT)

    def test_only_the_last_dsp_reaches_the_pc_window(self):
        for t in (boards.PULSAR2, boards.SCOPE):
            lim = [d.tcb_base_limit() for d in pm.Rack(DSP_DIR, t).dsp]
            self.assertEqual([x == pm.SYNCPC_LIMIT for x in lim], [False] * (t.num_dsp - 1) + [True])


if __name__ == "__main__":
    unittest.main()
