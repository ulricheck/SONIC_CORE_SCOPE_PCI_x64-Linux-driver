// SPDX-License-Identifier: GPL-2.0-or-later
// Copyright (C) 2026 Serafino Christian (Faghy) <fag@faghy.it>
/*
 * Creamware / Sonic Core Pulsar 2 ALSA PCM (docs/pcm_streaming.md)
 *
 * Zero-copy: each ALSA channel is one 16 KB ring (0x1000 x 32-bit, MSB-justified). The card's
 * bus-master engine moves one word per slot per sample between the ring and DSP DM 0xC000 + 2*slot;
 * the ring index being played is BAR+0x10 & 0xfff. Which slots carry which channel is decided by the
 * userspace loader (it builds the DSP graph) and passed in with PULSAR_IOCTL_SET_ROUTE; the PCM device
 * is created on the first valid route.
 */

#include <linux/pci.h>
#include <linux/io.h>
#include <linux/delay.h>
#include <sound/core.h>
#include <sound/pcm.h>
#include <sound/pcm_params.h>

#include "pulsar.h"

static void slot_write(struct pulsar_card *chip, unsigned int s, u32 entry)
{
	writel(entry, chip->iobase + PULSAR_SLOT_A(s));
	writel(entry, chip->iobase + PULSAR_SLOT_B(s));
}

static bool is_playback(struct pulsar_card *chip, const struct pulsar_stream *st)
{
	return st == &chip->playback || st == &chip->bridge_play;
}

/* A slot number of 0 means no slot: the table starts with its header words. */
static void stream_idle_slots(struct pulsar_card *chip, struct pulsar_stream *st)
{
	unsigned int c;

	for (c = 0; c < st->channels; c++)
		if (st->slots[c])
			slot_write(chip, st->slots[c], PULSAR_SLOT_IDLE);
	st->armed = st->running = st->live = false;
}

/* An idle playback slot repeats its window: a stopped stream has to leave silence there. */
static void stream_clear_windows(struct pulsar_card *chip, struct pulsar_stream *st)
{
	unsigned int c;

	for (c = 0; c < st->channels; c++)
		if (st->slots[c])
			memset_io(chip->iobase + PULSAR_SLOT_WIN(st->slots[c]), 0, 0x200);
}

static void ring_clear(struct pulsar_stream *st, u64 mask)
{
	unsigned int c;

	for (c = 0; c < st->channels; c++)
		if (mask & BIT_ULL(c))
			memset(st->substream->runtime->dma_area + c * PULSAR_RING_BYTES, 0, PULSAR_RING_BYTES);
}

/* highest slot of both devices, caller holds reg_lock */
unsigned int pulsar_pcm_max_slot(struct pulsar_card *chip)
{
	const struct pulsar_pcm_route *r = &chip->route;
	const struct pulsar_bridge_route *b = &chip->bridge;
	unsigned int c, m = PULSAR_SLOT_FIRST;

	for (c = 0; c < r->play_channels; c++)
		m = max_t(unsigned int, m, r->play_slot[c]);
	for (c = 0; c < r->cap_channels; c++)
		m = max_t(unsigned int, m, r->cap_slot[c]);
	for (c = 0; c < b->play_channels; c++)
		m = max_t(unsigned int, m, b->play_slot[c]);
	for (c = 0; c < b->cap_channels; c++)
		m = max_t(unsigned int, m, b->cap_slot[c]);
	return m;
}

static bool in_slots(const u16 *slots, unsigned int n, unsigned int s)
{
	while (n--)
		if (slots[n] == s)
			return true;
	return false;
}

static bool route_has_slot(const struct pulsar_pcm_route *r, unsigned int s)
{
	return in_slots(r->play_slot, r->play_channels, s) || in_slots(r->cap_slot, r->cap_channels, s);
}

bool pulsar_pcm_slot_used(struct pulsar_card *chip, unsigned int s)
{
	const struct pulsar_bridge_route *b = &chip->bridge;

	return route_has_slot(&chip->route, s) || in_slots(b->play_slot, b->play_channels, s) ||
	       in_slots(b->cap_slot, b->cap_channels, s);
}

/* Lay out the slot table in both banks (scScope.sys rebuild @0x180010960). No stream may be running. */
static void table_layout(struct pulsar_card *chip)
{
	unsigned int s, maxslot, end, n;
	u32 w0;

	maxslot = max(pulsar_pcm_max_slot(chip), pulsar_delay_max_slot(chip));	/* host delay lines, pulsar_delay.c */
	end = maxslot + 1;
	n = maxslot + 1 > PULSAR_SLOT_PC_FIRST + 2 ? maxslot + 1 - PULSAR_SLOT_PC_FIRST : 2;

	for (s = PULSAR_SLOT_FIRST; s < end; s++)
		slot_write(chip, s, PULSAR_SLOT_IDLE);
	pulsar_delay_restore_entries(chip);		/* delay lines keep running */
	slot_write(chip, end, 0);			/* terminator */
	chip->slot_end = end;

	w0 = readl(chip->iobase + PULSAR_SLOT_A(0));
	w0 = (w0 & 0xc03fffff) | (n & 0x1f) << 25 | (n & 0xe0) << 17;
	writel(w0, chip->iobase + PULSAR_SLOT_A(0));
	writel(w0 + 1, chip->iobase + PULSAR_SLOT_A(1));
}

static const struct snd_pcm_hardware pulsar_pcm_hw = {
	.info = SNDRV_PCM_INFO_MMAP | SNDRV_PCM_INFO_MMAP_VALID |
		SNDRV_PCM_INFO_NONINTERLEAVED | SNDRV_PCM_INFO_BLOCK_TRANSFER,
	.formats = SNDRV_PCM_FMTBIT_S32_LE,
	.rates = SNDRV_PCM_RATE_KNOT,
	.buffer_bytes_max = PULSAR_BRIDGE_CHANNELS * PULSAR_RING_BYTES,
	.period_bytes_min = 64 * 4,
	.period_bytes_max = PULSAR_BRIDGE_CHANNELS * PULSAR_RING_BYTES / 4,
	.periods_min = 4,
	.periods_max = 64,
};

static struct pulsar_stream *to_stream(struct snd_pcm_substream *ss)
{
	struct pulsar_card *chip = snd_pcm_substream_chip(ss);

	if (ss->pcm->device == PULSAR_BRIDGE_DEVICE)
		return ss->stream == SNDRV_PCM_STREAM_PLAYBACK ? &chip->bridge_play : &chip->bridge_cap;
	return ss->stream == SNDRV_PCM_STREAM_PLAYBACK ? &chip->playback : &chip->capture;
}

static int pulsar_pcm_open(struct snd_pcm_substream *ss)
{
	struct pulsar_card *chip = snd_pcm_substream_chip(ss);
	struct pulsar_stream *st = to_stream(ss);
	struct snd_pcm_runtime *runtime = ss->runtime;
	const struct pulsar_pcm_route *r = &chip->route;
	const struct pulsar_bridge_route *b = &chip->bridge;
	bool play = ss->stream == SNDRV_PCM_STREAM_PLAYBACK;
	bool bridge = ss->pcm->device == PULSAR_BRIDGE_DEVICE;
	unsigned int channels;
	unsigned long flags;
	int err;

	mutex_lock(&chip->route_mutex);
	if (bridge)
		channels = play ? b->play_channels : b->cap_channels;
	else
		channels = play ? r->play_channels : r->cap_channels;
	if (!chip->route_valid || (bridge && !chip->bridge_valid) || !channels) {
		mutex_unlock(&chip->route_mutex);
		return -ENODEV;
	}
	spin_lock_irqsave(&chip->reg_lock, flags);
	st->substream = ss;
	if (bridge)
		st->slots = play ? b->play_slot : b->cap_slot;
	else
		st->slots = play ? r->play_slot : r->cap_slot;
	st->channels = channels;
	st->armed = st->running = st->live = false;
	st->clear_mask = 0;
	spin_unlock_irqrestore(&chip->reg_lock, flags);
	mutex_unlock(&chip->route_mutex);

	runtime->hw = pulsar_pcm_hw;
	runtime->hw.rate_min = runtime->hw.rate_max = r->rate;
	runtime->hw.channels_min = bridge ? min_t(unsigned int, channels, PULSAR_BRIDGE_LEAST) : channels;
	runtime->hw.channels_max = channels;

	err = snd_pcm_hw_constraint_single(runtime, SNDRV_PCM_HW_PARAM_BUFFER_SIZE, PULSAR_RING_FRAMES);
	if (err < 0)
		return err;
	return snd_pcm_hw_constraint_single(runtime, SNDRV_PCM_HW_PARAM_PERIOD_SIZE, r->block);
}

static int pulsar_pcm_close(struct snd_pcm_substream *ss)
{
	struct pulsar_card *chip = snd_pcm_substream_chip(ss);
	struct pulsar_stream *st = to_stream(ss);
	unsigned long flags;

	mutex_lock(&chip->route_mutex);
	spin_lock_irqsave(&chip->reg_lock, flags);
	st->substream = NULL;
	st->clear_mask = 0;
	spin_unlock_irqrestore(&chip->reg_lock, flags);
	mutex_unlock(&chip->route_mutex);
	return 0;
}

static int pulsar_pcm_hw_params(struct snd_pcm_substream *ss, struct snd_pcm_hw_params *hw)
{
	struct pulsar_card *chip = snd_pcm_substream_chip(ss);
	dma_addr_t addr = ss->runtime->dma_addr;

	/* the slot entry keeps flags in the low 14 bits and the engine is 32-bit */
	if ((addr & (PULSAR_RING_BYTES - 1)) || upper_32_bits(addr)) {
		dev_err(ss->pcm->card->dev, "DMA ring at %pad is not 16 KB aligned below 4 GB\n", &addr);
		return -ENOMEM;
	}
	spin_lock_irq(&chip->reg_lock);
	to_stream(ss)->channels = params_channels(hw);
	spin_unlock_irq(&chip->reg_lock);
	return 0;
}

static int pulsar_pcm_hw_free(struct snd_pcm_substream *ss)
{
	struct pulsar_card *chip = snd_pcm_substream_chip(ss);
	struct pulsar_stream *st = to_stream(ss);
	unsigned long flags;
	bool was_live;

	spin_lock_irqsave(&chip->reg_lock, flags);
	was_live = st->live;
	stream_idle_slots(chip, st);
	st->clear_mask = 0;			/* the rings go now */
	spin_unlock_irqrestore(&chip->reg_lock, flags);

	/* the engine may still prefetch from the ring: wait two blocks before ALSA frees it */
	if (was_live) {
		synchronize_irq(chip->irq);
		msleep(2 * 1000 * chip->route.block / chip->route.rate + 10);
	}
	return 0;
}

static int pulsar_pcm_prepare(struct snd_pcm_substream *ss)
{
	struct pulsar_card *chip = snd_pcm_substream_chip(ss);
	struct pulsar_stream *st = to_stream(ss);
	unsigned long flags;

	spin_lock_irqsave(&chip->reg_lock, flags);
	stream_idle_slots(chip, st);
	stream_clear_windows(chip, st);
	st->clear = 0;
	st->clear_mask = 0;
	if (st == &chip->bridge_cap)		/* channels without a slot read as silence */
		ring_clear(st, ~0ull);
	spin_unlock_irqrestore(&chip->reg_lock, flags);
	return 0;
}

static int pulsar_pcm_trigger(struct snd_pcm_substream *ss, int cmd)
{
	struct pulsar_card *chip = snd_pcm_substream_chip(ss);
	struct pulsar_stream *st = to_stream(ss);

	spin_lock(&chip->reg_lock);
	switch (cmd) {
	case SNDRV_PCM_TRIGGER_START:
		st->armed = true;		/* slots go live at the next ring wrap (ISR) */
		break;
	case SNDRV_PCM_TRIGGER_STOP:
		stream_idle_slots(chip, st);
		if (is_playback(chip, st)) {
			stream_clear_windows(chip, st);
			st->clear = 2;		/* again, when what was on its way has arrived */
		}
		break;
	default:
		spin_unlock(&chip->reg_lock);
		return -EINVAL;
	}
	spin_unlock(&chip->reg_lock);
	return 0;
}

static snd_pcm_uframes_t pulsar_pcm_pointer(struct snd_pcm_substream *ss)
{
	struct pulsar_card *chip = snd_pcm_substream_chip(ss);

	if (!to_stream(ss)->running)
		return 0;
	return readl(chip->iobase + PULSAR_REG_SAMPLE_COUNT) & PULSAR_COUNTER_MASK;
}

static const struct snd_pcm_ops pulsar_pcm_ops = {
	.open = pulsar_pcm_open,
	.close = pulsar_pcm_close,
	.hw_params = pulsar_pcm_hw_params,
	.hw_free = pulsar_pcm_hw_free,
	.prepare = pulsar_pcm_prepare,
	.trigger = pulsar_pcm_trigger,
	.pointer = pulsar_pcm_pointer,
};

/* Called from the ISR after the IRQ was acknowledged; one IRQ per route.block frames. */
static bool stream_tick(struct pulsar_card *chip, struct pulsar_stream *st, u32 pos, u32 flag)
{
	dma_addr_t base;
	unsigned int c;

	if (st->clear && !--st->clear) {
		if (is_playback(chip, st)) {
			if (!st->live)
				stream_clear_windows(chip, st);
		} else if (st->substream) {
			ring_clear(st, st->clear_mask);
			st->clear_mask = 0;
		}
	}
	if (!st->substream)
		return false;
	if (st->armed && pos < chip->route.block) {
		/* ring index just wrapped: ALSA buffer offset 0 == ring index 0 */
		base = st->substream->runtime->dma_addr;
		for (c = 0; c < st->channels; c++)
			if (st->slots[c])
				slot_write(chip, st->slots[c],
					   lower_32_bits(base + c * PULSAR_RING_BYTES) | flag);
		st->armed = false;
		st->running = st->live = true;
		return false;
	}
	return st->running;
}

void pulsar_pcm_interrupt(struct pulsar_card *chip)
{
	struct snd_pcm_substream *play = NULL, *cap = NULL, *bplay = NULL, *bcap = NULL;
	u32 pos;

	spin_lock(&chip->reg_lock);
	pos = readl(chip->iobase + PULSAR_REG_SAMPLE_COUNT) & PULSAR_COUNTER_MASK;
	if (stream_tick(chip, &chip->playback, pos, 0))
		play = chip->playback.substream;
	if (stream_tick(chip, &chip->capture, pos, PULSAR_SLOT_CAPTURE))
		cap = chip->capture.substream;
	if (stream_tick(chip, &chip->bridge_play, pos, 0))
		bplay = chip->bridge_play.substream;
	if (stream_tick(chip, &chip->bridge_cap, pos, PULSAR_SLOT_CAPTURE))
		bcap = chip->bridge_cap.substream;
	spin_unlock(&chip->reg_lock);

	if (play)
		snd_pcm_period_elapsed(play);
	if (cap)
		snd_pcm_period_elapsed(cap);
	if (bplay)
		snd_pcm_period_elapsed(bplay);
	if (bcap)
		snd_pcm_period_elapsed(bcap);
}

/* Stop the engine touching our rings (remove / shutdown). */
void pulsar_pcm_quiesce(struct pulsar_card *chip)
{
	unsigned long flags;

	spin_lock_irqsave(&chip->reg_lock, flags);
	if (chip->route_valid) {
		stream_idle_slots(chip, &chip->playback);
		stream_idle_slots(chip, &chip->capture);
	}
	if (chip->bridge_valid) {
		stream_idle_slots(chip, &chip->bridge_play);
		stream_idle_slots(chip, &chip->bridge_cap);
	}
	writel(0, chip->iobase + PULSAR_REG_INT_STATUS);	/* reg1 = 0: no block IRQs (Windows last close) */
	spin_unlock_irqrestore(&chip->reg_lock, flags);
}

static int pulsar_pcm_create(struct pulsar_card *chip, unsigned int device, const char *name,
			     unsigned int channels, struct snd_pcm **result)
{
	struct snd_pcm *pcm;
	int err;

	err = snd_pcm_new(chip->card, device ? "Pulsar Bridge" : "Pulsar PCM", device, 1, 1, &pcm);
	if (err < 0)
		return err;
	pcm->private_data = chip;
	strscpy(pcm->name, name, sizeof(pcm->name));
	snd_pcm_set_ops(pcm, SNDRV_PCM_STREAM_PLAYBACK, &pulsar_pcm_ops);
	snd_pcm_set_ops(pcm, SNDRV_PCM_STREAM_CAPTURE, &pulsar_pcm_ops);
	snd_pcm_set_managed_buffer_all(pcm, SNDRV_DMA_TYPE_DEV, &chip->pci->dev,
				       channels * PULSAR_RING_BYTES + PULSAR_RING_GUARD,
				       channels * PULSAR_RING_BYTES + PULSAR_RING_GUARD);
	/* the card is already registered: register the new device (incl. /proc/asound entries) ... */
	err = snd_card_register(chip->card);
	if (err < 0)
		return err;
	*result = pcm;
	/* ... and tell udev/PipeWire to re-probe the card, which had no PCM when it first appeared */
	kobject_uevent(&chip->card->card_dev.kobj, KOBJ_CHANGE);
	return 0;
}

static bool slots_ok(const u16 *slots, unsigned int n, unsigned int lo, unsigned int hi)
{
	unsigned int i, j;

	for (i = 0; i < n; i++) {
		if (slots[i] < lo || slots[i] > hi)
			return false;
		for (j = 0; j < i; j++)
			if (slots[i] == slots[j])
				return false;
	}
	return true;
}

int pulsar_pcm_set_route(struct pulsar_card *chip, const struct pulsar_pcm_route *r)
{
	unsigned long flags;
	int err = 0;

	if (!r->rate || r->block < 64 || r->block > 1024 || (r->block & (r->block - 1)) ||
	    (!r->play_channels && !r->cap_channels) ||
	    r->play_channels > PULSAR_MAX_CHANNELS || r->cap_channels > PULSAR_MAX_CHANNELS ||
	    !slots_ok(r->play_slot, r->play_channels, PULSAR_SLOT_PC_FIRST, PULSAR_SLOT_MAX) ||
	    !slots_ok(r->cap_slot, r->cap_channels, 0x40, PULSAR_SLOT_PC_FIRST - 1))
		return -EINVAL;

	mutex_lock(&chip->route_mutex);
	/* a bridge stream of the time before has no slots any more and may stay open */
	if (chip->playback.substream || chip->capture.substream ||
	    (chip->bridge_valid && (chip->bridge_play.substream || chip->bridge_cap.substream))) {
		err = -EBUSY;
		goto out;
	}
	spin_lock_irqsave(&chip->reg_lock, flags);
	/* the DSP graph is new: whoever built it says anew where the bridge leads */
	memset(&chip->bridge, 0, sizeof(chip->bridge));
	chip->bridge_valid = false;
	chip->bridge_play.clear = chip->bridge_play.channels = 0;
	chip->bridge_cap.clear = chip->bridge_cap.channels = 0;
	chip->route = *r;
	table_layout(chip);
	chip->route_valid = true;
	spin_unlock_irqrestore(&chip->reg_lock, flags);

	/* both directions always exist; open() fails with -ENODEV for a direction the route lacks */
	if (!chip->pcm)
		err = pulsar_pcm_create(chip, 0, "Pulsar2 DSP Audio", PULSAR_MAX_CHANNELS, &chip->pcm);
out:
	mutex_unlock(&chip->route_mutex);
	return err;
}

static bool bridge_ok(struct pulsar_card *chip, const struct pulsar_bridge_route *r)
{
	unsigned int c, i;

	if (r->flags || !r->play_channels || r->play_channels > PULSAR_BRIDGE_CHANNELS ||
	    !r->cap_channels || r->cap_channels > PULSAR_BRIDGE_CHANNELS ||
	    !slots_ok(r->play_slot, r->play_channels, PULSAR_SLOT_PC_FIRST, PULSAR_SLOT_MAX - 1))
		return false;			/* the slot after the last one ends the table */
	for (c = 0; c < r->play_channels; c++)
		if (route_has_slot(&chip->route, r->play_slot[c]))
			return false;
	for (c = 0; c < r->cap_channels; c++) {
		unsigned int s = r->cap_slot[c];

		if (!s)
			continue;
		if (s < 0x40 || s >= PULSAR_SLOT_PC_FIRST || route_has_slot(&chip->route, s))
			return false;
		for (i = 0; i < c; i++)		/* one ring per slot */
			if (r->cap_slot[i] == s)
				return false;
	}
	return true;
}

/* Capture channels change their slots while the stream runs. Caller holds reg_lock. */
static void bridge_move_capture(struct pulsar_card *chip, const u16 *old, const u16 *new, unsigned int n)
{
	struct pulsar_stream *st = &chip->bridge_cap;
	u64 lost = 0;
	unsigned int c;

	for (c = 0; c < n; c++)
		if (old[c] && old[c] != new[c]) {
			slot_write(chip, old[c], PULSAR_SLOT_IDLE);
			lost |= BIT_ULL(c);
		}
	if (!st->substream || !st->live)
		return;
	for (c = 0; c < min(n, st->channels); c++)	/* no ring beyond the open ones */
		if (new[c] && old[c] != new[c]) {
			slot_write(chip, new[c],
				   lower_32_bits(st->substream->runtime->dma_addr + c * PULSAR_RING_BYTES) |
				   PULSAR_SLOT_CAPTURE);
			lost &= ~BIT_ULL(c);
			st->clear_mask &= ~BIT_ULL(c);
		}
	/* what is left in a ring would be heard again and again */
	if (lost) {
		ring_clear(st, lost);
		st->clear_mask |= lost;
		st->clear = 2;
	}
}

int pulsar_pcm_set_bridge(struct pulsar_card *chip, const struct pulsar_bridge_route *r)
{
	struct pulsar_bridge_route old;
	bool in_use, same;
	unsigned long flags;
	unsigned int c;
	int err = 0;

	mutex_lock(&chip->route_mutex);
	if (!chip->route_valid || !bridge_ok(chip, r)) {
		err = -EINVAL;
		goto out;
	}
	old = chip->bridge;
	in_use = chip->bridge_play.substream || chip->bridge_cap.substream;
	same = chip->bridge_valid && old.play_channels == r->play_channels && old.cap_channels == r->cap_channels &&
	       !memcmp(old.play_slot, r->play_slot, sizeof(old.play_slot));
	if (in_use && !same) {
		err = -EBUSY;
		goto out;
	}

	spin_lock_irqsave(&chip->reg_lock, flags);
	for (c = 0; c < r->play_channels; c++)
		if (pulsar_delay_slot_used(chip, r->play_slot[c]))
			err = -EBUSY;
	for (c = 0; c < r->cap_channels; c++)
		if (r->cap_slot[c] && pulsar_delay_slot_used(chip, r->cap_slot[c]))
			err = -EBUSY;
	if (!err) {
		chip->bridge = *r;
		chip->bridge_valid = true;
		pulsar_table_extent(chip);
		if (same) {
			bridge_move_capture(chip, old.cap_slot, r->cap_slot, r->cap_channels);
		} else {
			chip->bridge_play.slots = chip->bridge.play_slot;
			chip->bridge_play.channels = r->play_channels;
			stream_clear_windows(chip, &chip->bridge_play);
		}
	}
	spin_unlock_irqrestore(&chip->reg_lock, flags);

	if (!err && !chip->bridge_pcm)
		err = pulsar_pcm_create(chip, PULSAR_BRIDGE_DEVICE, "Pulsar2 DSP Bridge", PULSAR_BRIDGE_CHANNELS,
					&chip->bridge_pcm);
out:
	mutex_unlock(&chip->route_mutex);
	return err;
}

/* The program that built the DSP graph is gone: the slots mean nothing any more, and an open stream would keep
 * the next one from setting its route. */
void pulsar_pcm_end_bridge(struct pulsar_card *chip)
{
	struct snd_pcm_substream *ss[2];
	unsigned long flags;
	unsigned int i;

	mutex_lock(&chip->route_mutex);
	chip->bridge_valid = false;
	ss[0] = chip->bridge_play.substream;
	ss[1] = chip->bridge_cap.substream;
	for (i = 0; i < 2; i++) {
		if (!ss[i])
			continue;
		snd_pcm_stream_lock_irqsave(ss[i], flags);
		if (snd_pcm_running(ss[i]))
			snd_pcm_stop(ss[i], SNDRV_PCM_STATE_XRUN);
		snd_pcm_stream_unlock_irqrestore(ss[i], flags);
	}
	mutex_unlock(&chip->route_mutex);
}
