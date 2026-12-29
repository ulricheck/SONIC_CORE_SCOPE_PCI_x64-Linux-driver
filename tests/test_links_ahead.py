#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Device files whose pads link to objects that come later in the file (STM 2448, STM 4896). Installed SCOPE devices, no card."""
import os
import struct
import sys
import unittest

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_boards as tb  # noqa: E402,F401
import test_midi_devices as md  # noqa: E402
import scope_dev  # noqa: E402

BIG = os.path.join(md.DEVICES, "Mixer", "STM 2448.dev")


def record(cls, oid):
    return bytes([len(cls)]) + cls + struct.pack("<I", oid)


class Known(unittest.TestCase):
    def test_link_to_what_comes_later(self):
        """0x27439: its first byte is a '9', which could belong to the class name"""
        p = scope_dev.Parser(b"\0" * 8 + record(b"ROCPad", 0x27439) + b"\0" * 8)
        self.assertTrue(p.known_ref([0x27439]))
        self.assertFalse(p.known_ref([0x27440]))
        self.assertFalse(p.known_ref(None))


class Rest(unittest.TestCase):
    def test_objects_in_the_rest_are_an_error(self):
        with self.assertRaisesRegex(scope_dev.FormatError, "only the first 100 of 1000"):
            scope_dev.check_rest(b"\0" * 500 + record(b"RODBase", 7) + b"\0" * 488, 100)
        scope_dev.check_rest(b"\0" * 1000, 100)


@unittest.skipUnless(os.path.exists(BIG), "needs the installed SCOPE devices")
class Mixer(unittest.TestCase):
    def test_all_channels(self):
        g = md.MidiDevices.graph(self, "scope")
        ports = {q["name"] for q in g._plan(BIG)["ports"]}
        self.assertLessEqual({"In1", "IR24", "Rt6R", "DR24", "Aux6", "Bus8", "MixL", "MixR"}, ports)
        p = g._plan(BIG, {"@connected": sorted("I%s%d" % (s, k) for s in "nR" for k in range(1, 9))})
        self.assertGreater(len(p["modules"]), len(g._plan(BIG)["modules"]))


if __name__ == "__main__":
    unittest.main()
