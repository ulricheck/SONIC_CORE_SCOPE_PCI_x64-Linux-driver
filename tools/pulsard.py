#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 Serafino Christian (Faghy) <fag@faghy.it>
"""
pulsard - Pulsar II DSP daemon.

Boots the card like `pulsar_loader.py boot --pcm` (default graph: PC playback/capture, analog I/O, direct
monitor, ALSA mixer controls) and then stays alive, owning the board, so that DSP modules can be loaded,
wired and unloaded at runtime by the GUI (Pulsar Scope) or `pulsarctl`.

Protocol: Unix stream socket (default /run/pulsard.sock, group "audio", mode 0660), one JSON object per
line in each direction. Requests: {"cmd": NAME, ...}; replies: {"ok": true, ...} or {"ok": false, "error": "..."}.

  status                                  board, DSP load and the whole graph (nodes + connections)
  catalog [refresh]                       loadable modules (file, names, pads, cycles, fixed DSP)
  load file [dsp] [name] [voices]         load a module, returns its node id (voices: polyphonic modules)
  unload id                               disconnect everything touching the node, then unload it
  connect src out dst in                  wire output `out` of src to input `in` of dst
  disconnect dst in                       input back to silence
  set id in value                         feed an input with a constant (raw 32-bit, e.g. 1.31 gain)
  set_many [[id, in, value], ...]         for inputs that have a value and change all the time. `status` keeps the value of `set`
  save_project                            the current rack as a project (modules, changed wires, values, gui)
  load_project project                    reset, then rebuild the rack from a project; returns id map + errors
  reset                                   back to the base configuration
  set_gui gui                             store GUI data (layout) with the rack
  devices [refresh]                       SCOPE devices (.dev) that can be built (complete, licensed, not too big)
  load_device file [dsp] [name] [params] [voices] [open]
                                          build a device: one node with the device's ports and parameters
                                          (voices: devices with a MIDI input, default 1;
                                          open: more inputs of the node, [{"name", "to": [[inner module, input]]}].
                                          Unconnected, the device's own wire stays in use)
  clock source                            experiment, only with --clock-tests: sample clock from another source
  set_param id name value                 set a device parameter in display units (Hz, dB, %...)

The rack is autosaved to /var/lib/snd-pulsar/current-project.json a second after a change and restored at start.

Outputs are numbered async outputs first, then sync outputs (as the DSP module itself numbers them).
Nodes "bridge_play" and "bridge_rec" are 64 channels each way of a second PCM device, for programs that work with
the graph. An output can feed one channel only.
Node "trace" has 16 inputs for a scope. What is wired there the card writes into rings of 743 ms (44.1 kHz) by itself:
  trace in [since]                        samples of these inputs since a position: {from, to, data: [base64 of
                                          little endian 32-bit samples, null when nothing is wired]}. Go on with `to`
  peek_many [[dsp, address], ...] [seconds]
                                          words of the DSPs, 32 bits each, as many as the time allows
  poke dsp addr value                     clears the longest time of a DSP's sync chain since boot: addr 0xC40D, value 0,
                                          nothing else. `peek` reads it: cycles as a negative number
  export id out                           the DSP writes each new value of this control output into the card's memory: {word}
  read_words words                        their values, 32 bits each. Asks no DSP, so hundreds cost next to nothing
  unexport id out                         ends it, as does unload
Nodes "delay_in" and "delay_out" are eight long delay lines in the PC's memory for modular patches. Line k: sound at input
2k, its time at input 2k + 1 as a signal (full scale is 2^20 samples), output k. It glides to a new time.
Node "pc_play" is the audio coming from the PC (ALSA playback, 2 sync outputs); "pc_rec" is the audio going
to the PC (ALSA capture, fixed to the analog inputs for now).
"""

import argparse
import base64
import errno
import grp
import json
import math
import os
import re
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import pulsar_boards as boards   # noqa: E402
import pulsar_loader as pl       # noqa: E402
import pulsar_modules as pm      # noqa: E402
import pulsar_delay as pdl       # noqa: E402  (host delay atoms of SCOPE devices, docs/pc_delay.md)

CORE_CLOCK = 60000000            # pluto coreClock (docs/clock_rate.md)
CYCLE_RESERVE = 0.25             # keep 25 % of every sample period for the OS


class GraphError(Exception):
    pass


class _Room:
    """Free program and data memory of a DSP while modules are being placed. Code is there once for all of a kind."""
    SPARE = .9                                  # free memory is in pieces

    def __init__(self, dsp, dsp_dir):
        self.free = [int(self.SPARE * sum(n for _, n in h.free_ranges())) for h in (dsp.pm, dsp.dm)]
        self.dsp_dir, self.kinds = dsp_dir, {os.path.basename(m.cls.path) for m in dsp.modules}

    def need(self, mods):
        """Words of program and data memory"""
        import scope_device as sd
        pm_, dm, seen = 0, 0, set(self.kinds)
        for m in mods:
            c = sd.module_class(self.dsp_dir, m["dsp_file"]) if m.get("dsp_file") else None
            if c is None or isinstance(c, Exception):
                continue
            pm_, dm = pm_ + c.size["seg_sync"], dm + c.size["seg_mod"]
            if m["dsp_file"] not in seen:
                seen.add(m["dsp_file"])
                pm_ += c.size["seg_pmco"] + c.size["seg_asyn"] + c.size["seg_exit"]
                dm += c.size["seg_dmda"]
        return pm_, dm

    def fits(self, mods):
        return all(n <= f for n, f in zip(self.need(mods), self.free))

    def take(self, mods):
        self.free = [f - n for n, f in zip(self.need(mods), self.free)]
        self.kinds |= {m["dsp_file"] for m in mods if m.get("dsp_file")}


class _NeedRebuild(Exception):
    """A dynamic device grew past its DSP: rebuild it instead of adding the new modules elsewhere."""


POLY_FLAG = 0x00400000            # module flag: voice count set with SetVoices (32ADD, 16MIX, MVC ...)


def cycles(cls):
    """Sync cycles per sample of a module class (polyphonic modules: without their voices, see mod_cycles)."""
    return cls.syncCycles & 0xFFFF


def mod_cycles(mod):
    """Sync cycles of a loaded module: polyphonic modules add (cycles >> 16) per voice (scope_device.voice_cycles)."""
    c = mod.cls.syncCycles
    voices = getattr(mod, "voices", None)            # set by set_voices_ops, also on MVC and 16MIX (no POLY_FLAG)
    if mod.cls.flags & POLY_FLAG or voices:
        return (c & 0xFFFF) + (c >> 16) * max(1, voices or 1)
    return c & 0xFFFF


def _s32(v):
    v &= 0xFFFFFFFF
    return v - (1 << 32) if v & 0x80000000 else v


def _survey_one(path, dsp_dir, devices_dir):
    try:
        import scope_device as sd
        p = sd.plan(path, dsp_dir)
        full = None
        if p.get("dynamic_ports"):           # dynamic mixer: pulsard loads it with nothing connected
            full = sd.plan(path, dsp_dir, {"@connected": p["dynamic_ports"]})
            p = sd.plan(path, dsp_dir, {"@connected": []})
    except Exception:
        return None
    voices_max = 0
    if p.get("needs_midi"):                  # a synth: listed with one voice
        try:
            p = sd.voice_plan(path, 1, dsp_dir, base=p)
            voices_max = max([1] + [m["voice_layout"]["n"] for m in p["modules"] if m.get("voice_layout")])
        except Exception:
            return None
    if not p.get("complete"):
        return None
    import pulsar_license as plic
    lic = set()
    for m in p["modules"] + (full["modules"] if full else []):
        if m.get("kind") == "pc_delay" or not m.get("dsp_file"):
            continue
        try:
            cls = pm.ModuleClass(os.path.join(dsp_dir, m["dsp_file"]))
        except Exception:
            continue
        if plic.needs_unlock(cls):
            lic.add(tuple(plic.module_seg_id(cls)))
    rel = os.path.relpath(path, devices_dir)
    row = {"file": rel, "name": p["name"], "category": os.path.dirname(rel), "cycles": p["dsp_cycles"],
           "modules": len(p["modules"]),
           "inputs": [q["name"] for q in p["ports"] if q["dir"] == "in"],
           "outputs": [q["name"] for q in p["ports"] if q["dir"] == "out"],
           "params": [q["name"] for q in p["params"] if not q.get("hidden") and (q.get("targets") or q.get("inactive"))],
           "pc_delay": bool(p.get("pc_delays")), "licensed": [list(x) for x in sorted(lic)]}
    if p.get("midi_optional"):
        row["midi_optional"] = True
    if voices_max:
        row.update(midi=True, voices_max=voices_max)
    if full is not None:
        row.update(dynamic=True, cycles_max=full["dsp_cycles"], modules_max=len(full["modules"]),
                   complete_max=bool(full.get("complete")))
    return row


def card_names(board):
    """Default socket, autosave file and MIDI client name of the card's daemon."""
    if board is boards.PULSAR2:
        return "/run/pulsard.sock", "/var/lib/snd-pulsar/current-project.json", "Pulsar2 MIDI"
    return ("/run/pulsard-%s.sock" % board.name, "/var/lib/snd-pulsar/current-project-%s.json" % board.name,
            "%s MIDI" % board.name.capitalize())


class Node:
    def __init__(self, nid, kind, title, mod=None, dsp=None, fixed=False):
        self.id, self.kind, self.title, self.mod, self.dsp, self.fixed = nid, kind, title, mod, dsp, fixed
        self.parent = None          # device node id for the DSP modules inside a device
        self.dev = None             # device data (kind == "device")
        self.channels = 16          # bridge_play, bridge_rec, trace
        self.pcd = None             # pulsar_delay.PcDelay (kind == "pc_delay", inside a device)

    def _ports(self, direction):
        names = self.dev["in_names" if direction == "in" else "out_names"]
        ports = {q["name"]: q for q in self.dev["plan"]["ports"] if q["dir"] == direction}
        return [{"index": k, "name": n, "sync": ports[n]["sync"], "midi": ports[n].get("midi", False)}
                for k, n in enumerate(names)]

    def _channels(self):
        return [{"index": i, "name": str(i + 1), "sync": True} for i in range(self.channels)]

    def inputs(self):
        if self.kind == "device":
            return self._ports("in")
        if self.kind == "pc_delay":
            return self.pcd.inputs()
        if self.kind in ("pc_play", "bridge_play", "delay_out"):
            return []
        if self.kind == "delay_in":
            return [{"index": i, "name": "%s%d" % (("In", "Time")[i % 2], i // 2 + 1), "sync": True} for i in range(2 * len(pdl.GLIDE_SLOTS))]
        if self.kind in ("bridge_rec", "trace"):
            return self._channels()
        if self.kind == "pc_rec":
            return [{"index": i, "name": n, "sync": True} for i, n in enumerate(("L", "R"))]
        return [{"index": p.num, "name": p.short, "long": p.long, "sync": p.sync, "type": p.type,
                 "min": _s32(p.min), "max": _s32(p.max)} for p in self.mod.cls.pads if p.kind == "in"]

    def outputs(self):
        if self.kind == "device":
            return self._ports("out")
        if self.kind == "pc_delay":
            return self.pcd.outputs()
        if self.kind == "pc_play":
            return [{"index": i, "name": n, "sync": True} for i, n in enumerate(("L", "R"))]
        if self.kind in ("pc_rec", "bridge_rec", "trace", "delay_in"):
            return []
        if self.kind == "delay_out":
            return [{"index": i, "name": "Out%d" % (i + 1), "sync": True} for i in range(len(pdl.GLIDE_SLOTS))]
        if self.kind == "bridge_play":
            return self._channels()
        outs = [p for p in self.mod.cls.pads if p.kind == "async_out"] + \
               [p for p in self.mod.cls.pads if p.kind == "sync_out"]
        return [{"index": k, "name": p.short, "long": p.long, "sync": p.sync} for k, p in enumerate(outs)]

    def describe(self):
        d = {"id": self.id, "kind": self.kind, "title": self.title, "dsp": self.dsp, "fixed": self.fixed,
             "inputs": self.inputs(), "outputs": self.outputs()}
        if self.mod is not None:
            d.update(file=self.mod.cls.name, name=self.mod.cls.short, long=self.mod.cls.long,
                     cycles=mod_cycles(self.mod))
        if self.dev is not None:
            pl_ = self.dev["plan"]
            if pl_.get("dynamic_ports"):
                d.update(dynamic_ports=pl_["dynamic_ports"], dsps=self.dev.get("dsps"),
                         connected=self.dev["switch_values"].get("@connected", []))
            if self.dev.get("voices"):
                d["voices"] = self.dev["voices"]
            d.update(file=self.dev["file"], cycles=pl_["dsp_cycles"], modules=len(self.dev["inner"]),
                     params=[dict(name=q["name"], unit=q.get("unit") or "", min=q.get("min"), max=q.get("max"),
                                  default=q.get("default"), curve=q.get("curve"), discrete=bool(q.get("discrete")),
                                  format=q.get("display_format") or q.get("format"),
                                  value=self.dev["params"].get(q["name"]),
                                  **{k: q[k] for k in ("strip", "channel", "base_name", "group", "index",
                                                        "structure", "inactive") if k in q},
                                  spec={k: q.get(k) for k in ("knob", "display", "val_min", "val_max",
                                                               "val_default", "control")})
                             for q in self.dev["params_list"]])
        return d


class Graph:
    """The DSP graph of one board: wraps pulsar_modules.Rack and remembers nodes, wires and values."""

    def __init__(self, board, dsp_dir, rate, handles):
        self.b, self.dsp_dir, self.rate = board, dsp_dir, rate
        self.rack = handles["rack"]
        self.dsp_order = tuple(range(2, board.type.num_dsp)) + (1, 0)      # DSP0/1 (analog I/O) last
        self.nodes, self.wires, self.values = {}, {}, {}     # wires: (dst, in) -> (src, out)
        self.lock = threading.Lock()
        self.clock_tests = False
        self._next = 1
        self._catalog = None
        self._devices = None
        self.devices_dir = None
        self.midi_dsp = None
        self.midi_fifo = None      # pulsar_midi.MidiFanOut
        self.midi_sockets = None
        self._midi_readers = {}    # (module, input) -> DSP of the local copy of PC MIDI In that it reads
        self.lic = None            # pulsar_license.License (user's own key file), None = no licence
        self.unlock = None         # PlutoDsp.load unlock hook (uC computes the magic word, docs/presets_license.md)
        self.add_node("pc_play", "PC Playback", dsp=None, fixed=True, nid="pc_play")
        self.add_node("pc_rec", "PC Record", dsp=None, fixed=True, nid="pc_rec")
        h = handles
        ain = self.add_node("module", "Analog Init", h["ainit"], fixed=True)
        ano = self.add_node("module", "Analog Out 1/2", h["ano"], fixed=True)
        ani = self.add_node("module", "Analog In 1/2", h["ani"], fixed=True)
        del ain
        for ch in range(2):
            pc = self.add_node("module", "PC Volume %s" % "LR"[ch], h["pc_vols"][ch], fixed=True)
            self.wires[(pc, 0)] = ("pc_play", ch)
            if h["mon_vols"]:
                mon = self.add_node("module", "Monitor Volume %s" % "LR"[ch], h["mon_vols"][ch], fixed=True)
                add = self.add_node("module", "Mix %s" % "LR"[ch], h["adds"][ch], fixed=True)
                self.wires[(mon, 0)] = (ani, ch)
                self.wires[(add, 0)] = (pc, 0)
                self.wires[(add, 1)] = (mon, 0)
                self.wires[(ano, ch)] = (add, 0)
            else:
                self.wires[(ano, ch)] = (pc, 0)
            self.wires[("pc_rec", ch)] = (ani, ch)
        self.default_wires = dict(self.wires)
        self.pc_rec_slots = set(h["cap_slots"])               # of the stereo device
        self.bridge_cap = []                 # capture slots of the bridge channels
        self.delay_slots, self.delay_lines = {}, {}      # input of node "delay_in" -> capture slot, line -> kernel handle
        self.trace_rings = {}                # input of node "trace" -> (capture slot, kernel handle)
        self.gui = {}                                        # opaque GUI data (layout), kept in projects
        self.state_file = None                               # autosave target (set by main)
        self.save_after, self.save_latest = 1.0, 5.0         # seconds: after the last change, and after the first unsaved one
        self._unsaved_since = self._changed_at = None
        self._file_lock = threading.Lock()
        self.host_words = pdl.HostWords()                    # BAR dwords for DSP async -> host delay times
        self.exported = {}                   # (node, control output) -> its word there, see export()
        self._pc_delay_ok = None
        self._bulk = False                                   # project import: re-plan dynamic devices once at the end
        self._slot_pool = {d.dspno: [] for d in self.rack.dsp}
        for d in self.rack.dsp:
            d.alloc_sync_output = self._reuse_sync_slot(d, d.alloc_sync_output)

    # ---- cross-DSP sync slots: pulsar_modules never gives a slot back (tcb_count only grows);
    # pulsard keeps the slots of unloaded modules and hands them out again (their readers were re-linked). When a DSP
    # has none left, an output that no other DSP and nothing in the PC reads any more goes back to its own word.
    def _reuse_sync_slot(self, d, orig):
        pool = self._slot_pool[d.dspno]

        def alloc(mod, j):
            ops = []
            if mod.sync_slots[j] < 0 and not pool and not self._fresh_slots(d):
                ops = self._take_slot_back(d)
            if mod.sync_slots[j] < 0 and not pool and d.tcb_room() > 0 and not self._fresh_slots(d):
                raise GraphError("DSP%d: the bus between the DSPs is full at %d Hz" % (d.dspno, self.rate))
            if mod.sync_slots[j] >= 0 or not pool:
                return orig(mod, j)
            slot = pool.pop(0)
            mod.sync_slots[j] = slot
            if mod.loaded and mod.syncout_sites.get(j):
                op = d._patch_op(mod.syncout_sites[j], slot, "%s: sync out %d -> reused slot 0x%x" % (mod.name, j, slot))
                if op is not None:
                    ops.append(op)
            return slot, ops
        return alloc

    def _fresh_slots(self, d):
        """How often the sync block of a DSP can still grow."""
        used = sum(x.tcb_count - 3 for x in self.rack.dsp)
        return max(0, min(d.tcb_room(), self.bus_words() - 1 - self.pc_window() - used))

    def bus_words(self, rate=None):
        """What the bus between the DSPs carries in one sample: 30 million words a second, less what the DSPs and their messages need."""
        return int(30e6 / (rate or self.rate) - 8 * len(self.rack.dsp) - 29 - 67)

    def pc_window(self):
        """Words the PC sends in one sample: all slots up to the last one that anything may use."""
        slots = [*pl.PLAY_SLOTS, *pl.BRIDGE_PLAY_SLOTS[:len(self.bridge_cap)], *[pdl.GLIDE_SLOTS[k] for k in self.delay_lines],
                 *[s for n in self.nodes.values() if n.kind == "pc_delay" for s in n.pcd.tap_slots]]
        return max(slots) - pl.PLAY_SLOTS[0] + 1

    def _idle_slots(self, dspno):
        """(module, output) whose slot only modules on its own DSP read, or nobody."""
        used = {a for d in self.rack.dsp if d.dspno != dspno for m in d.modules for a in m.inputs.values()}
        to_pc = [*self.bridge_cap, *self.pc_rec_slots, *self.delay_slots.values(), *[s for s, _ in self.trace_rings.values()],
                 *[n.pcd.write_slot for n in self.nodes.values() if n.kind == "pc_delay" and n.pcd.write_slot is not None]]
        used |= {0xC000 + 2 * s for s in to_pc}
        fixed = {id(n.mod) for n in self.nodes.values() if n.fixed and n.mod is not None}
        return [(m, j) for m in self.rack.dsp[dspno].modules if id(m) not in fixed
                for j, slot in enumerate(m.sync_slots) if slot >= 0 and slot not in used and m.syncout_sites.get(j)]

    def _take_slot_back(self, d):
        """One idle slot into the pool: the module writes its own word again, then its readers on this DSP follow."""
        idle = self._idle_slots(d.dspno)
        if not idle:
            return []
        mod, j = idle[0]
        slot, home = mod.sync_slots[j], mod.seg_mod + mod.cls.off_sync_out(j)
        mod.sync_slots[j] = -1
        ops = [d._patch_op(mod.syncout_sites[j], home, "%s: sync out %d back from slot 0x%x" % (mod.name, j, slot))]
        for m in d.modules:
            for i in [i for i, a in m.inputs.items() if a == slot]:
                ops += d.link_input(m, i, home)
        self._slot_pool[d.dspno].append(slot)
        return ops

    def _unload_mod(self, mod):
        ops = self.rack.unload(mod)
        if getattr(mod, "tables", None):
            import pulsar_midi as pmid
            pmid.free_tables(self.rack, mod)
        self._slot_pool[mod.dsp] += [x for x in mod.sync_slots if x >= 0]
        mod.sync_slots = [-1] * len(mod.sync_slots)
        return ops

    # ---- bookkeeping
    def add_node(self, kind, title, mod=None, dsp=None, fixed=False, nid=None):
        if nid is None:
            nid = "n%d" % self._next
            self._next += 1
        self.nodes[nid] = Node(nid, kind, title, mod, mod.dsp if mod is not None else dsp, fixed)
        return nid

    def node(self, nid):
        if nid not in self.nodes:
            raise GraphError("no node %r" % nid)
        return self.nodes[nid]

    def dsp_load(self):
        budget = int(CORE_CLOCK / self.rate * (1 - CYCLE_RESERVE))
        out = []
        for d in self.rack.dsp:
            cyc = sum(mod_cycles(m) for m in d.modules)
            out.append({"dsp": d.dspno, "modules": len(d.modules), "cycles": cyc, "budget": budget,
                        "sync_slots": d.tcb_count - 3 + d.tcb_room(),      # outputs it can send to other DSPs, used ones too
                        "pm_free": sum(n for _, n in d.pm.free_ranges()),
                        "dm_free": sum(n for _, n in d.dm.free_ranges())})
        return out

    def set_licence(self, lic):
        import pulsar_license as plic
        uc = self.b.type.uc_dsp
        syms = {k: self.rack.dsp[uc].sym(k) for k in ("ucMagicDest", "ucDataOut", "ucBytePosOut", "ucCmdOut")}
        self.lic, self.unlock = lic, plic.unlock_hook(lic, syms, uc)

    def execute(self, ops):
        pm.execute(self.b, ops)

    # ---- commands
    def _visible(self, nid):
        n = self.nodes.get(nid)
        return n is not None and n.parent is None

    def status(self):
        return {"device_inputs": True, "host_values": True, "peek_many": True, "poke": list(POKE), "set_many": True, "midi_any_dsp": self.midi_fifo is not None, "midi_sockets": self.midi_sockets is not None, "board": self.b.type.name, "rate": self.rate, "tables": True, "dsps": self.dsp_load(),
                "nodes": [n.describe() for n in self.nodes.values() if n.parent is None],
                "wires": [{"src": s_, "out": o, "dst": d, "in": i} for (d, i), (s_, o) in self.wires.items()
                          if self._visible(d) and self._visible(s_)],
                "values": [{"id": n, "in": i, "value": v} for (n, i), v in self.values.items() if self._visible(n)],
                "feedback_order": True,       # loops of a device are cut at the pair FMS2A, FMA2S
                "gui": self.gui}

    def catalog(self, refresh=False):
        if self._catalog is not None and not refresh:
            return self._catalog
        cache = "/var/cache/pulsard/catalog-v2.json"
        if not refresh and os.path.exists(cache):
            try:
                with open(cache) as f:
                    self._catalog = json.load(f)
                return self._catalog
            except (OSError, ValueError):
                pass
        cat = []
        for fn in sorted(os.listdir(self.dsp_dir)):
            if not fn.lower().endswith(".dsp"):
                continue
            try:
                c = pm.ModuleClass(os.path.join(self.dsp_dir, fn))
            except Exception:                       # libraries, other boards, unsupported heaps
                continue
            fixed = (c.flags >> 17) & 0xF
            cat.append({"file": fn, "name": c.short, "long": c.long, "cycles": cycles(c),
                        "fixed_dsp": fixed - 1 if fixed else None,
                        "inputs": [{"name": p.short, "long": p.long, "sync": p.sync, "type": p.type,
                                    "min": _s32(p.min), "max": _s32(p.max)} for p in c.pads if p.kind == "in"],
                        "outputs": [{"name": p.short, "long": p.long, "sync": p.sync}
                                    for p in c.pads if p.kind != "in"]})
        self._catalog = cat
        try:
            os.makedirs(os.path.dirname(cache), exist_ok=True)
            with open(cache, "w") as f:
                json.dump(cat, f)
        except OSError:
            pass
        return cat

    def _dsp_cycles(self, d):
        return sum(mod_cycles(m) for m in self.rack.dsp[d].modules)

    def _pick_dsp(self, cls, voices=None):
        fixed = (cls.flags >> 17) & 0xF
        if fixed:
            return fixed - 1
        budget = CORE_CLOCK / self.rate * (1 - CYCLE_RESERVE)
        need = cycles(cls) + (cls.syncCycles >> 16) * (voices or 0)
        best = None
        for d in self.dsp_order:
            cyc = self._dsp_cycles(d)
            if cyc + need <= budget and (best is None or cyc < best[1]):
                best = (d, cyc)
        if best is None:
            raise GraphError("no DSP has %d free cycles for %s" % (need, cls.name))
        return best[0]

    def _table_class(self, file, table):
        """The atom `file`, "ATOM.dsp#NAME", with the words of `table` in place of its own. Only for atoms that are nothing but a
        table: no inputs, no code, no licence. NAME belongs to these words: on one DSP, atoms of one name share the memory."""
        base, _, name = os.path.basename(file).partition("#")
        if table is None:
            raise GraphError("%s: the table is missing" % file)
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
            raise GraphError("a table needs a name: %s#NAME, of letters, digits, _ and -" % base)
        cls = pm.ModuleClass(os.path.join(self.dsp_dir, base))
        import pulsar_license as plic
        data = [s for s in cls.obj.sections if s.name == "seg_dmda" and s.size]
        if len(data) != 1 or cls.numIn or cls.numSyncOut or any(cls.size[k] for k in pm.PM_SEGS) or plic.needs_unlock(cls):
            raise GraphError("%s is not a table" % base)
        try:
            words = base64.b64decode(table, validate=True)
        except (ValueError, TypeError) as e:
            raise GraphError("the table is not base64: %s" % e)
        if len(words) != 4 * cls.size["seg_dmda"]:
            raise GraphError("%s has %d words of 4 bytes, not %g" % (base, cls.size["seg_dmda"], len(words) / 4))
        for n in self.nodes.values():
            if n.kind == "module" and n.mod.cls.name == base + "#" + name and n.mod.cls.table != table:
                raise GraphError("%s#%s is another table already" % (base, name))
        data[0].data = b"".join(words[i:i + 4] + b"\0" for i in range(0, len(words), 4))      # 40 bits each, the last 8 unused
        cls.name, cls.path, cls.table = base + "#" + name, cls.path + "#" + name, table
        return cls

    def load(self, file, dsp=None, name=None, voices=None, table=None):
        """`voices`: voice count of a polyphonic atom (MIDI Voice Control, 16MIX, 32ADD ...), limited to what the
        atom has. Without it the atom keeps its own default, one voice. `table`: see _table_class."""
        if voices is not None:
            voices = int(voices)
            if voices < 1:
                raise GraphError("voices must be 1 or more")
        path = os.path.join(self.dsp_dir, os.path.basename(file))
        cls = pm.ModuleClass(path) if table is None and "#" not in path else self._table_class(file, table)
        if dsp is None:
            dsp = self._pick_dsp(cls, voices)
        try:
            mod, ops = self.rack.load(cls, int(dsp), unlock=self.unlock)
        except Exception as e:
            if type(e).__name__ == "LicenseError":
                raise GraphError("no licence for %s: %s" % (os.path.basename(path), e))
            raise
        self.execute(ops)
        if voices is not None:
            import pulsar_midi as pmid
            try:
                ops = pmid.set_voices_ops(self.rack, mod, voices)
                if not ops:
                    raise GraphError("%s has no voices to set" % cls.name)
                self.execute(ops)
            except Exception:
                self.execute(self._unload_mod(mod))
                raise
        return self.add_node("module", name or cls.long or cls.short, mod)

    # ---- wiring through endpoints: a device port maps to inner module pads (or passes another port through)
    def _src_ep(self, src, out, depth=0):
        """Real source (node id, output) of output `out` of node `src`, or None (silence)."""
        n = self.node(src)
        if n.kind in ("pc_play", "bridge_play", "delay_out", "module", "pc_delay"):
            if out >= len(n.outputs()):
                raise GraphError("%s has no output %d" % (src, out))
            return (src, out)
        if n.kind != "device":
            raise GraphError("%s has no outputs" % src)
        names = n.dev["out_names"]
        if out >= len(names):
            raise GraphError("%s has no output %d" % (src, out))
        port = next(q for q in n.dev["plan"]["ports"] if q["dir"] == "out" and q["name"] == names[out])
        if port.get("no_source"):
            raise GraphError("the MIDI output of %s is not available" % src)
        if port.get("target"):
            key, k = port["target"]
            return (n.dev["inner"][key], k)
        pf = port.get("passthrough_from")
        if isinstance(pf, (list, tuple)):                    # scope_device gives a list of input port names
            pf = next((x for x in pf if x in n.dev["in_names"]), None)
        if pf and depth < 8 and pf in n.dev["in_names"]:
            w = self.wires.get((src, n.dev["in_names"].index(pf)))
            return self._src_ep(w[0], w[1], depth + 1) if w else None
        return None

    def _own_source(self, n, nid, i):
        """What input i of inner module nid of device n reads while the opened port in front of it is not connected."""
        if n.kind != "device" or not n.dev.get("open"):
            return None
        for w in n.dev["plan"]["wires"]:
            if w["in"] == i and n.dev["inner"].get(w["dst_key"]) == nid:
                return (n.dev["inner"][w["src_key"]], w["out"])
        return None

    def _dst_eps(self, dst, inp):
        n = self.node(dst)
        if n.kind in ("module", "pc_delay", "bridge_rec", "trace", "delay_in"):
            if inp >= len(n.inputs()):
                raise GraphError("%s has no input %d" % (dst, inp))
            return [(dst, inp)]
        if n.kind != "device":
            raise GraphError("%s has no wirable inputs" % dst)
        names = n.dev["in_names"]
        if inp >= len(names):
            raise GraphError("%s has no input %d" % (dst, inp))
        port = next(q for q in n.dev["plan"]["ports"] if q["dir"] == "in" and q["name"] == names[inp])
        return [(n.dev["inner"][k], i) for k, i in port.get("targets") or []]

    def _link(self, ep, dnid, i):
        """Wire source endpoint ep (or silence when None) to input i of module dnid."""
        dn, copy = self.nodes[dnid], None
        if dn.kind == "pc_delay":
            self._link_pc_delay(ep, dnid, i)
            return
        if dn.kind == "bridge_rec":
            self._link_bridge(ep, i)
            return
        if dn.kind == "trace":
            self._link_trace(ep, i)
            return
        if dn.kind == "delay_in":
            self._link_line(ep, i)
            return
        if ep is None:
            ops = self.rack.disconnect(dn.mod, i)
        elif self.nodes[ep[0]].kind == "pc_delay":          # tap k -> PC window slot (broadcast)
            ops = self.rack.link_input(dn.mod, i, self.nodes[ep[0]].pcd.tap_addr(ep[1]))
        elif ep[0] == "pc_play":
            if ep[1] not in (0, 1):
                raise GraphError("pc_play has outputs 0 and 1")
            ops = self.rack.link_input(dn.mod, i, 0xC000 + 2 * pl.PLAY_SLOTS[ep[1]])  # broadcast
        elif ep[0] == "delay_out":
            ops = self.rack.link_input(dn.mod, i, 0xC000 + 2 * pdl.GLIDE_SLOTS[ep[1]])
        elif ep[0] == "bridge_play":
            ops = self.rack.link_input(dn.mod, i, 0xC000 + 2 * pl.BRIDGE_PLAY_SLOTS[ep[1]])
        else:
            src = self.nodes[ep[0]].mod
            if ep[0] == "pc_midi" and dn.mod.dsp != src.dsp and self.midi_fifo is not None:
                src = self._midi_copy(dn.mod.dsp)
                copy = dn.mod.dsp
            ops = self.rack.connect(src, ep[1], dn.mod, i)
        self.execute(ops)
        self.values.pop((dnid, i), None)
        self._midi_readers.pop((dnid, i), None)
        if copy is not None:
            self._midi_readers[dnid, i] = copy
        self._drop_midi_copies()

    # ---- the bridge: channels between a program on the PC and any DSP (second PCM device, pulsar_uapi.h SET_BRIDGE)
    def start_bridge(self):
        """False when the driver has no bridge: an older one, or a program that does not let go of the old stream."""
        # An idle slot repeats its window of 128 words, random after power-on
        for slot in pl.BRIDGE_PLAY_SLOTS:
            for k in range(0x80):
                self.b.bar.wr(pl.SRAM + 0x80 * slot + k, 0)
        n = len(pl.BRIDGE_PLAY_SLOTS)
        for tries in range(20):
            try:
                pl.set_bridge(self.b.bar, pl.BRIDGE_PLAY_SLOTS[:n], [0] * n)
                break
            except OSError as e:
                if e.errno == errno.ENOTTY and n > 16:      # a driver of the time when there were 16
                    n = 16
                    continue
                if e.errno != errno.EBUSY or tries == 19:
                    print("pulsard: no bridge channels: %s" % e, flush=True)
                    return False
                time.sleep(.1)
        self.bridge_cap = [0] * n
        for nid, title in (("bridge_play", "Bridge Playback"), ("bridge_rec", "Bridge Record")):
            self.nodes[self.add_node(nid, title, fixed=True, nid=nid)].channels = n
        return True

    def _capture_slot(self, ep):
        """The slot of a DSP output that the card's bus master can take to the PC."""
        src = self.nodes[ep[0]]
        if src.kind != "module" or ep[1] < src.mod.cls.numAsyncOut:
            raise GraphError("%s output %d cannot go to the PC: no audio output of a module" % ep)
        addr, ops = self.rack.share_sync_output(src.mod, ep[1] - src.mod.cls.numAsyncOut)
        self.execute(ops)
        return (addr - 0xC000) // 2

    # ---- traces: an output wired to node "trace" is written into a ring in the PC's memory, for a scope (DELAY_READ)
    def start_traces(self):
        """False when the driver cannot record."""
        try:
            end = pdl.record_read(self.b.bar, 0, 0, 0)[0]
        except pdl.DelayError as e:
            print("pulsard: no signal traces: %s" % e, flush=True)
            return False
        self.trace_clock = (pdl.RECORD_LEN + end, time.monotonic())
        self.add_node("trace", "Signal Traces", fixed=True, nid="trace")
        return True

    def _link_trace(self, ep, ch):
        slot = None if ep is None else self._capture_slot(ep)
        old = self.trace_rings.get(ch)
        if old and old[0] == slot:
            return
        if slot is not None and (slot in self.bridge_cap or slot in self.pc_rec_slots or slot in self.delay_slots.values()):
            raise GraphError("%s output %d is on its way to the PC already, one channel for each output" % ep)
        try:
            if slot is not None:                          # inputs with the same source share its ring
                ring = next((r for r in self.trace_rings.values() if r[0] == slot), None)
                self.trace_rings[ch] = ring or (slot, pdl.record_alloc(self.b.bar, slot))
            else:
                self.trace_rings.pop(ch, None)
            if old and old not in self.trace_rings.values():
                pdl.delay_free(self.b.bar, old[1])
        except pdl.DelayError as e:
            raise GraphError(str(e))

    def trace(self, channels, since=None):
        """What the given inputs of node "trace" recorded from position `since` on, at most pdl.RECORD_MAX samples.
        Positions count samples since the daemon started. All channels are of the same moments."""
        if "trace" not in self.nodes:
            raise GraphError("the driver cannot record signals")
        end = pdl.record_read(self.b.bar, 0, 0, 0)[0]
        total, then = self.trace_clock
        now = time.monotonic()
        guess = total + (now - then) * self.rate          # the card's counter has 15 bits, the clock tells how often it went round
        at = end + round((guess - end) / pdl.RECORD_LEN) * pdl.RECORD_LEN
        if at < total:
            at += pdl.RECORD_LEN
        self.trace_clock = (at, now)
        start = at if since is None else min(at, max(int(since), at - pdl.RECORD_MAX))
        data = []
        for ch in channels:
            ring = self.trace_rings.get(int(ch))
            raw = None if ring is None else pdl.record_read(self.b.bar, ring[1], start % pdl.RECORD_LEN, at - start)[1]
            data.append(None if raw is None else base64.b64encode(raw).decode())
        return {"from": start, "to": at, "data": data}

    # ---- delay lines in the PC's memory whose time is a signal (pulsar_uapi.h, PULSAR_DELAY_GLIDE)
    def start_delay_lines(self):
        """False when the driver has none."""
        if not pdl.glide_supported(self.b.bar):
            print("pulsard: no gliding delay lines in this driver", flush=True)
            return False
        for slot in pdl.GLIDE_SLOTS:                      # random after power-on, and read before a line exists
            for k in range(0x80):
                self.b.bar.wr(pl.SRAM + 0x80 * slot + k, 0)
        self.add_node("delay_in", "Delay Line Inputs", fixed=True, nid="delay_in")
        self.add_node("delay_out", "Delay Line Outputs", fixed=True, nid="delay_out")
        return True

    def _link_line(self, ep, i):
        slot = None if ep is None else self._capture_slot(ep)
        if slot == self.delay_slots.get(i):
            return
        if slot is not None and (slot in self.bridge_cap or slot in self.pc_rec_slots or slot in self.delay_slots.values()
                                 or slot in [s for s, _ in self.trace_rings.values()]):
            raise GraphError("%s output %d is on its way to the PC already, one channel for each output" % ep)
        k, was = i // 2, self.delay_slots.pop(i, None)
        if slot is not None:
            self.delay_slots[i] = slot
        try:
            if k in self.delay_lines:
                pdl.delay_free(self.b.bar, self.delay_lines.pop(k), (pdl.GLIDE_SLOTS[k],))
            if 2 * k in self.delay_slots and 2 * k + 1 in self.delay_slots:
                self.delay_lines[k] = pdl.glide_alloc(self.b.bar, self.delay_slots[2 * k], self.delay_slots[2 * k + 1], pdl.GLIDE_SLOTS[k])
        except pdl.DelayError as e:
            self.delay_slots.pop(i, None)
            if was is not None:
                self.delay_slots[i] = was
            raise GraphError(str(e))

    def _link_bridge(self, ep, ch):
        slot = 0
        if ep is not None:
            slot = self._capture_slot(ep)
            taken = [k for k, s in enumerate(self.bridge_cap) if s == slot and k != ch]
            if taken or slot in self.pc_rec_slots or slot in [s for s, _ in self.trace_rings.values()] + list(self.delay_slots.values()):
                raise GraphError("%s output %d is on its way to the PC already, one channel for each output" % ep)
        want = list(self.bridge_cap)
        want[ch] = slot
        if want != self.bridge_cap:
            pl.set_bridge(self.b.bar, pl.BRIDGE_PLAY_SLOTS[:len(want)], want)
            self.bridge_cap = want

    def _refresh_from(self, dev):
        """Re-link everything fed by the outputs of device `dev` (after its inputs or switches changed)."""
        for (d, i), (s_, o) in list(self.wires.items()):
            if s_ == dev:
                ep = self._src_ep(s_, o)
                for dn, ii in self._dst_eps(d, i):
                    self._link(ep, dn, ii)

    def connect(self, src, out, dst, inp):
        if self.node(dst).kind not in ("module", "device", "bridge_rec", "trace", "delay_in"):
            raise GraphError("%s has no wirable inputs" % dst)
        targets = self._dst_eps(dst, inp)
        ep = self._src_ep(src, out)
        prev = self.wires.get((dst, inp))
        self.wires[(dst, inp)] = (src, out)
        if self._is_dynamic(src) or self._is_dynamic(dst):
            try:                                 # a mixer channel appears when its pad gets connected
                if prev is not None and prev[0] != src:
                    self._restructure(prev[0])
                self._restructure(src)
                self._restructure(dst)
            except Exception:
                if prev is None:
                    self.wires.pop((dst, inp), None)
                else:
                    self.wires[(dst, inp)] = prev
                raise
            targets = self._dst_eps(dst, inp)
            ep = self._src_ep(src, out)
        for dn, i in targets:
            try:
                self._link(ep, dn, i)
            except Exception:
                if self.nodes[dst].kind in ("bridge_rec", "trace", "delay_in"):     # still carries what it did
                    self.wires.pop((dst, inp))
                    if prev is not None:
                        self.wires[(dst, inp)] = prev
                raise
        self.values.pop((dst, inp), None)
        if self.nodes[dst].kind == "device":
            self._refresh_from(dst)

    def _is_dynamic(self, nid):
        n = self.nodes.get(nid)
        return n is not None and n.kind == "device" and bool(n.dev["plan"].get("dynamic_ports"))

    def disconnect(self, dst, inp):
        dn = self.node(dst)
        if dn.kind not in ("module", "device", "bridge_rec", "trace", "delay_in"):
            raise GraphError("%s inputs cannot be changed" % dst)
        for t, i in self._dst_eps(dst, inp):
            self._link(self._own_source(dn, t, i), t, i)
        w = self.wires.pop((dst, inp), None)
        self.values.pop((dst, inp), None)
        if w is not None and self._is_dynamic(w[0]):
            self._restructure(w[0])
        if self._is_dynamic(dst):
            self._restructure(dst)
        if dn.kind == "device":
            self._refresh_from(dst)

    def set_value(self, nid, inp, value):
        n = self.node(nid)
        if n.kind == "pc_delay":
            try:
                n.pcd.set_pad(self.b.bar, inp, int(value))
            except pdl.DelayError as e:
                raise GraphError(str(e))
            self.wires.pop((nid, inp), None)
            self.values[(nid, inp)] = int(value) & 0xFFFFFFFF
            return
        if n.kind != "module":
            raise GraphError("%s has no settable inputs" % nid)
        if n.fixed:
            raise GraphError("%s is part of the base configuration (levels are in the ALSA mixer)" % nid)
        self.execute(self.rack.set_in_pad(n.mod, inp, int(value) & 0xFFFFFFFF))
        if self._midi_readers.pop((nid, inp), None) is not None:
            self._drop_midi_copies()
        self.wires.pop((nid, inp), None)
        self.values[(nid, inp)] = int(value) & 0xFFFFFFFF

    def set_many(self, values):
        """[[id, input, value], ...] for inputs that a program moves all the time. All or none. Only inputs that have a value from
        `set`: a request may come late, after a change of the graph, and must not take the place of a wire. `status` and projects
        keep the value of `set`."""
        ops = []
        for nid, i, v in values:
            n = self.node(nid)
            if n.kind != "module" or n.fixed or n.parent is not None or (nid, i) not in self.values:
                raise GraphError("%s: input %s has no value to move" % (nid, i))
            ops += self.rack.set_in_pad(n.mod, i, v & 0xFFFFFFFF)
        self.execute(ops)

    def unload(self, nid, _inner=False):
        n = self.node(nid)
        if n.fixed:
            raise GraphError("%s is part of the base configuration" % nid)
        if n.parent is not None and not _inner:
            raise GraphError("%s belongs to device %s: remove the device" % (nid, n.parent))
        if n.kind == "device":
            n.dev["unloading"] = True
        for (d, i), (s_, o) in list(self.wires.items()):
            if s_ == nid and d != "pc_rec":
                self.disconnect(d, i)
        for (d, i) in list(self.wires):
            if d == nid:
                self.wires.pop((d, i))
        if n.kind == "device":
            self._teardown(n)
        elif n.kind == "pc_delay":
            self._free_pc_delay(n)
        else:
            self.execute(self._unload_mod(n.mod))
        for k in [k for k in self.exported if k[0] == nid]:
            self.host_words.release(self.exported.pop(k))
        for k in [k for k in self.values if k[0] == nid]:
            self.values.pop(k)
        del self.nodes[nid]
        for k in [k for k in self._midi_readers if k[0] == nid]:
            self._midi_readers.pop(k)
        self._drop_midi_copies()

    # ---- SCOPE devices (.dev): several DSP modules + internal wires + parameters with units (scope_device.py)
    def _device_path(self, file):
        path = file if os.path.isabs(file) else os.path.join(self.devices_dir or "", file)
        if not os.path.isfile(path):
            raise GraphError("device file not found: %s" % file)
        return path

    # ---- MIDI from the PC (ALSA sequencer client "Pulsar2 MIDI" -> SNC2MIDI FIFO, docs/midi_synths.md)
    def _midi_copy(self, dsp):
        """The MIDI source module on `dsp`, loaded when a module there is first wired to PC MIDI In."""
        import pulsar_midi as pmid
        if dsp not in self.midi_fifo.fifos:
            mod, ops, info = pmid.midi_source_ops(self.rack, dsp, self.dsp_dir)
            self.execute(ops)
            f = pmid.ScopeMidiFifo(self.b, info, lock=self.lock)
            f.mod = mod
            self.midi_fifo.fifos[dsp] = f
        return self.midi_fifo.fifos[dsp].mod

    def _drop_midi_copies(self):
        if self.midi_fifo is None or len(self.midi_fifo.fifos) < 2:
            return
        for d in set(self.midi_fifo.fifos) - {self.midi_dsp} - set(self._midi_readers.values()):
            f = self.midi_fifo.fifos.pop(d)
            f.closed = True                      # commands hold the lock, the MIDI thread writes under it
            self.execute(self._unload_mod(f.mod))

    def start_midi(self, dsp=2, client=True):
        name = card_names(self.b.type)[2]
        import pulsar_midi as pmid
        mod, ops, info = pmid.midi_source_ops(self.rack, dsp, self.dsp_dir)
        self.execute(ops)
        nid = self.add_node("module", "PC MIDI In", mod, fixed=True, nid="pc_midi")
        self.midi_fifo = pmid.MidiFanOut()
        fifo = self.midi_fifo.fifos[dsp] = pmid.ScopeMidiFifo(self.b, info, lock=self.lock)
        fifo.mod = mod
        if not client:
            return nid
        try:
            self.midi_bridge = pmid.MidiBridge(self.midi_fifo, name)
        except Exception as e:                     # no ALSA sequencer (e.g. dry run in a container)
            print("pulsard: MIDI client unavailable: %s" % e, flush=True)
            return nid
        threading.Thread(target=self.midi_bridge.serve, daemon=True, name="midi").start()
        print("pulsard: ALSA MIDI client '%s' ready (PC MIDI In on DSP%d)" % (name, dsp), flush=True)
        return nid

    def start_midi_sockets(self, client=True):
        """MIDI IN and OUT of the card's plate as an ALSA port. The modules are no nodes: nobody can take them apart."""
        plate = self.b.plate_id
        if plate not in boards.P_PLATES and not (self.b.dry_run and plate not in boards.PLATES):   # a simulated card names none
            return False
        import pulsar_midi as pmid
        try:
            mods, ops, ring, fifo = pmid.midi_socket_ops(self.rack, self.dsp_dir)
        except (pm.LinkError, OSError) as e:
            print("pulsard: no MIDI sockets: %s" % e, flush=True)
            return False
        self.execute(ops)
        reader = pmid.SocketReader(self.b, ring, self.lock)
        writer = pmid.SocketWriter(pmid.ScopeMidiFifo(self.b, fifo, lock=self.lock))
        self.midi_sockets = {"modules": mods, "reader": reader, "writer": writer}
        if client:
            name = card_names(self.b.type)[2] + " Socket"
            try:
                bridge = self.midi_sockets["bridge"] = pmid.SocketBridge(reader, writer, name)
            except Exception as e:
                print("pulsard: no ALSA port for the MIDI sockets: %s" % e, flush=True)
                return True
            threading.Thread(target=bridge.serve, daemon=True, name="midi-sockets").start()
            print("pulsard: ALSA MIDI client '%s' ready (MIDI IN and OUT of the card)" % name, flush=True)
        return True

    # built-in instruments made of unprotected SCOPE modules (factory synths carry copy-protection atoms)
    BUILTINS = {"builtin:test_synth": "Pulsar Test Synth"}

    def builtin_entries(self):
        return [{"file": "builtin:test_synth", "name": "Pulsar Test Synth (4 voices)", "category": "Instruments",
                 "cycles": 0, "modules": 0, "inputs": ["MIDI In"], "outputs": ["Out"],
                 "params": ["Attack", "Decay", "Sustain", "Release", "Waveform", "Volume"]}]

    def _build_test_synth(self, dev_id, dsp, voices=4):
        import pulsar_midi as pmid
        import scope_device as sd
        inner, keys = {}, []

        def mod(file, key):
            nid = self.load(file, dsp, key)
            self.nodes[nid].parent = dev_id
            inner[key] = nid
            keys.append(key)
            return self.nodes[nid].mod

        mvc = mod(pmid.MVC_EASY16, "MVC")
        mix = mod("16MIX.dsp", "Mixer")
        lay_mvc, lay_mix = sd.voice_layout(mvc.cls), sd.voice_layout(mix.cls)
        voices = max(1, min(voices, lay_mvc["n"], lay_mix["n"]))
        ops = pmid.set_voices_ops(self.rack, mvc, voices) + pmid.set_voices_ops(self.rack, mix, voices)
        # Tune Tab (in 1) is left alone: its default input word points at Tunedef.ol's tunedeftab (absolute phase
        # increments, per sample rate); a table of zeros would give every note frequency 0
        ops += self.rack.set_in_pad(mvc, 3, 16)                                   # omni
        ops += self.rack.set_in_pad(mix, 0, 0x7FFFFFFF // voices)                 # master gain 1/voices
        self.execute(ops)
        out = mod("LINVOL.dsp", "Out")
        for v in range(voices):
            osc = mod("MMOSC6.dsp", "Osc%d" % v)
            eg = mod("ADSR-EG5.dsp", "Env%d" % v)
            vca = mod("LINVOL.dsp", "VCA%d" % v)
            ops = self.rack.connect(mvc, sd.voice_out_pad(lay_mvc, 8, v), osc, 0)      # frequency
            ops += self.rack.connect(mvc, sd.voice_out_pad(lay_mvc, 7, v), eg, 0)      # gate
            ops += self.rack.connect(eg, 0, mvc, sd.voice_in_pad(lay_mvc, 8, v))       # voice release sync
            ops += self.rack.connect(osc, 0, vca, 0)
            ops += self.rack.connect(eg, 1, vca, 1)
            ops += self.rack.connect(vca, 0, mix, sd.voice_in_pad(lay_mix, 1, v))
            ops += self.rack.set_in_pad(eg, 8, 5)                                   # slope
            self.execute(ops)
        self.execute(self.rack.connect(mix, 0, out, 0))
        envs = [k for k in keys if k.startswith("Env")]
        oscs = [k for k in keys if k.startswith("Osc")]
        ms = lambda i: {"kind": "ms", "keys": envs, "in": i}                     # noqa: E731
        params = [
            {"name": "Attack", "unit": "ms", "min": 1, "max": 5000, "default": 5, "curve": "log", "b": ms(4)},
            {"name": "Decay", "unit": "ms", "min": 1, "max": 5000, "default": 300, "curve": "log", "b": ms(5)},
            {"name": "Sustain", "unit": "%", "min": 0, "max": 100, "default": 70, "curve": "lin",
             "b": {"kind": "pct", "keys": envs, "in": 6}},
            {"name": "Release", "unit": "ms", "min": 1, "max": 10000, "default": 250, "curve": "log", "b": ms(7)},
            {"name": "Waveform", "unit": "", "min": 0, "max": 5, "default": 4, "curve": "lin", "discrete": True,
             "b": {"kind": "int", "keys": oscs, "in": 1}},
            {"name": "Volume", "unit": "dB", "min": -60, "max": 0, "default": -20, "curve": "db",
             "b": {"kind": "db", "keys": ["Out"], "in": 1}},
        ]
        plan = {"name": "Pulsar Test Synth", "order": keys, "modules": [], "wires": [], "consts": [],
                "dsp_cycles": sum(mod_cycles(self.nodes[n].mod) for n in inner.values()), "params": params,
                "ports": [{"name": "MIDI In", "dir": "in", "sync": False, "midi": True,
                           "target": ["MVC", 0], "targets": [["MVC", 0]]},
                          {"name": "Out", "dir": "out", "sync": True, "target": ["Out", 0], "targets": [["Out", 0]]}]}
        return plan, inner

    def _builtin_raw(self, q, value):
        b = q["b"]
        if b["kind"] == "ms":
            return [(k, b["in"], int(round(value * self.rate / 1000.0))) for k in b["keys"]]
        if b["kind"] == "pct":
            return [(k, b["in"], min(0x7FFFFFFF, int(value / 100.0 * 0x7FFFFFFF))) for k in b["keys"]]
        if b["kind"] == "db":
            return [(k, b["in"], 0 if value <= q["min"] else min(0x7FFFFFFF, int(10 ** (value / 20.0) * 0x7FFFFFFF)))
                    for k in b["keys"]]
        return [(k, b["in"], int(round(value)) & 0xFFFFFFFF) for k in b["keys"]]

    def _open_inputs(self, p, opened, name):
        """Plan with more input ports: inputs of modules inside the device.  Its own wires stay in the plan."""
        import pulsar_license as plic
        if not isinstance(opened, list) or not all(isinstance(o, dict) and o.get("name") and o.get("to") for o in opened):
            raise GraphError("open: a list of names and the inputs they lead to is needed")
        if p.get("voices", 1) != 1:
            raise GraphError("inputs of %s can only be opened with one voice" % name)
        cls = {m["key"]: pm.ModuleClass(os.path.join(self.dsp_dir, m["dsp_file"])) for m in p["modules"] if m.get("dsp_file")}
        licence = {k for k, c in cls.items() if plic.needs_unlock(c)}
        source = {(w["dst_key"], w["in"]): w["src_key"] for w in p["wires"]}
        knobs = {(c["key"], c["in"]) for c in p["consts"]} | \
                {(t.get("key"), t.get("in")) for q in p["params"] for t in q.get("targets") or [] if isinstance(t, dict)}
        taken = {tuple(t) for q in p["ports"] if q["dir"] == "in" for t in q.get("targets") or []}
        names, ports = {q["name"] for q in p["ports"]}, list(p["ports"])
        for o in opened:
            targets, kinds = [], set()
            for key, i in o["to"]:
                if key not in cls:
                    raise GraphError("open: %s has no module %s" % (name, key))
                pad = next((x for x in cls[key].pads if x.kind == "in" and x.num == i), None)
                if pad is None:
                    raise GraphError("open: %s has no input %s" % (key, i))
                if key in licence or source.get((key, i)) in licence:
                    raise GraphError("open: %s input %d belongs to the licence check" % (key, i))
                if (key, i) in knobs:
                    raise GraphError("open: %s input %d belongs to a control of the device" % (key, i))
                if (key, i) in taken:
                    raise GraphError("open: %s input %d is already a port" % (key, i))
                taken.add((key, i))
                kinds.add(pad.sync)
                targets.append([key, i])
            if len(kinds) != 1:
                raise GraphError("open: the inputs behind %s are not of the same kind" % o["name"])
            if o["name"] in names:
                raise GraphError("open: %s already has a port %s" % (name, o["name"]))
            names.add(o["name"])
            ports.append({"name": o["name"], "dir": "in", "sync": kinds.pop(), "midi": False, "target": targets[0],
                          "targets": targets})
        return dict(p, ports=ports)

    def _plan(self, path, switch_values=None, voices=None, opened=None):
        """Checked plan of a device; one with a note input (synth) is expanded for `voices` voices, default 1."""
        import scope_device as sd
        if voices is not None and int(voices) < 1:
            raise GraphError("voices must be 1 or more")
        p = sd.plan(path, self.dsp_dir, switch_values or None)
        if p.get("needs_midi"):
            p = sd.voice_plan(path, int(voices or 1), self.dsp_dir, base=p)
        elif voices is not None:
            raise GraphError("%s has no voices to set" % os.path.basename(path))
        if not p.get("complete"):
            raise GraphError("%s cannot be built yet: %s" % (os.path.basename(path),
                                                            "; ".join(p.get("unsupported") or ["incomplete"])))
        missing = self.unlicensed(p)
        if missing:
            raise GraphError("%s needs a SCOPE licence you do not have: %s" % (os.path.basename(path), ", ".join(missing)))
        if p.get("needs_midi"):                                                   # after the licence check
            p = sd.without_controller_filter(p)
        return self._open_inputs(p, opened, os.path.basename(path)) if opened else p

    def unlicensed(self, p):
        """Names of the plan's licensed modules (magicProt + seg_id) not covered by the user's key file."""
        import pulsar_license as plic
        out = []
        for m in p["modules"]:
            if m.get("kind") == "pc_delay" or not m.get("dsp_file"):
                continue
            cls = pm.ModuleClass(os.path.join(self.dsp_dir, m["dsp_file"]))
            if plic.needs_unlock(cls):
                if self.lic is None or self.lic.find(plic.module_seg_id(cls)) is None:
                    out.append(m["dsp_file"])
        return sorted(set(out))

    def load_device(self, file, dsp=None, title=None, params=None, structure=None, voices=None, open=None):
        """Build a SCOPE device as one node.  `structure` = plan inputs of dynamic devices (docs/device_format.md
        §10): {"@connected": [port names]} for the mixers whose channels exist only while their pads are
        connected; knob overrides are set through the structure parameters instead.
        `voices`: devices with a note input only; they always run on one DSP.
        `open`: more input ports, see _open_inputs."""
        import scope_device as sd
        if file in self.BUILTINS:
            if open:
                raise GraphError("%s has no inputs to open" % file)
            return self._load_builtin(file, dsp, title, params)
        path = self._device_path(file)
        p0 = self._plan(path, voices=voices, opened=open)
        sv = {}
        if p0.get("dynamic_ports"):                 # pulsard state: nothing is connected to a new device
            sv["@connected"] = sorted(set((structure or {}).get("@connected") or []) & set(p0["dynamic_ports"]))
        # routing switch / structure controls given up front: one plan instead of a re-plan per control
        plist = {q["name"]: q for q in self._params_list(p0)}
        for name, v in (params or {}).items():
            if name in plist and "b" not in plist[name] and v is not None:
                for key, inp, raw in sd.targets_raw(plist[name], float(v), self.rate):
                    if inp == "switch":
                        sv[key] = raw
        p = self._plan(path, sv, voices, open) if sv else p0
        dev_id = "n%d" % self._next
        self._next += 1
        rel = os.path.relpath(path, self.devices_dir) if self.devices_dir and path.startswith(self.devices_dir) else path
        node = Node(dev_id, "device", title or p["name"], dsp=dsp)
        node.dev = {"file": rel, "path": path, "plan": p, "switch_values": sv, "applied": dict(sv), "inner": {},
                    "in_names": [q["name"] for q in p["ports"] if q["dir"] == "in"],
                    "out_names": [q["name"] for q in p["ports"] if q["dir"] == "out"],
                    "params_list": self._params_list(p), "params": {}, "user_params": set(),
                    "host_funcs": self._host_funcs(p), "dsps": [], "voices": p.get("voices"),
                    "open": open}
        self.nodes[dev_id] = node
        wish = [dsp]
        if dsp is None and p.get("needs_midi"):              # one whole DSP is wanted: the next one if memory is short
            budget = CORE_CLOCK / self.rate * (1 - CYCLE_RESERVE)
            wish = [d for d in sorted(self.dsp_order, key=lambda x: x != self.midi_dsp)
                    if self._dsp_cycles(d) + p["dsp_cycles"] <= budget] or [None]
        for k, d in enumerate(wish):
            try:
                self._build(node, d)
                break
            except Exception:
                self._teardown(node)
                if k + 1 == len(wish):
                    del self.nodes[dev_id]
                    raise
        for q in node.dev["params_list"]:
            node.dev["params"][q["name"]] = q.get("default")
        for name, v in (params or {}).items():
            if name in node.dev["params"] and v is not None:
                self.set_param(dev_id, name, v)
        return dev_id

    def _build(self, n, dsp=None):
        """Load and wire all modules of the device's current plan (n.dev["inner"] must be empty)."""
        import scope_device as sd
        p, inner = n.dev["plan"], n.dev["inner"]
        place = self._place(p, [m for m in p["modules"] if m.get("kind") != "pc_delay"], dsp, p["name"],
                            prefer=n.dev["dsps"] if p.get("needs_midi") else None)      # rebuilt: stays where it was
        for key in p["order"]:
            m = next(x for x in p["modules"] if x["key"] == key)
            if m.get("kind") == "pc_delay":
                nid = self._new_pc_delay(m, key)
            else:
                nid = self.load(m["dsp_file"], place[key], key.split("/")[-1])
            self.nodes[nid].parent = n.id
            inner[key] = nid
        self._set_voices(p, inner)
        self._set_tables(p, inner)
        self._setup_pc_delays(p, inner)          # before the wires: sources move to comm slots
        for w in p["wires"]:
            if self.nodes[inner[w["dst_key"]]].kind == "pc_delay" and w["in"] == 0:
                continue                         # done by _setup_pc_delays
            self._link((inner[w["src_key"]], w["out"]), inner[w["dst_key"]], w["in"])
        for c in p["consts"]:
            self.set_value(inner[c["key"]], c["in"], sd.const_raw(c, self.rate))
        n.dev["dsps"] = sorted({self.nodes[x].dsp for x in inner.values() if self.nodes[x].dsp is not None})
        n.dsp = n.dev["dsps"][0] if n.dev["dsps"] else dsp
        self._push_host_funcs(n)
        for k, name in enumerate(n.dev["in_names"]):         # pads already wired (rebuild)
            w = self.wires.get((n.id, k))
            if w:
                port = next((q for q in p["ports"] if q["dir"] == "in" and q["name"] == name), None)
                ep = self._src_ep(*w)
                for key, i in (port or {}).get("targets") or []:
                    self._link(ep, inner[key], i)

    def _teardown(self, n):
        inner = n.dev["inner"]
        order = [k for k in reversed(n.dev["plan"]["order"]) if k in inner] + \
                [k for k in inner if k not in n.dev["plan"]["order"]]
        for k in order:
            nid = inner.pop(k)
            if nid in self.nodes:
                try:
                    self.unload(nid, _inner=True)
                except Exception:
                    pass

    def _rebuild(self, n):
        """Unload every module of the device and build it again from its switch values (keeps the node, its
        external wires and the parameter values)."""
        self._teardown(n)
        p = self._plan(n.dev["path"], n.dev["switch_values"], n.dev.get("voices"), n.dev.get("open"))
        p = self._all_ports(n, p)
        n.dev.update(plan=p, params_list=self._params_list(p), host_funcs=self._host_funcs(p))
        for q in n.dev["params_list"]:                       # controls that appear with a switch
            n.dev["params"].setdefault(q["name"], q.get("default"))
        self._build(n)
        n.dev["applied"] = dict(n.dev["switch_values"])
        for name in sorted(n.dev.get("user_params") or ()):
            if name in n.dev["params"] and any(q["name"] == name for q in n.dev["params_list"]):
                self.set_param(n.id, name, n.dev["params"][name], _reapply=True)
        self._refresh_from(n.id)

    @staticmethod
    def _params_list(p):
        return [q for q in p["params"] if not q.get("hidden") and (q.get("targets") or q.get("inactive"))]

    @staticmethod
    def _host_funcs(p):
        return [dict(h, state=dict(h["state"])) for h in p.get("host_funcs") or []]

    def _set_voices(self, p, inner, only=None):
        """SetVoices of the single-instance polyphonic modules (32ADD bus adders: number of inputs summed)."""
        import pulsar_midi as pmid
        for sv in p.get("set_voices") or []:
            if sv["key"] in inner and (only is None or sv["key"] in only):
                self.execute(pmid.set_voices_ops(self.rack, self.nodes[inner[sv["key"]]].mod, sv["voices"]))

    def _set_tables(self, p, inner, only=None):
        """Tables stored in the device (velocity, aftertouch, key follow).  One that is all zero was never filled in:
        the module keeps its own.  This matters for the tuning, where zeros would give every note frequency 0."""
        import pulsar_midi as pmid
        for t in p.get("tables") or []:
            if any(t["values"]) and t["key"] in inner and (only is None or t["key"] in only):
                self.execute(pmid.table_ops(self.rack, self.nodes[inner[t["key"]]].mod, t["in"], t["values"],
                                            t["elements"]))

    def _push_host_funcs(self, n, only=None):
        """Write the outputs of the emulated host scripts (Pan, Ch1632X ...) from their current state."""
        import scope_device as sd
        for hf in n.dev.get("host_funcs") or []:
            if only is not None and hf["key"] not in only:
                continue
            for key, inp, raw in sd.host_func_outputs(hf, self.rate):
                if inp == "host":
                    rows = sd.host_func_update(n.dev["host_funcs"], key, raw[0], raw[1], self.rate)
                else:
                    rows = [(key, inp, raw)]
                for k2, i2, r2 in rows:
                    if i2 not in ("switch", "host") and k2 in n.dev["inner"]:
                        self.set_value(n.dev["inner"][k2], i2, r2)

    def _sync_slots_left(self, d):
        return self._fresh_slots(self.rack.dsp[d]) + len(self._slot_pool.get(d, ())) + len(self._idle_slots(d))

    def _control_wires(self, p):
        """Wires of a plan whose source is an async output: values, messages, addresses of tables."""
        import scope_device as sd
        file = {m["key"]: m["dsp_file"] for m in p["modules"] if m.get("dsp_file")}
        for w in p["wires"]:
            if w["src_key"] in file and w["dst_key"] in file:
                c = sd.module_class(self.dsp_dir, file[w["src_key"]])
                if not isinstance(c, Exception) and w["out"] < c.numAsyncOut:
                    yield w

    def _place(self, p, mods, dsp=None, name="device", prefer=None, grow=False):
        """DSP of every plan module in `mods`: fixed modules keep theirs; the rest goes on one DSP when it fits
        (least loaded, DSP0/1 last), else the device tree is split over several DSPs (whole sub-trees first,
        so a mixer channel stays together; never between modules that a control wire joins).  Cross-DSP sync wires need a slot in the source DSP's sync block."""
        import scope_device as sd
        budget = CORE_CLOCK / self.rate * (1 - CYCLE_RESERVE)
        load = {d: self._dsp_cycles(d) for d in range(len(self.rack.dsp))}
        out = {}
        free = []
        for m in mods:
            if m.get("fixed_dsp") is not None:
                out[m["key"]] = m["fixed_dsp"]
                load[m["fixed_dsp"]] += m["cycles"] or 0
            else:
                free.append(m)
        order = self.dsp_order
        need = sum(m["cycles"] or 0 for m in free)
        if p.get("needs_midi"):
            # notes and gates are async; such wires between DSPs are not safe, so a synth is never split. It can run on
            # any DSP: PC MIDI In gets a copy there
            if dsp is None and prefer:
                dsp = prefer[0]                      # new modules of a synth that is running
            ds = [int(dsp)] if dsp is not None else sorted(order, key=lambda x: x != self.midi_dsp)
            ds = [d for d in ds if all(x == d for x in out.values())]
            d = next((d for d in ds if load[d] + need <= budget), None)
            if d is None:
                raise GraphError("%s must run on one DSP: it needs %d cycles, at most %d are free on DSP%s"
                                 % (name, need, max([0] + [budget - load[d] for d in ds]), "/".join(map(str, ds))))
            return dict(out, **{m["key"]: d for m in free})
        if dsp is not None:
            for m in free:
                out[m["key"]] = int(dsp)
            return out
        if not free:
            return out
        # many host delay lines = many capture slots: only the last DSP's sync block can grow past 11 (pc_delay.md §6)
        last = len(self.rack.dsp) - 1
        if len(p.get("pc_delays") or []) > 8 and load[last] + need <= budget:
            return dict(out, **{m["key"]: last for m in free})
        room = {d: _Room(self.rack.dsp[d], self.dsp_dir) for d in load}
        fits = [d for d in order if load[d] + need <= budget and room[d].fits(free)]
        near = [d for d in (prefer or ()) if d in fits]        # a growing device stays where it is
        if grow and not near:
            raise _NeedRebuild()                 # place the whole device again (split by sub-trees)
        if near or fits:
            d = near[0] if near else min(fits, key=lambda x: (load[x], order.index(x)))
            return dict(out, **{m["key"]: d for m in free})
        # split: tree of module keys. What a control wire joins is one item and stays together: such a wire between DSPs is not safe
        # (tables are passed by address, that only means something on one DSP).
        parent = {m["key"]: m["key"] for m in free}

        def top(k):
            while parent[k] != k:
                k = parent[k]
            return k

        for w in self._control_wires(p):
            if w["src_key"] in parent and w["dst_key"] in parent:
                parent[top(w["src_key"])] = top(w["dst_key"])
        units = {}
        for m in free:
            units.setdefault(top(m["key"]), []).append(m)
        root = {"units": [], "kids": {}}
        for u in units.values():
            paths = [m["key"].split("/")[1:] for m in u]
            node = root
            for comp in (os.path.commonprefix(paths) if len(u) > 1 else paths[0]):
                node = node["kids"].setdefault(comp, {"units": [], "kids": {}})
            node["units"].append(u)
        wired = {}
        for w in p["wires"]:
            for a, b in ((w["src_key"], w["dst_key"]), (w["dst_key"], w["src_key"])):
                wired.setdefault(a, []).append(b)

        def leaves(nd):
            return [m for u in nd["units"] for m in u] + [m for k in nd["kids"].values() for m in leaves(k)]

        used = [d for d in (prefer or ()) if d in load]
        left = {d: self._sync_slots_left(d) for d in load}
        for m in mods:
            if m["key"] in out:
                room[out[m["key"]]].take([m])
        readers, feeds = {}, {}                  # (module, output) -> its readers; module -> the outputs that it reads
        for w in p["wires"]:
            readers.setdefault((w["src_key"], w["out"]), set()).add(w["dst_key"])
            feeds.setdefault(w["dst_key"], set()).add((w["src_key"], w["out"]))
        outs = {}
        for o in readers:
            outs.setdefault(o[0], set()).add(o)
        # to the PC, or an output of the device: whoever is wired to it later may be on another DSP
        leaves_it = {tuple(x["input"]) for x in p.get("pc_delays") or [] if x.get("input")}
        leaves_it |= {tuple(q["target"]) for q in p["ports"] if q["dir"] == "out" and q.get("sync") and q.get("target")}
        for o in leaves_it:
            outs.setdefault(o[0], set()).add(o)
            readers.setdefault(o, set())
        sent = {d: set() for d in load}          # outputs with a slot, by DSP

        def slots(ms, d):
            """Outputs that need a slot once `ms` are on `d`, by DSP. Control wires stay inside `ms`."""
            here, new = {m["key"] for m in ms}, {}
            for k in here:
                for o in outs.get(k, ()):
                    if o in leaves_it or any(q not in here and out.get(q, d) != d for q in readers[o]):
                        new.setdefault(d, set()).add(o)
                for o in feeds.get(k, ()):
                    if o[0] not in here and out.get(o[0], d) != d:
                        new.setdefault(out[o[0]], set()).add(o)
            return new

        def put(ms):
            c = sum(m["cycles"] or 0 for m in ms)
            cands = [d for d in order if load[d] + c <= budget and room[d].fits(ms)
                     and all(len(sent[x] | o) <= left[x] for x, o in slots(ms, d).items())]
            if not cands:
                return False
            near = [out[k] for m in ms for k in wired.get(m["key"], ()) if k in out]       # each wire to another DSP costs a slot
            d = min(cands, key=lambda x: (x not in used, -near.count(x), load[x], order.index(x)))
            for x, o in slots(ms, d).items():
                sent[x] |= o
            for m in ms:
                out[m["key"]] = d
            load[d] += c
            room[d].take(ms)
            if d not in used:
                used.append(d)
            return True

        def assign(nd):
            if put(leaves(nd)):
                return
            for u in nd["units"]:
                if not put(u):
                    raise GraphError("no DSP has room for %s (%s): %d cycles, %d words of data memory, and its wires to other DSPs"
                                     % (u[0]["key"], name, sum(m["cycles"] or 0 for m in u), room[order[0]].need(u)[1]))
            for k in nd["kids"].values():
                assign(k)

        assign(root)
        return out

    def _load_builtin(self, file, dsp, title, params):
        if dsp is None:
            dsp = self.midi_dsp if self.midi_dsp is not None else 2
        dev_id = "n%d" % self._next
        self._next += 1
        plan, inner = self._build_test_synth(dev_id, int(dsp))
        node = Node(dev_id, "device", title or self.BUILTINS[file], dsp=int(dsp))
        node.dev = {"file": file, "path": file, "plan": plan, "switch_values": {}, "inner": inner,
                    "in_names": ["MIDI In"], "out_names": ["Out"], "params_list": plan["params"], "params": {}}
        self.nodes[dev_id] = node
        for q in plan["params"]:
            self.set_param(dev_id, q["name"], (params or {}).get(q["name"], q["default"]))
        if "pc_midi" in self.nodes:                                   # play it right away from the PC
            self.connect("pc_midi", 0, dev_id, 0)
        return dev_id

    def set_param(self, dev_id, name, value, _reapply=False):
        import scope_device as sd
        n = self.node(dev_id)
        if n.kind != "device":
            raise GraphError("%s is not a device" % dev_id)
        q = next((x for x in n.dev["params_list"] if x["name"] == name), None)
        if q is None:
            raise GraphError("%s has no parameter %r" % (dev_id, name))
        value = float(value)
        switched = False
        rows = self._builtin_raw(q, value) if "b" in q else sd.targets_raw(q, value, self.rate)
        todo = list(rows)
        while todo:
            key, inp, raw = todo.pop(0)
            if inp == "switch":                  # routing switch position or structure knob (re-plan)
                if n.dev["switch_values"].get(key) != raw:
                    n.dev["switch_values"][key] = raw
                    switched = True
            elif inp == "host":                  # emulated host script input (Pan, Ch1632X ...)
                todo += sd.host_func_update(n.dev.get("host_funcs") or [], key, raw[0], raw[1], self.rate)
            elif key in n.dev["inner"]:
                self.set_value(n.dev["inner"][key], inp, raw)
        n.dev["params"][name] = value
        if not _reapply:
            n.dev.setdefault("user_params", set()).add(name)
        if switched:
            self._replan(n)

    def meter_map(self, n):
        """The device's SCOPE VU meters (vumulti*.dsp): [(inner key, meter j, strip, side)]. Meter j measures VU input
        3+2j; its level is async output 3j (1.31, decaying peak). A source that is the target of input port
        In<n>/IR<n> belongs to strip Ch<n> (L/R), a source under .../Master/... to the master strip."""
        p = n.dev["plan"]
        cache = n.dev.get("_meters")
        if cache is not None and cache[0] is p:
            return cache[1]
        vus = {m["key"] for m in p["modules"] if (m.get("dsp_file") or "").lower().startswith("vumulti")}
        by_src = {}
        for q in p["ports"]:
            m = re.match(r"(In|IR|Ax)(\d+)$", q["name"]) if q["dir"] == "in" else None
            for t in q.get("targets") or []:
                if m:
                    strip = ("Ax" if m.group(1) == "Ax" else "Ch") + m.group(2)
                    by_src[t[0]] = (strip, "R" if m.group(1) == "IR" else "L")
        out, master = [], 0
        for w in sorted(p["wires"], key=lambda w: (w["dst_key"], w["in"])):
            if w["dst_key"] not in vus or w["in"] < 3 or (w["in"] - 3) % 2 or w["dst_key"] not in n.dev["inner"]:
                continue
            j = (w["in"] - 3) // 2
            if w["src_key"] in by_src:
                strip, side = by_src[w["src_key"]]
            elif "/Master/" in w["src_key"] and "Folded" not in w["src_key"] and "Aux" not in w["src_key"]:
                strip, side = "Master", "LR"[master % 2]
                master += 1
            else:
                continue
            out.append((w["dst_key"], j, strip, side))
        n.dev["_meters"] = (p, out)
        return out

    def meters(self, dev_id):
        """Current levels of the device's VU meters in dBFS (None = silence)."""
        n = self.node(dev_id)
        if n.kind != "device":
            raise GraphError("%s is not a device" % dev_id)
        res = []
        for key, j, strip, side in self.meter_map(n):
            mod = self.nodes[n.dev["inner"][key]].mod
            v = self.b.get_value(mod.dsp, mod.seg_mod + mod.cls.off_async_out(3 * j))
            db = None if v <= 0 or v >= 0x80000000 else round(20 * math.log10(v / 2147483648.0), 1)
            res.append({"strip": strip, "side": side, "db": db})
        return res

    def peek(self, req):
        """Debug: read DSP words. {dsp, addr, count} or {id, [key], pad: in|ao|so, index, [count]}; for inputs also the
        word the input points at. An output that another DSP reads is read in its slot, its own word is not written any more."""
        n = self.node(req["id"]) if "id" in req else None
        if n is not None and req.get("key"):
            n = self.node(n.dev["inner"][req["key"]])
        if n is not None:
            m = n.mod
            off = {"in": m.cls.off_input, "ao": m.cls.off_async_out, "so": m.cls.off_sync_out}[req.get("pad", "so")]
            dsp, addr = m.dsp, m.seg_mod + off(int(req.get("index", 0)))
        elif "sym" in req:
            dsp = int(req["dsp"])
            d = self.rack.dsp[dsp]
            hits = [(a, nm) for (sp, a, nm) in d.placed_syms if nm.split(".")[-1] == req["sym"] and sp != "PM"]
            if not hits and req["sym"] in d.syms:
                hits = [(d.syms[req["sym"]], req["sym"])]
            if not hits:
                raise GraphError("DSP%d: no DM symbol %s" % (dsp, req["sym"]))
            addr = hits[-1][0]
        else:
            dsp, addr = int(req["dsp"]), int(req["addr"])
        out = []
        slots = {addr - int(req.get("index", 0)) + j: slot for j, slot in enumerate(n.mod.sync_slots) if slot >= 0} if n is not None and req.get("pad", "so") == "so" else {}
        for k in range(min(64, int(req.get("count", 1)))):
            at = slots.get(addr + k, addr + k)
            v = self.b.get_value(dsp, at)
            row = {"dsp": dsp, "addr": at, "value": v}
            if n is not None and req.get("pad") == "in" and 0 < v < 0x10000:
                row["points_to"] = self.b.get_value(dsp, v)
            out.append(row)
        return out

    def poke(self, dsp, addr, value):
        """Debug: clear _tcount of a DSP. ret_sync keeps the longest time of the sync chain there, as a negative number, since boot.
        No other word and no other value: whatever else is written behind the back of the graph can stop a DSP."""
        if not 0 <= dsp < len(self.rack.dsp) or addr not in POKE or value != 0:
            raise GraphError("poke only clears DM 0x%X" % POKE[0])
        self.b.set_value(dsp, addr, 0)

    def peek_many(self, at, seconds=.005):
        """The words at [dsp, address], as many of them as the time allows, at least one. For lights: go on with the rest later."""
        if any(not 0 <= d < len(self.rack.dsp) or not 0 <= a < 0x10000 for d, a in at):
            raise GraphError("no such place in a DSP")
        out, end = [], time.monotonic() + min(float(seconds), .02)
        for d, a in at:
            out.append(self.b.get_value(d, a))
            if time.monotonic() >= end:
                break
        return out

    def export(self, nid, out):
        """From now on the DSP writes each new value of this control output into a word of the card's memory. -> which.
        The PC reads it there without asking the DSP."""
        n = self.node(nid)
        if n.kind != "module" or not 0 <= out < n.mod.cls.numAsyncOut:
            raise GraphError("%s: only control outputs of modules can be sent to the PC" % nid)
        if (nid, out) in self.exported:
            return self.exported[nid, out]
        word, nothing = self.host_words.alloc(), 0x80000001
        self.b.bar.wr(pl.SRAM + word, nothing)
        self.execute(pdl.export_to_host(self.rack, n.mod, out, word))
        now = self.b.get_value(n.mod.dsp, n.mod.seg_mod + n.mod.cls.off_async_out(out))     # only changes are sent
        if self.b.bar.rd(pl.SRAM + word) == nothing:
            self.b.bar.wr(pl.SRAM + word, now)
        self.exported[nid, out] = word
        return word

    def unexport(self, nid, out):
        if (nid, out) in self.exported:
            self.execute(pdl.unexport_host(self.rack, self.node(nid).mod, out, self.exported[nid, out]))
            self.host_words.release(self.exported.pop((nid, out)))

    def read_words(self, words):
        known = set(self.exported.values())
        if not known.issuperset(words):
            raise GraphError("no such value")
        return [self.b.bar.rd(pl.SRAM + w) for w in words]

    def clock(self, source):
        """Experiment: other clock source, see ClockMixin.clock_source. Sound stops for a moment."""
        if not self.clock_tests:
            raise GraphError("start the daemon with --clock-tests to change the clock source")
        return self.b.clock_source(source, self.rate)

    def presets(self, dev_id):
        import scope_device as sd
        n = self.node(dev_id)
        if n.kind != "device" or n.dev["file"] in self.BUILTINS:
            return []
        return [{"index": i, "name": q["name"], "source": q.get("source"), "category": q.get("category")}
                for i, q in enumerate(sd.presets(n.dev["path"]))]

    def load_preset(self, dev_id, preset):
        import scope_device as sd
        n = self.node(dev_id)
        if n.kind != "device" or n.dev["file"] in self.BUILTINS:
            raise GraphError("%s has no presets" % dev_id)
        r = sd.preset_values(n.dev["path"], preset, rate=self.rate, dsp_dir=self.dsp_dir, the_plan=n.dev["plan"])
        names = {q["name"] for q in n.dev["params_list"]}
        switch_first = [k for k in r["params"] if k in names and
                        any(t.get("kind") == "switch" for q in n.dev["params_list"] if q["name"] == k for t in q["targets"])]
        for k in switch_first + [k for k in r["params"] if k not in switch_first]:
            if k in names:
                self.set_param(dev_id, k, r["params"][k])
        for w in r.get("raw", []):
            if w.get("key") in n.dev["inner"]:
                self.set_value(n.dev["inner"][w["key"]], w["in"], w["word"])
        n.dev["preset"] = r.get("name")
        return {"name": r.get("name"), "warnings": r.get("check", [])}

    def _replan(self, n):
        """A routing switch, a structure control or a pad connection changed: re-plan the device and apply the
        difference (modules that got / lost their voices, SetVoices, internal wires, constants of new modules,
        port links, emulated host scripts), then re-send the parameters the user set.  If that fails (no DSP
        room), the change is undone by rebuilding the device from the previous switch values."""
        try:
            try:
                self._replan_diff(n)
            except _NeedRebuild:
                self._rebuild(n)
            n.dev["applied"] = dict(n.dev["switch_values"])
        except Exception as e:
            n.dev["switch_values"] = dict(n.dev.get("applied") or {})
            try:
                self._rebuild(n)
            except Exception as e2:
                raise GraphError("%s: %s; restoring the device failed too (%s), remove it" % (n.id, e, e2))
            raise GraphError("%s: change undone: %s" % (n.id, e))

    def _stay_together(self, p, inner, place, wires=None):
        """A control wire that a change brings must not lead to another DSP: then the whole device is placed again."""
        at = dict({k: self.nodes[i].dsp for k, i in inner.items()}, **place)
        for w in self._control_wires(p):
            a, b = at.get(w["src_key"]), at.get(w["dst_key"])
            if a is not None and b is not None and a != b and (wires is None or w in wires):
                raise _NeedRebuild()

    def _replan_diff(self, n):
        import scope_device as sd
        old = n.dev["plan"]
        new = self._plan(n.dev["path"], n.dev["switch_values"], n.dev.get("voices"), n.dev.get("open"))
        inner = n.dev["inner"]
        new_mods = {m["key"]: m for m in new["modules"]}
        removed = [k for k in reversed(old["order"]) if k in inner and k not in new_mods]
        added = [k for k in new["order"] if k in new_mods and k not in inner]
        if any(new_mods[k].get("kind") == "pc_delay" for k in added) or \
                any(self.nodes[inner[k]].kind == "pc_delay" for k in removed):
            raise GraphError("%s: host delay lines cannot change at run time" % n.id)
        # modules that lost their voices: silence their readers (inside and outside the device), unload
        gone = set(removed)
        for (d, i), (s_, o) in list(self.wires.items()):
            if s_ == n.id:
                ep = self._src_ep(s_, o)
                if ep is not None and ep[0] in {inner[k] for k in gone}:
                    for dn, ii in self._dst_eps(d, i):
                        self._link(None, dn, ii)
        for w in old["wires"]:
            if w["src_key"] in gone and w["dst_key"] in inner and w["dst_key"] not in gone:
                self._link(None, inner[w["dst_key"]], w["in"])
        for k in removed:
            self.unload(inner.pop(k), _inner=True)
        # modules that got voices
        place = {}
        if added:
            place = self._place(new, [new_mods[k] for k in added], None, new["name"], prefer=n.dev.get("dsps"),
                                grow=True)
            self._stay_together(new, inner, place)
            for k in added:
                nid = self.load(new_mods[k]["dsp_file"], place[k], k.split("/")[-1])
                self.nodes[nid].parent = n.id
                inner[k] = nid
        ov = {x["key"]: x["voices"] for x in old.get("set_voices") or []}
        self._set_voices(new, inner, only={x["key"] for x in new.get("set_voices") or []
                                           if x["key"] in added or ov.get(x["key"]) != x["voices"]})
        self._set_tables(new, inner, only=set(added))
        disc, conn = sd.rewire(old, new)
        self._stay_together(new, inner, {}, conn)
        for dk, i in disc:
            if dk in inner and dk not in added:
                self._link(None, inner[dk], i)
        for w in conn:
            self._link((inner[w["src_key"]], w["out"]), inner[w["dst_key"]], w["in"])
        oc = {(c["key"], c["in"]): sd.const_raw(c, self.rate) for c in old["consts"]}
        for c in new["consts"]:
            raw = sd.const_raw(c, self.rate)
            if c["key"] in added or oc.get((c["key"], c["in"])) != raw:
                self.set_value(inner[c["key"]], c["in"], raw)
        old_t = {q["name"]: q.get("targets") or [] for q in old["ports"] if q["dir"] == "in"}
        n.dev["plan"] = new = self._all_ports(n, new)
        n.dev["params_list"] = self._params_list(new)
        for q in n.dev["params_list"]:                       # controls that appear with a switch
            n.dev["params"].setdefault(q["name"], q.get("default"))
        n.dev["host_funcs"] = self._host_funcs(new)
        n.dev["dsps"] = sorted({self.nodes[x].dsp for x in inner.values() if self.nodes[x].dsp is not None})
        targets = {q["name"]: q.get("targets") or [] for q in new["ports"] if q["dir"] == "in"}
        for name in n.dev["in_names"]:                       # all of these first: another port may have them now
            for key, i in old_t.get(name, []):
                if [key, i] not in [list(t) for t in targets.get(name, [])] and key in inner:
                    self._link(None, inner[key], i)
        for k, name in enumerate(n.dev["in_names"]):
            w = self.wires.get((n.id, k))
            ep = self._src_ep(*w) if w else None
            for key, i in targets.get(name, []):
                self._link(ep if w else self._own_source(n, inner[key], i), inner[key], i)
        self._push_host_funcs(n)
        for name in sorted(n.dev.get("user_params") or ()):
            if name in n.dev["params"] and any(q["name"] == name for q in n.dev["params_list"]):
                self.set_param(n.id, name, n.dev["params"][name], _reapply=True)
        self._refresh_from(n.id)

    def _all_ports(self, n, p):
        """`p` with every port the device was loaded with. A switch can take one away (Mono): it keeps its number and its wire, and leads
        nowhere until it is back."""
        there = {(q["dir"], q["name"]) for q in p["ports"]}
        gone = [dict(q, target=None, targets=[], passthrough_from=None) for q in n.dev["plan"]["ports"] if (q["dir"], q["name"]) not in there]
        return dict(p, ports=p["ports"] + gone) if gone else p

    def _restructure(self, nid):
        """Dynamic devices (factory mixers): a channel exists while one of its pads is connected (RouteByContext
        'Connected' -> DynVoicesOfParent); re-plan when the set of connected dynamic pads changed."""
        n = self.nodes.get(nid)
        if n is None or n.kind != "device" or not n.dev["plan"].get("dynamic_ports") or n.dev.get("unloading") \
                or self._bulk:
            return
        dyn = set(n.dev["plan"]["dynamic_ports"])
        conn = {n.dev["in_names"][i] for (d, i) in self.wires if d == nid and i < len(n.dev["in_names"])}
        conn |= {n.dev["out_names"][o] for (_, _), (s_, o) in self.wires.items()
                 if s_ == nid and o < len(n.dev["out_names"])}
        conn = sorted(conn & dyn)
        if n.dev["switch_values"].get("@connected") != conn:
            n.dev["switch_values"]["@connected"] = conn
            self._replan(n)

    def devices(self, refresh=False):
        ok = [d for d in self._scope_devices(refresh)
              if all(self.lic is not None and self.lic.find(tuple(x)) is not None for x in d.get("licensed", []))]
        return self.builtin_entries() + ok

    def _scope_devices(self, refresh=False):
        """Usable SCOPE devices (complete plan), cached; devices() drops the ones the licence does not cover."""
        if self._devices is not None and not refresh:
            return self._devices_usable()
        cache = "/var/cache/pulsard/devices-v5.json"
        if not refresh and os.path.exists(cache):
            try:
                with open(cache) as f:
                    self._devices = json.load(f)
                return self._devices_usable()
            except (OSError, ValueError):
                pass
        files = []
        for root, _, names in os.walk(self.devices_dir or "/nonexistent"):
            files += [os.path.join(root, fn) for fn in names if fn.lower().endswith(".dev")]
        # "spawn", not fork: pulsard is multi-threaded (MIDI client, socket server) and forked workers deadlock
        import multiprocessing
        from concurrent.futures import ProcessPoolExecutor
        ctx = multiprocessing.get_context("spawn")
        with ProcessPoolExecutor(max(1, min(6, (os.cpu_count() or 2) - 1)), mp_context=ctx) as ex:
            rows = list(ex.map(_survey_one, sorted(files), [self.dsp_dir] * len(files),
                               [self.devices_dir] * len(files)))
        self._devices = [r for r in rows if r]
        try:
            os.makedirs(os.path.dirname(cache), exist_ok=True)
            with open(cache, "w") as f:
                json.dump(self._devices, f)
        except OSError:
            pass
        return self._devices_usable()

    # ---- host delay lines ("PC Master 4k/32k Delay", "PC 256k Delay", "PC Early Reflection"), docs/pc_delay.md
    def _devices_usable(self):
        if self._pc_delay_ok is None:
            self._pc_delay_ok = pdl.supported(self.b.bar)
        budget = CORE_CLOCK / self.rate * (1 - CYCLE_RESERVE)              # a synth has to fit on one DSP
        return [r for r in self._devices if (self._pc_delay_ok or not r.get("pc_delay")) and
                not (r.get("midi") and r["cycles"] > budget)]

    def _new_pc_delay(self, m, key):
        nid = self.add_node("pc_delay", key.split("/")[-1], dsp=None)
        self.nodes[nid].pcd = pdl.PcDelay(m["pc_delay"], key.split("/")[-1])
        return nid

    def _setup_pc_delays(self, p, inner):
        """Move each delay input's source to a comm slot (capture side of the host ring), seed the delays from
        the saved constants and let the kernel allocate the rings and tap slots."""
        import scope_device as sd
        for info in p.get("pc_delays") or []:
            n = self.nodes[inner[info["key"]]]
            src_key, out = info["input"]
            smod = self.nodes[inner[src_key]].mod
            j = out - smod.cls.numAsyncOut
            if j < 0:
                raise GraphError("%s: delay input fed by an async output" % info["key"])
            addr, ops = self.rack.share_sync_output(smod, j)
            self.execute(ops)
            for c in p["consts"]:
                if c["key"] == info["key"]:
                    n.pcd.set_pad(None, c["in"], sd.const_raw(c, self.rate))
            try:
                n.pcd.allocate(self.b.bar, addr, max(info["taps_used"] or [0]) + 1)
            except pdl.DelayError as e:
                raise GraphError("%s: %s" % (info["key"], e))
            n.pcd_input = (inner[src_key], out)

    def _link_pc_delay(self, ep, dnid, i):
        n = self.nodes[dnid]
        role = pdl.pad_role(n.pcd.spec, i)
        if role[0] == "in":
            if ep is not None and tuple(ep) != getattr(n, "pcd_input", None):
                raise GraphError("%s: the input of a PC delay cannot be rewired at runtime" % dnid)
            return
        old = n.pcd.sources.pop(i, None)
        if old is not None:                      # detach the previous DSP source
            smod, k, word = old
            self.execute(pdl.unexport_host(self.rack, smod, k, word))
            n.pcd.set_source(self.b.bar, i, None)
            self.host_words.release(word)
        if ep is None:
            return
        src = self.nodes[ep[0]]
        if src.kind != "module" or ep[1] >= src.mod.cls.numAsyncOut:
            raise GraphError("%s: pad %d takes a value or a DSP async output only" % (dnid, i))
        word = self.host_words.alloc()
        try:
            n.pcd.set_source(self.b.bar, i, word)
        except pdl.DelayError as e:
            self.host_words.release(word)
            raise GraphError(str(e))
        n.pcd.sources[i] = (src.mod, ep[1], word)
        self.execute(pdl.export_to_host(self.rack, src.mod, ep[1], word))

    def _free_pc_delay(self, n):
        for i in list(n.pcd.sources):
            smod, k, word = n.pcd.sources.pop(i)
            if smod.loaded:
                self.execute(pdl.unexport_host(self.rack, smod, k, word))
            self.host_words.release(word)
        try:
            n.pcd.free(self.b.bar)
        except pdl.DelayError as e:
            raise GraphError(str(e))


    # ---- projects
    def export_project(self):
        mods = [dict({"id": n.id, "file": n.mod.cls.name, "dsp": n.dsp, "title": n.title},
                     **({"voices": n.mod.voices} if getattr(n.mod, "voices", None) else {}),
                     **({"table": n.mod.cls.table} if getattr(n.mod.cls, "table", None) else {}))
                for n in self.nodes.values() if n.kind == "module" and not n.fixed and n.parent is None]
        mods += [dict({"id": n.id, "device": n.dev["file"], "title": n.title, "params": n.dev["params"],
                       # dynamic / multi-DSP devices are placed again when they are rebuilt
                       "dsp": None if n.dev["plan"].get("dynamic_ports") or len(n.dev.get("dsps") or ()) > 1
                       else n.dsp},
                      **({"voices": n.dev["voices"]} if n.dev.get("voices") else {}),
                      **({"open": n.dev["open"]} if n.dev.get("open") else {}),
                      **({"structure": {"@connected": n.dev["switch_values"]["@connected"]}}
                         if n.dev["switch_values"].get("@connected") else {}))
                 for n in self.nodes.values() if n.kind == "device"]
        wires = [{"src": s, "out": o, "dst": d, "in": i} for (d, i), (s, o) in self.wires.items()
                 if self.default_wires.get((d, i)) != (s, o)]
        removed = [{"dst": d, "in": i} for (d, i) in self.default_wires if (d, i) not in self.wires]
        values = [{"id": n, "in": i, "value": v} for (n, i), v in self.values.items() if self._visible(n)]
        wires = [w for w in wires if self._visible(w["src"]) and self._visible(w["dst"])]
        return {"format": "pulsar-project", "version": 1, "rate": self.rate, "next_id": self._next, "modules": mods,
                "wires": wires, "removed": removed, "values": values, "gui": self.gui}

    def reset(self):
        """Back to the base configuration: unload every added module, restore the default wiring."""
        for nid in [n.id for n in self.nodes.values() if not n.fixed and n.parent is None]:
            self.unload(nid)
        for (d, i), (src, out) in self.default_wires.items():
            if self.wires.get((d, i)) != (src, out) and d != "pc_rec":
                self.connect(src, out, d, i)
        self.gui = {}

    def import_project(self, prj):
        if prj.get("format") != "pulsar-project":
            raise GraphError("not a Pulsar project")
        self.reset()
        self._next = max(self._next, int(prj.get("next_id") or 0))   # never reuse ids across daemon restarts
        ids, errors = {}, []
        for m in prj.get("modules", []):
            try:
                if "device" in m:
                    ids[m["id"]] = self.load_device(m["device"], m.get("dsp"), m.get("title"), m.get("params"),
                                                    m.get("structure"), m.get("voices"), m.get("open"))
                else:
                    ids[m["id"]] = self.load(m["file"], m.get("dsp"), m.get("title"), m.get("voices"), m.get("table"))
            except Exception as e:                           # keep going: report what could not be restored
                errors.append("module %s (%s): %s" % (m.get("title"), m.get("file") or m.get("device"), e))
        mapped = lambda nid: ids.get(nid, nid)
        self._bulk = True
        try:
            self._import_wires(prj, mapped, errors)
        finally:
            self._bulk = False
        for nid in list(ids.values()):
            try:
                self._restructure(nid)
            except Exception as e:
                errors.append("device %s: %s" % (nid, e))
        for v in prj.get("values", []):
            try:
                self.set_value(mapped(v["id"]), int(v["in"]), int(v["value"]))
            except Exception as e:
                errors.append("value %s.%s: %s" % (v.get("id"), v.get("in"), e))
        gui = prj.get("gui") or {}
        self.gui = dict(gui, layout={mapped(k): v for k, v in (gui.get("layout") or {}).items()})
        return {"ids": ids, "errors": errors}

    def _import_wires(self, prj, mapped, errors):
        for r in prj.get("removed", []):
            try:
                self.disconnect(mapped(r["dst"]), int(r["in"]))
            except Exception as e:
                errors.append("disconnect %s.%s: %s" % (r.get("dst"), r.get("in"), e))
        for w in prj.get("wires", []):
            try:
                self.connect(mapped(w["src"]), int(w["out"]), mapped(w["dst"]), int(w["in"]))
            except Exception as e:
                errors.append("wire %s.%s -> %s.%s: %s" % (w.get("src"), w.get("out"), w.get("dst"), w.get("in"), e))

    def autosave(self):
        """Called after every change, with the lock held. The whole rack is written, which takes 20 ms for a thousand modules,
        so not for each of the thousands of commands that build it, but once they pause."""
        if not self.state_file:
            return
        self._changed_at = time.monotonic()
        if self._unsaved_since is None:
            self._unsaved_since = self._changed_at
            threading.Thread(target=self._save_later, daemon=True, name="autosave").start()

    def _save_later(self):
        while True:
            with self.lock:
                if self._unsaved_since is None:              # save_now was faster
                    return
                left = min(self._changed_at + self.save_after, self._unsaved_since + self.save_latest) - time.monotonic()
            if left <= 0:
                return self.save_now()
            time.sleep(left)

    def save_now(self):
        """Writes what autosave has not written yet. Without the lock held."""
        with self._file_lock:                                # one after the other, the later state last
            with self.lock:
                if self._unsaved_since is None:
                    return
                self._unsaved_since = None
                text = json.dumps(self.export_project())
            tmp = self.state_file + ".tmp"
            try:
                with open(tmp, "w") as f:
                    f.write(text)
                os.replace(tmp, self.state_file)
            except OSError:
                pass


POKE = (0xC40D,)                     # _tcount, see Graph.poke
MUTATING = {"load", "unload", "connect", "disconnect", "set", "reset", "load_project", "set_gui", "load_device",
            "set_param", "load_preset"}


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        g = self.server.graph
        for line in self.rfile:
            try:
                req = json.loads(line)
                cmd = req.get("cmd")
                if cmd == "devices":                         # slow the first time: outside the board lock
                    res = {"devices": g.devices(bool(req.get("refresh"))), "ok": True}
                    self.wfile.write((json.dumps(res) + "\n").encode())
                    self.wfile.flush()
                    continue
                with g.lock:
                    if cmd == "status":
                        res = g.status()
                    elif cmd == "catalog":
                        res = {"modules": g.catalog(bool(req.get("refresh")))}
                    elif cmd == "load":
                        res = {"id": g.load(req["file"], req.get("dsp"), req.get("name"), req.get("voices"), req.get("table"))}
                    elif cmd == "unload":
                        g.unload(req["id"])
                        res = {}
                    elif cmd == "connect":
                        g.connect(req["src"], int(req["out"]), req["dst"], int(req["in"]))
                        res = {}
                    elif cmd == "disconnect":
                        g.disconnect(req["dst"], int(req["in"]))
                        res = {}
                    elif cmd == "set":
                        g.set_value(req["id"], int(req["in"]), int(req["value"]))
                        res = {}
                    elif cmd == "set_many":
                        g.set_many([(v[0], int(v[1]), int(v[2])) for v in req["values"]])
                        res = {}
                    elif cmd == "load_device":
                        res = {"id": g.load_device(req["file"], req.get("dsp"), req.get("name"), req.get("params"),
                                                   req.get("structure"), req.get("voices"), req.get("open"))}
                    elif cmd == "meters":
                        res = {"meters": g.meters(req["id"])}
                    elif cmd == "peek":
                        res = {"words": g.peek(req)}
                    elif cmd == "trace":
                        res = g.trace(req["in"], req.get("since"))
                    elif cmd == "poke":
                        g.poke(int(req["dsp"]), int(req["addr"]), int(req["value"]))
                        res = {}
                    elif cmd == "peek_many":
                        res = {"values": g.peek_many(req["at"], req.get("seconds", .005))}
                    elif cmd == "export":
                        res = {"word": g.export(req["id"], int(req["out"]))}
                    elif cmd == "unexport":
                        g.unexport(req["id"], int(req["out"]))
                        res = {}
                    elif cmd == "read_words":
                        res = {"values": g.read_words(req["words"])}
                    elif cmd == "clock":
                        res = g.clock(req["source"])
                    elif cmd == "presets":
                        res = {"presets": g.presets(req["id"])}
                    elif cmd == "load_preset":
                        res = g.load_preset(req["id"], req["preset"])
                    elif cmd == "license":
                        res = {"entries": [] if g.lic is None else
                               [e.describe(g.lic.board_sno, g.lic.uc_info) for e in g.lic.entries]}
                    elif cmd == "set_param":
                        g.set_param(req["id"], req["name"], req["value"])
                        res = {}
                    elif cmd == "save_project":
                        res = {"project": g.export_project()}
                    elif cmd == "load_project":
                        res = g.import_project(req["project"])
                    elif cmd == "reset":
                        g.reset()
                        res = {}
                    elif cmd == "set_gui":
                        g.gui = req.get("gui") or {}
                        res = {}
                    else:
                        raise GraphError("unknown command %r" % cmd)
                    if cmd in MUTATING:
                        g.autosave()
                res["ok"] = True
            except (GraphError, pm.LinkError, pl.LoaderError, KeyError, ValueError, OSError) as e:
                res = {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
            self.wfile.write((json.dumps(res) + "\n").encode())
            self.wfile.flush()


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def sd_notify(msg):
    path = os.environ.get("NOTIFY_SOCKET")
    if not path:
        return
    if path.startswith("@"):
        path = "\0" + path[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
        s.sendto(msg.encode(), path)


def main():
    ap = argparse.ArgumentParser(description="Pulsar II DSP daemon")
    ap.add_argument("--socket", help="default /run/pulsard.sock (Pulsar II), /run/pulsard-<type>.sock (other cards)")
    ap.add_argument("--group", default="audio", help="group allowed to use the socket")
    ap.add_argument("--resource", help="hwdep device (/dev/snd/hwC<n>D0); default: auto")
    ap.add_argument("--dsp-dir", default=pl.DEFAULT_DSP_DIR)
    ap.add_argument("--devices-dir", default=os.environ.get("PULSAR_DEVICES_DIR"),
                    help="SCOPE Devices folder (.dev); default /var/lib/snd-pulsar/devices or <dsp-dir>/../../Devices")
    ap.add_argument("--rate", type=int, default=48000, choices=(32000, 44100, 48000))
    ap.add_argument("--volume", type=float, default=-30.0)
    ap.add_argument("--monitor", type=float, default=-12.0)
    ap.add_argument("--no-monitor", action="store_true")
    ap.add_argument("--no-midi", action="store_true", help="no ALSA MIDI client / PC MIDI In node")
    ap.add_argument("--state", default=None,
                    help="autosave of the current rack, restored at start ('' disables; default "
                         "/var/lib/snd-pulsar/current-project[-<type>].json, none with --dry-run)")
    ap.add_argument("--untested", action="store_true", help="allow a card type without tested support; needs --resource")
    ap.add_argument("--board", choices=sorted(boards.TYPES), help="card type of --dry-run (default pulsar2)")
    ap.add_argument("--clock", default="internal", choices=sorted(pl.Board.CLOCK_SOURCES),
                    help="sample clock; the outside clock must have the rate given with --rate")
    ap.add_argument("--clock-tests", action="store_true", help="allow the command clock (other clock sources, experiment)")
    ap.add_argument("--dry-run", action="store_true", help="simulated card (development)")
    ap.add_argument("--log", default=None)
    ap.add_argument("-v", "--verbose", action="store_true")
    # accept the loader options used in /etc/default/snd-pulsar
    ap.add_argument("--pcm", action="store_true", help=argparse.SUPPRESS)
    a = ap.parse_args()

    args = argparse.Namespace(dry_run=a.dry_run, log=a.log or ("/dev/null" if a.dry_run else None),
                              resource=a.resource, dsp_dir=a.dsp_dir, verbose=a.verbose, bus_master=True,
                              irq=True, no_finish=False, rate=a.rate, clock="internal", pcm=True, tone=None,
                              volume=a.volume, monitor=None if a.no_monitor else a.monitor,
                              untested=a.untested, board=a.board)
    b, ok, handles = pl.boot_card(args)
    if not ok or handles is None:
        print("pulsard: card boot failed", file=sys.stderr)
        return 1
    if a.clock != "internal":
        r = b.clock_source(a.clock, a.rate)
        print("pulsard: clock %s, %.0f Hz%s" % (
            r["source"], r["rate"], " (%s does not run)" % a.clock if r["source"] != a.clock else ""), flush=True)
        if not r["running"] and not a.dry_run:
            print("pulsard: the DSPs do not run", file=sys.stderr)
            return 1
    names = card_names(b.type)
    a.socket = a.socket or names[0]
    graph = Graph(b, a.dsp_dir, a.rate, handles)
    graph.clock_tests = a.clock_tests
    try:
        import pulsar_license as plic
        lic_path = os.environ.get("PULSAR_LICENSE") or "/var/lib/snd-pulsar/license"
        if plic.key_files(lic_path) and getattr(b, "uc_serial", None) is not None:
            graph.set_licence(plic.License(lic_path, b.uc_serial, b.uc_info))
            print("pulsard: SCOPE licence loaded (%d valid entries)" % sum(1 for e in graph.lic.entries if e.valid),
                  flush=True)
    except Exception as e:
        print("pulsard: licence not loaded: %s" % e, flush=True)
    if graph.start_bridge():
        print("pulsard: %d bridge channels each way (PCM device 1)" % len(graph.bridge_cap), flush=True)
    if graph.start_traces():
        print("pulsard: signal traces", flush=True)
    if graph.start_delay_lines():
        print("pulsard: %d gliding delay lines" % len(pdl.GLIDE_SLOTS), flush=True)
    if not a.no_midi:
        try:
            graph.midi_dsp = 2
            graph.start_midi(graph.midi_dsp)
        except Exception as e:
            graph.midi_dsp = None
            print("pulsard: MIDI input disabled: %s" % e, flush=True)
        graph.start_midi_sockets()
    for cand in (a.devices_dir, "/var/lib/snd-pulsar/devices",
                 os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(a.dsp_dir))), "Devices")):
        if cand and os.path.isdir(cand):
            graph.devices_dir = os.path.abspath(cand)
            break
    if a.state is None:
        a.state = "" if a.dry_run else names[1]
    if a.state:
        graph.state_file = a.state
        if os.path.exists(a.state):
            try:
                with open(a.state) as f:
                    r = graph.import_project(json.load(f))
                print("pulsard: restored previous session (%d modules%s)" %
                      (len(r["ids"]), ", errors: " + "; ".join(r["errors"]) if r["errors"] else ""), flush=True)
            except (OSError, ValueError, GraphError) as e:
                print("pulsard: could not restore previous session: %s" % e, flush=True)
    if not a.dry_run and b.type is boards.PULSAR2:          # saved under the ALSA id of the first card
        subprocess.run(["alsactl", "restore", "Pulsar2"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    try:
        os.unlink(a.socket)
    except FileNotFoundError:
        pass
    srv = Server(a.socket, Handler)
    srv.graph = graph
    try:
        os.chown(a.socket, -1, grp.getgrnam(a.group).gr_gid)
        os.chmod(a.socket, 0o660)
    except (KeyError, PermissionError):
        os.chmod(a.socket, 0o600)
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=srv.shutdown).start())
    print("pulsard: card ready at %d Hz, listening on %s" % (a.rate, a.socket), flush=True)
    sd_notify("READY=1")
    try:
        srv.serve_forever()
    finally:
        srv.server_close()
        graph.save_now()
        try:
            os.unlink(a.socket)
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
