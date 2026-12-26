#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""The GUI with cards of different size. No card, no daemon, no display needed."""
import os
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ["XDG_CONFIG_HOME"] = tempfile.mkdtemp()
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools"))
import pulsar_scope as gui  # noqa: E402

APP = gui.QApplication.instance() or gui.QApplication(["test"])


def status(board, dsps):
    return {"board": board, "rate": 48000, "nodes": [], "wires": [], "values": [], "gui": {},
            "dsps": [{"dsp": d, "modules": 0, "cycles": 10 * d, "budget": 1020, "pm_free": 1, "dm_free": 1} for d in range(dsps)]}


class Boards(unittest.TestCase):
    def window(self, st):
        def request(req, timeout=30):
            if req["cmd"] == "status":
                return st
            raise gui.DaemonError("offline")
        gui.request = request
        w = gui.Window()
        self.addCleanup(self.close, w)
        return w

    @staticmethod
    def close(w):
        for t in w.findChildren(gui.QThread):
            t.wait()
        for t in vars(w).values():
            if isinstance(t, gui.QThread):
                t.wait()

    def test_one_load_bar_per_dsp(self):
        for board, n in (("pulsar2", 6), ("scope", 14)):
            w = self.window(status(board, n))
            w.refresh()
            self.assertEqual([b.value() for b in w.dsp_bars], [10 * d for d in range(n)])

    def test_card_is_named_in_the_title(self):
        self.assertIn("14 DSPs", self.window(status("scope", 14)).windowTitle())

    def test_keyboard_plays_the_card_of_the_window(self):
        clients = tempfile.NamedTemporaryFile("w", delete=False)
        clients.write('Client 128 : "Pulsar2 MIDI" [User]\nClient 129 : "Scope MIDI" [User]\n')
        clients.close()
        self.addCleanup(os.unlink, clients.name)
        for board, client in (("pulsar2", 128), ("scope", 129)):
            w = self.window(status(board, 6))
            self.assertEqual(gui.MidiOut.find_client(w.midi_client(), clients.name), client)


if __name__ == "__main__":
    unittest.main()
