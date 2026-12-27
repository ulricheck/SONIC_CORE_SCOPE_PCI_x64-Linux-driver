#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""The rack is saved after a burst of changes, not after each of them. No card, no DSP files:  python3 tests/test_autosave.py"""
import json
import os
import sys
import tempfile
import threading
import time
import unittest

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools"))
import pulsard  # noqa: E402


class Autosave(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.g = g = pulsard.Graph.__new__(pulsard.Graph)
        g.lock, g.state_file = threading.Lock(), os.path.join(d.name, "rack.json")
        g.save_after, g.save_latest = .1, .4
        g._unsaved_since = g._changed_at = None
        g._file_lock = threading.Lock()
        self.exports, self.n = 0, 0

        def export():
            self.assertTrue(g.lock.locked())
            self.exports += 1
            return {"n": self.n}
        g.export_project = export

    def change(self):
        with self.g.lock:
            self.n += 1
            self.g.autosave()

    def saved(self):
        try:
            with open(self.g.state_file) as f:
                return json.load(f)["n"]
        except FileNotFoundError:
            return None

    def wait(self, n, seconds=3):
        end = time.monotonic() + seconds
        while self.saved() != n and time.monotonic() < end:
            time.sleep(.01)
        self.assertEqual(self.saved(), n)

    def test_a_burst_is_saved_once(self):
        for _ in range(1000):
            self.change()
        self.wait(1000)
        self.assertLessEqual(self.exports, 3)

    def test_the_last_change_is_always_saved(self):
        for _ in range(5):
            self.change()
            self.wait(self.n)

    def test_endless_changes_are_saved_now_and_then(self):
        end = time.monotonic() + 1.5
        while time.monotonic() < end:
            self.change()
            time.sleep(.01)
        self.assertGreater(self.saved() or 0, 0)
        self.assertLessEqual(self.exports, 6)
        self.wait(self.n)

    def test_the_end_of_the_daemon_does_not_wait(self):
        self.g.save_after = self.g.save_latest = 60
        self.change()
        self.g.save_now()
        self.assertEqual(self.saved(), 1)
        self.g.save_now()                        # nothing new: nothing written
        self.assertEqual(self.exports, 1)

    def test_without_a_file_nothing_happens(self):
        self.g.state_file = ""
        self.change()
        self.g.save_now()
        self.assertEqual(self.exports, 0)

    def test_a_file_that_cannot_be_written_stops_nothing(self):
        self.g.state_file = "/nonexistent/rack.json"
        self.change()
        self.g.save_now()
        self.change()


if __name__ == "__main__":
    unittest.main()
