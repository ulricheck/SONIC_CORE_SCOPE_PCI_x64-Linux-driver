#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""The MIDI IN and OUT sockets of a card as an ALSA port. The card is simulated, `Ring` stands in for the DSP module that
collects what arrives (its behaviour was measured on a card: position 0..127 of the next message, 128 words)."""
import os
import sys
import threading
import time
import unittest

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_boards as tb  # noqa: E402
import pulsar_midi as pmid  # noqa: E402
import pulsard  # noqa: E402

INFO = {"dsp": 0, "pos": 0x100, "buf": 0x101, "len": 128}


class Ring:
    def __init__(self):
        self.mem, self.reads = {0x100: 0}, 0

    def hear(self, *words):
        for w in words:
            p = self.mem[0x100]
            self.mem[0x101 + p] = w | (p & 1) << 31
            self.mem[0x100] = (p + 1) % 128

    def get_value(self, dsp, addr):
        self.reads += 1
        return self.mem.get(addr, 0)


class Sink:
    def __init__(self):
        self.words, self.times = [], []

    def send(self, words, timeout=0):
        self.words += words
        self.times += [time.monotonic()] * len(words)


class Receive(unittest.TestCase):
    def test_every_message_once_and_in_order(self):
        ring = Ring()
        ring.hear(0x903C64)
        r = pmid.SocketReader(ring, INFO)
        self.assertEqual(r.read(), [])                       # what came before we started is old
        want, got = [0xB00000 | k % 128 << 8 | k % 7 for k in range(1000)], []
        for k in range(0, 1000, 23):
            ring.hear(*want[k:k + 23])
            got += r.read()
        self.assertEqual(got, want)
        self.assertEqual(r.read(), [])

    def test_equal_messages_all_count(self):
        ring = Ring()
        r = pmid.SocketReader(ring, INFO)
        r.read()
        ring.hear(*[0xF80000] * 5)
        self.assertEqual(r.read(), [0xF80000] * 5)

    def test_nobody_listens(self):
        ring = Ring()
        r = pmid.SocketReader(ring, INFO)
        r.read()
        ring.hear(0x903C64)
        r.skip()
        ring.hear(0x803C00)
        self.assertEqual(r.read(), [0x803C00])               # nothing old when somebody listens again

    def test_lock_is_held_for_every_read(self):
        ring, lock = Ring(), threading.Lock()
        ring.get_value = lambda dsp, addr: self.assertTrue(lock.locked()) or 0
        pmid.SocketReader(ring, INFO, lock).read()


class Bytes(unittest.TestCase):
    def test_a_long_message_in_pieces(self):
        data = bytes([0xF0, 0x7E, 0x7F, 9, 1, 2, 3, 0xF7, 0x90, 60, 100])
        words = pmid.MidiPacker().feed(data)
        for cut in range(len(words) + 1):
            u = pmid.MidiUnpacker()
            self.assertEqual(u.feed(words[:cut]) + u.feed(words[cut:]), data)


class Send(unittest.TestCase):
    def test_not_faster_than_the_cable(self):
        sink, now = Sink(), [100.0]
        q = pmid.SocketWriter(sink, clock=lambda: now[0])
        q.put([0x903C00 | k % 128 for k in range(600)])
        q.pump()
        self.assertLessEqual(len(sink.words), 12)            # a short chord goes at once
        first = len(sink.words)
        self.assertGreaterEqual(first, 4)
        for _ in range(1000):
            now[0] += .001
            q.pump()
        self.assertAlmostEqual(len(sink.words), first + 3125 / 3, delta=2) if first + 1041 < 600 else self.assertEqual(len(sink.words), 600)
        self.assertEqual(sink.words, [0x903C00 | k % 128 for k in range(600)])

    def test_rate(self):
        sink, now = Sink(), [0.0]
        q = pmid.SocketWriter(sink, clock=lambda: now[0])
        q.put([0x903C40] * 2000)
        q.pump()
        first = len(sink.words)
        for _ in range(500):
            now[0] += .001
            q.pump()
        self.assertAlmostEqual(len(sink.words) - first, 3125 / 3 / 2, delta=3)

    def test_a_program_that_floods_loses_its_newest(self):
        sink = Sink()
        q = pmid.SocketWriter(sink, clock=lambda: 0.0)
        q.put([0x903C40] * 100000)
        self.assertLessEqual(len(q.queue), q.LIMIT)
        self.assertGreater(q.dropped, 0)


class Card(unittest.TestCase):
    def graph(self, board):
        b, _, handles = tb.boot(board, pcm=True, rate=44100)
        return pulsard.Graph(b, tb.DSP_DIR, 44100, handles)

    def test_modules_sit_on_dsp0_and_are_wired(self):
        for board in ("pulsar2", "scope"):
            g = self.graph(board)
            sent, run = [], g.execute
            g.execute = lambda ops: (sent.extend(ops), run(ops))
            nodes, wires = len(g.nodes), dict(g.wires)
            self.assertTrue(g.start_midi_sockets(client=False))
            self.assertTrue(g.status()["midi_sockets"])
            self.assertEqual((len(g.nodes), g.wires), (nodes, wires))      # not a part of the user's patch
            mods = {os.path.basename(m.cls.name if hasattr(m.cls, "name") else m.name): m for m in g.rack.dsp[0].modules}
            by = {m.name: m for m in mods.values()}
            rx, ring, tx, feed = (by[n] for n in ("MIDI Socket In", "MIDI Socket Buffer", "MIDI Socket Out", "MIDI Socket Feed"))
            sets = {(op[1], op[2]): op[3] for op in sent if op[0] == "set"}
            self.assertEqual(sets[0, ring.seg_mod + ring.cls.off_input(0)], rx.seg_mod + rx.cls.off_async_out(0))
            self.assertEqual(sets[0, tx.seg_mod + tx.cls.off_input(0)], feed.seg_mod + feed.cls.off_async_out(0))
            self.assertEqual({op[1] for op in sent}, {0})
            info = g.midi_sockets["reader"].info
            self.assertEqual((info["pos"] - ring.seg_mod, info["buf"] - ring.seg_mod, info["len"]), (14, 16, 128))

    def test_other_plates_are_left_alone(self):
        g = self.graph("scope")
        before = g.dsp_load()
        g.b.plate_id = 0x3B
        self.assertFalse(g.start_midi_sockets(client=False))
        self.assertFalse(g.status()["midi_sockets"])
        self.assertEqual(g.dsp_load(), before)

    def test_what_does_not_fit_leaves_nothing_behind(self):
        g = self.graph("scope")
        before, load = g.dsp_load(), g.rack.load

        def refuse(path, dsp, **k):
            if "MIDI_Monitor" in path:
                raise pulsard.pm.LinkError("no room")
            return load(path, dsp, **k)
        g.rack.load = refuse
        self.assertFalse(g.start_midi_sockets(client=False))
        self.assertEqual(g.dsp_load(), before)


def have_alsa():
    return os.path.exists("/dev/snd/seq") and os.access("/dev/snd/seq", os.R_OK | os.W_OK)


@unittest.skipUnless(have_alsa(), "needs the ALSA sequencer of the PC")
class Port(unittest.TestCase):
    """Only the sequencer of the PC, no card."""

    def setUp(self):
        self.ring, self.sink = Ring(), Sink()
        self.s = pmid.SocketBridge(pmid.SocketReader(self.ring, INFO), pmid.SocketWriter(self.sink), "Test MIDI Socket %d" % os.getpid())
        self.t = threading.Thread(target=self.s.serve, daemon=True)
        self.t.start()

    def tearDown(self):
        self.s.stop()
        self.t.join(2)
        self.assertFalse(self.t.is_alive())

    def wait(self, what):
        end = time.monotonic() + 2
        while not what() and time.monotonic() < end:
            time.sleep(.005)
        return what()

    def test_both_ways(self):
        got = bytearray()
        ear = pmid.SeqClient("Test ear", on_bytes=got.extend)
        ear.connect_from("%d:%d" % (self.s.seq.client, self.s.seq.port))
        self.assertTrue(self.wait(lambda: self.s.heard))
        sysex = bytes([0xF0] + [k % 128 for k in range(300)] + [0xF7])
        want = bytes([0x90, 60, 100, 0xF8, 0xE3, 1, 65, 0xC2, 9]) + sysex + bytes([0x80, 60, 0])
        words = pmid.MidiPacker().feed(want)
        for k in range(0, len(words), 9):
            self.ring.hear(*words[k:k + 9])
            time.sleep(.004)
        self.wait(lambda: ear.poll(.02) * 0 or len(got) >= len(want))
        self.assertEqual(bytes(got), want)
        mouth = pmid.SeqSender("Test mouth")
        mouth.connect_to(self.s.seq.client, self.s.seq.port)
        mouth.send([0x91, 61, 99, 0x81, 61, 0])
        self.assertTrue(self.wait(lambda: len(self.sink.words) == 2))
        self.assertEqual(self.sink.words, [0x913D63, 0x813D00])
        ear.close()
        mouth.close()

    def test_the_daemon_opens_its_port(self):
        b, _, handles = tb.boot("scope", pcm=True, rate=44100)
        g, names = pulsard.Graph(b, tb.DSP_DIR, 44100, handles), pulsard.card_names
        pulsard.card_names = lambda t: ("", "", "Test %d MIDI" % os.getpid())
        try:
            self.assertTrue(g.start_midi_sockets())
        finally:
            pulsard.card_names = names
        bridge, sent, run = g.midi_sockets["bridge"], [], b.set_value
        b.set_value = lambda d, a, v: (sent.append((d, v)), run(d, a, v))
        mouth = pmid.SeqSender("Test mouth")
        mouth.connect_to(bridge.seq.client, bridge.seq.port)
        mouth.send([0x90, 60, 100])
        self.assertTrue(self.wait(lambda: (0, 0x903C64) in sent))
        mouth.close()
        bridge.stop()

    def test_card_is_not_asked_while_nobody_listens(self):
        time.sleep(.6)
        n = self.ring.reads
        time.sleep(.5)
        self.assertEqual(self.ring.reads, n)


if __name__ == "__main__":
    unittest.main()
