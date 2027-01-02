# Changes of this fork

Everything on branch `integration` that is not in upstream `main` (ff06f21, version 0.6.1). Kept for the pull request. Each
part also has a branch of its own; the commit messages hold the reasons.
**Tested on:** *card* = measured on real hardware, *in use* = ran on a card, the change itself was not measured there,
*simulated* = `--dry-run` or a fake card only. Cards: Pulsar II (6 DSPs), SCOPE SP (14 DSPs, Sync Plate), Debian 13.

When you add something: one entry here, with the branch, the reason and how it was tested.

## Unreleased

### Fixed

|What was wrong|Change|Branch, commit|Tested|
|---|---|---|---|
|Set a value, connect, set a value again: the input stayed on the old wire while `status` showed the value|`Rack.set_in_pad` links the input again|fix/value-after-cable ae989c7|Fault seen on the card. Fix in use|
|The first reader on another DSP froze the readers on the source's own DSP|They are linked to the new slot|fix/local-readers d7b9bd9|Fault recorded on the card. Fix in use|
|Async wires between DSPs were never taken back, the source kept writing to memory that was free again|Undone on disconnect, relink and unload|fix/async-export-cleanup faae71f, contains ae989c7|Simulated. **Not tried on a card:** a card hung once with async wires between DSPs, cause not proven|
|pulsard grew from 51 to 272 MB in 24,000 edits|Symbols go with their module|fix/symbol-leak b087d30|Growth measured with 0.6.1. Fix in use, growth not measured again|
|Noise near full scale (before the volume) from power-on to the first playback|Playback slot windows are cleared before the PCM graph is built|feature/second-card 379e344|Fault found on the SCOPE SP. Fix in use|
|`diag` read a wrong sample clock|The counter has 15 bits, its wrap is counted|feature/board-types 113d1ee|Card|
|A module that did not fit left memory reserved|Undone when any part does not fit|feature/midi-devices c4f3fcd|Simulated, in use|
|The GUI failed with more than 6 DSPs, its keyboard always played the Pulsar II|Load bars from `status`, MIDI client of the window's card|feature/gui-boards e6761b8|Simulated. Window opened on the SCOPE SP by the owner, no sound|
|An output kept its slot to other DSPs until its module was unloaded, long after the last reader was gone: "sync block full" after many edits|`_take_slot_back`: when a DSP has none left, an idle output goes back to its own word, readers on its DSP follow|fix/spare-sync-slots 8e3c878, on top of feature/glide-delay|Simulated (`tests/test_sync_slots.py`), not yet on a card|
|Building a large rack took most of a minute: the whole rack was written to the state file after every command, 20 ms each for a thousand modules|Written by a thread one second after the last change, at the latest five seconds after the first, and when the daemon ends. A crash can lose the last seconds|fix/autosave-load 83f44c7|Simulated (`tests/test_autosave.py`): a rack of 9 voices unfinished after 20 s before, 5.8 s after. Not yet on a card|
|`peek` of an output showed an old value while another DSP was reading it: the output had moved to its slot|`peek` reads the slot|fix/peek-moved-output, on top of fix/spare-sync-slots|Wrong value seen on the card. Fix simulated (`tests/test_sync_slots.py`)|
|The card reads past the end of a playback ring: DMAR faults at the first address behind it, twice a lap. After one of them a SCOPE SP exchanged no more data with the PC, connection likely, not proven|`PULSAR_RING_GUARD`, a mapped page behind every ring|fix/ring-end 8cc8fa5, on top of feature/glide-delay|Faults seen on the card. Fix on the SCOPE SP: the patch that ran when it stopped, three times, no DMAR fault since the start. With the old module hundreds in such a test|
|Feedback loops inside SCOPE devices took two samples instead of one: the load order cut them before the pair FMS2A, FMA2S, which is meant to be the delay. A filter lay an octave too low, had a second resonance at half the sample rate and oscillated there at full scale. 62 devices of a SCOPE installation were ordered so, among them delays, flangers, reverbs and synths|`_topo` cuts at the pair, `feedback_order` in `status`|fix/feedback-order|Fault and new order measured on a card (one pole: 388 Hz before, 754 Hz after, 739 wanted; a four-pole filter 161 and 323 Hz, 321 wanted). Of the 62 devices none measured|
|A device that needed more than one DSP was split wherever cycles ran out. Control wires, addresses of tables among them, could then lead to another DSP, and memory was not looked at, so a few effects never loaded|`_place`: what control wires join stays on one DSP. Memory and slots to other DSPs count, wire partners are preferred. A change that would part a control wire places the device again|fix/control-wires-together|Simulated (`tests/test_control_wires.py`), and 317 installed devices on both card types, empty and nearly full: control wires parted in 30 of 1268 cases before, in none now; 11 cases load that did not, 2 on nearly full cards are refused. Not yet on a card. On the SCOPE SP 29 Dec: Pitch Shifter, Hexa Chorus and SBC on two and three DSPs, sound and controls right, no DSP stopped|
|A split device could use up all slots of the DSP that its own output is on. It loaded, but its output reached no other DSP|`_place`: the outputs of the device count as wires that leave the DSP|fix/room-for-device-outputs|Simulated. Of all installed devices one changes, SC-Chorus-Delay on the SCOPE SP: refused with the reason|
|A switch that takes an input of a device away (Mono of Pitch Shifter): every `status` failed until it was switched back, unloading its source got no answer, and afterwards the input stayed silent|The port keeps its number and its wire and leads nowhere meanwhile (`_all_ports`). `_replan` unlinks all old targets before it links the new ones|fix/ports-that-come-and-go|Found on the SCOPE SP, corrected and tested simulated (`tests/test_device_ports.py`)|
|STM 2448 and STM 4896 "have no DSP modules": some of their pads link to objects that come later in the file, the parser took that for a wrong track, went on with a far too short reading and left over 99 % of the file unread, without a word|`known_ref` accepts the ids of all objects of the file. `check_rest`: a file that is only partly read is an error that says so|fix/links-ahead|Simulated (`tests/test_links_ahead.py`), old and new reading of 448 installed files compared: what was whole is the same, the two mixers are whole now, 110 files are still only partly read and say so (Modular patches; six oscillator pairs that loaded with one part before). Not loaded on a card yet|

### Added

|Feature|Branch, commits|Tested|
|---|---|---|
|`load` with `voices` for single modules; voices count in the DSP load|feature/load-voices b5c2def|Card: four voices, a fifth key takes one|
|`load` with `table`: an atom that is nothing but a table, such as the 64 wavetables, with the words of the user, as `ATOM.dsp#NAME`. Kept in projects, shared on a DSP like any atom. Atoms with inputs, code or a licence are refused. `tables` in `status`|feature/atom-tables, on top of feature/load-voices|`tests/test_tables.py`. Card: 41 values of an own table|
|Table of board types, the 14 DSP Scope card, `probe` as a careful first start, `--untested`|feature/board-types af4d8e3 to 113d1ee|Card: SCOPE SP boots, analog and ADAT work|
|A daemon for each card: own socket, saved rack, MIDI client. `--board` for the simulation|feature/second-card cb95ae7|Card: both at once|
|Sample clock from the word clock input or through the bus cable, `--clock word`|feature/clock-source 6fa6ea6 to f1832c9|Card: both cards follow a 44.1 kHz word clock. **Way back to the own clock: simulated**|
|SCOPE devices with a note input, `voices`, licence checked as before. Each on one DSP|feature/midi-devices 438664f, b084d89|Card: EZSynth and miniscope, pitch, bend, release|
|MIDI input on every DSP that has a synth, `midi_any_dsp` in `status`|feature/midi-devices e60d8d1|Card: twelve synths on seven DSPs|
|Second PCM device "Pulsar2 DSP Bridge": 16 channels each way between a program and any DSP, nodes `bridge_play` and `bridge_rec`, `PULSAR_IOCTL_SET_BRIDGE`|feature/bridge-pcm 9e8f622|Card (SCOPE SP): 16 channels bit exact and in the same sample, 100 s, 898 samples there and back with blocks of 256. Changing the route while running and killed programs: simulated (`tests/kernel/run.sh`)|
|64 instead of 16 bridge channels each way (`PULSAR_BRIDGE_CHANNELS`). A program opens the first 16 or more. The gliding delay lines moved from slots 0x1B0 to 0x1C2|feature/bridge-64 13b36a1, on top of fix/ring-end|Simulated (`tests/kernel/run.sh`, `tests/test_bridge.py`). Module builds without warnings. How many run cleanly on a card: not measured|
|MIDI IN and OUT sockets of the card as an ALSA port, "Pulsar2 MIDI Socket" or "Scope MIDI Socket", `midi_sockets` in `status`|feature/midi-sockets ff4b75f, on top of feature/bridge-pcm|Card: both cards at once, cable between them: notes, clock, SysEx of 302 bytes, 1000 controllers at the speed of the cable, all bytes right both ways|
|Signal traces for a scope: node `trace` with 16 inputs, command `trace`, delay kind `PULSAR_DELAY_RECORD` and `PULSAR_IOCTL_DELAY_READ`. The card writes the samples into the PC's memory, no DSP cycles|feature/signal-traces eb371ab, on top of feature/midi-sockets|SCOPE SP: 16 signals, 20 s, no sample missing or wrong; no load measurable. Pulsar II: only started. Simulated (`tests/kernel/run.sh`, `tests/test_traces.py`)|
|Inputs of modules inside a device as ports: `load_device` with `open`, `device_inputs` in `status`. The device's own wire stays in use until a wire comes and returns after it, so a synth plays by MIDI or by signals. Pads of controls and of the licence module are refused, the licence is checked as before|feature/device-inputs, on top of feature/signal-traces|Card (SCOPE SP): pitch, gate and cutoff of two synths by signals, back to MIDI after the wire is gone. Refusals: simulated (`tests/test_device_inputs.py`)|
|Gliding delay lines: `PULSAR_DELAY_GLIDE`, a long line in the PC's memory whose time is a signal of the DSPs, sample by sample. Nodes `delay_in` and `delay_out`, eight lines. For modular patches, not a SCOPE atom|feature/glide-delay 9b5949c, ce1cfc7, on top of feature/device-inputs|Card (SCOPE SP): 2,700 to 88,420 samples exact to the sample, glides without a gap. Eight lines at once: interrupt 68 us, 109 us while all glide, 20 us without, every 23 ms. Pulsar II: simulated (`tests/kernel/run.sh`, `tests/test_delay_lines.py`)|
|Knobs of modular modules that have no surface: the group ControlChild right below the module counts as their panel. No device of the SCOPE 5 installation has one there (543 files compared)|feature/modular-panels 3e832e9|Simulated: two modules of a third party, every knob reaches its input|
|More signals from one DSP to others: 28 on a Pulsar II, 18 on a Scope card, 12 on both before. The blocks lie further apart from the boot on (`BoardType.sync_span`), so no neighbour has to move. `sync_slots` in `status` says how many. What the bus carries at the sample rate is counted, too: at 96 kHz it is full before the blocks are|feature/wider-sync-blocks, on top of integration|Simulated (`tests/test_sync_slots.py`, `tests/test_boards.py`). Card: all outputs of all DSPs at once on both cards, every word right, blocks of 64 and 256|
|Values of control outputs for the PC without asking a DSP: `export` lets the DSP write each new value into a word of the card's memory, `read_words` reads many at once, `unexport` ends it. `host_values` in `status`. No change of the module|feature/host-values 5a1ef77|Simulated (`tests/test_host_values.py`). Card, both: 64 values from two DSPs, 25,000 changes a second, all right, bridge audio exact beside it|
|`poke` clears the longest time of a DSP's sync chain since boot, `_tcount` at DM 0xC40D, and nothing else: no other address, no other value. `peek` reads it. So the real time of a module can be measured, as the difference from an empty DSP|feature/clear-high-water|Simulated (`tests/test_poke.py`). On the Pulsar II, 2 Jan 2027: 17 clears on one DSP, all accepted, the value moved each time it could|
|Many words of the DSPs in one request, for lights: `peek_many`, for at most the time given, and in `status`|feature/peek-many e6f2ec6|Simulated (`tests/test_peek_many.py`). **Not yet on a card**|
|Values for many inputs in one request, for signals that a program makes: `set_many`, all or none, only where `set` was before. `status` and projects keep the value of `set`|feature/set-many|Simulated (`tests/test_set_many.py`). One request for each value: 13,000 a second on both cards, none lost, .3 ms until it is back in the PC. On both cards 29 Dec: 16 signals about 1000 times a second, 3000 pulses of 3 ms, none lost|
|A value for a sync input is two words, for even and odd samples. They went to the card as two messages. With more than a sample between them the module heard a change as new, old, new: a gate made from it opened twice. Now the same commands go in one message|fix/both-halves-at-once|Fault seen on a Pulsar II on 31 Dec, 28 of 64 changes. Simulated (`tests/test_both_halves.py`). On the Pulsar II after it: 64 changes, none doubled|

### Compatibility

- The register writes of a Pulsar II boot are unchanged up to feature/board-types (compared in simulation). After it: the slot windows are cleared, and the route of the bridge is set.
- The start addresses of the sync blocks differ from those of SCOPE since feature/wider-sync-blocks, and boot sets them from the last DSP down.
- New ioctls, no existing one changed. New daemon with an old module: runs without the bridge, traces and gliding delay lines. With a module that has 16 bridge channels it uses those. An old daemon finds no bridge in a new module: update both.
- Four more modules on DSP0 of cards with a P-Plate: 6 cycles, about 370 words of program and 360 of data memory. Not with `--no-midi`.
- A Scope card is not started without `--untested`.
- Controllers do not work in SCOPE synths: M_C_IO7 needs messages of a SCOPE host and is left out.

### Tests

`python3 tests/test_boards.py`, `test_control_wires.py`, `test_set_many.py`, `test_both_halves.py`, `test_device_ports.py`, `test_bridge.py`, `test_gui.py`, `test_midi_devices.py`, `test_midi_sockets.py`, `test_traces.py`, `test_device_inputs.py`, `test_delay_lines.py`, `test_sync_slots.py`, `test_modular_panels.py`, `test_load_order.py`, `test_host_values.py`, `test_peek_many.py`, `test_poke.py`, `bash tests/kernel/run.sh`. They need the owner's imported DSP files, none is in this repository.

### Before the pull request

- [ ] 64 bridge channels on both cards: 16, 32, 48, 64, bit exact, time in the interrupt
- [ ] Bridge: several hours, and on the Pulsar II
- [ ] Playback pointer: the card fetches a ring section up to about 5 samples after its counter has reached it. A program that lets ALSA silence what has been played (`silence_size` = boundary) loses words at section starts. Seen on the card. Report the pointer a little later, or document it
- [ ] MIDI sockets with a real keyboard
- [x] Signal traces on the SCOPE SP: a section of 64 samples is enough distance to what is being written
- [ ] Signal traces: several hours, Pulsar II
- [x] Opened device inputs on the card
- [x] Gliding delay lines on the SCOPE SP
- [x] Eight gliding delay lines at once, time in the interrupt
- [ ] Gliding delay lines on the Pulsar II
- [ ] Sync slots taken back: on the card, any click for the readers that move?
- [ ] Way back to the own clock on the card
- [ ] Decide on the async cleanup: only with a spare card start and permission
- [x] README.md and README.it.md for the new user-visible features (the Italian by us, to be read by the author)
- [x] `--clock-tests` is called an experiment in its help and in the protocol
- [ ] Merge upstream `main`, run all tests again (26 Dec: upstream is still at ff06f21, nothing to merge)
- [ ] Ask the author: one package or single pull requests in the order of the branches

Not part of it: branch `package`, our own Debian version 0.6.1+vosN with another maintainer.
