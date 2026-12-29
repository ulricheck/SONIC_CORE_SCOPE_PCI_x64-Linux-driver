# SPDX-License-Identifier: GPL-2.0-or-later
"""Board types: what differs between the cards that share the 'pluto' DSP system (docs/boot_sequence.md 2.3).

num_dsp is preset in the OS images (numDSP); uc_dsp and sync_dsp are the DSPs whose image has the uC interface
(ucInit) and the Sync Plate code (init_syncPlate). tests/test_boards.py checks the table against the images.
"""
import os


class BoardType:
    def __init__(self, name, title, pci_device, board_id, num_dsp, uc_dsp, sync_dsp, images, hardware, async_fifo=None,
                 sync_span=0x20):
        self.name, self.title = name, title
        self.pci_device = pci_device
        self.board_id = board_id        # (BAR[0] >> 8) & 0x1f
        self.num_dsp = num_dsp
        self.uc_dsp = uc_dsp
        self.sync_dsp = sync_dsp
        self.images = images            # file of DSP d = images[d], the last entry serves all further DSPs
        self.async_fifo = async_fifo    # OS variable fifoFulSize, set with the rate (None: keep the preset)
        # Words between the sync blocks of two DSPs, see pulsar_modules.TCB: a block with n outputs takes 2 n + 8. SCOPE boots with 0x20
        # and moves the neighbours when one grows; the area up to the PC window has room for wider ones from the start.
        self.sync_span = sync_span
        self.hardware = hardware        # boot sequence known to work on a card; otherwise simulation only

    def os_image(self, dsp_dir, dsp):
        return os.path.join(dsp_dir, self.images[min(dsp, len(self.images) - 1)])


PULSAR2 = BoardType("pulsar2", "Pulsar II", 0x0600, 6, 6, 5, 4, ["puls2os%d.21k" % d for d in range(6)], True, sync_span=0x40)
SCOPE = BoardType("scope", "Scope (14 DSPs)", 0x0200, 2, 14, 2, 2,
                  ["scopeos0.21k", "scopeos.21k", "scopeos2.21k", "scopeos.21k"], False, async_fifo=0x39, sync_span=0x2C)
# I/O plates by backplateID. All of these take the 11 bit config word of the PPlate; any other needs its own code.
PLATES = {2: "PPlate", 3: "PPlatePlus", 4: "CPlate2", 0x0A: "ZPlate", 0x0B: "ZPlatePlus", 0x19: "PPlate", 0x3B: "ZPlate"}
P_PLATES = (2, 3, 0x19)          # plates served by the P2_*.dsp input and output modules
TYPES = {t.name: t for t in (PULSAR2, SCOPE)}


def from_raw_id(raw):
    """Type of the card with this BAR[0] value, None if unknown."""
    return next((t for t in TYPES.values() if t.board_id == (raw >> 8) & 0x1F), None)
