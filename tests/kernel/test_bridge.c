/* SPDX-License-Identifier: GPL-2.0-or-later */
/* The PCM code of the driver against a card made of memory:  sh tests/kernel/run.sh */
#include "../../pulsar_delay.c"
#include "../../pulsar_pcm.c"
#include <math.h>

static int failures;
#define CHECK(x) do { if (!(x)) { failures++; printf("%s:%d: %s\n", __FILE__, __LINE__, #x); } } while (0)

static struct pulsar_card card, *chip = &card;
static struct pci_dev pci;
static struct snd_card snd;
static u32 dsp_in[0x200], dsp_out[0x200];      /* what the DSPs read from a playback slot, and send on a capture slot */
static u32 count, beyond;                      /* beyond: reads of memory that is not ours */

/* One sample of the bus master engine. A window keeps the last 128 words, an idle slot repeats them. */
static void sample(void)
{
	u8 *b = chip->iobase;
	u32 pos = count & 0xfff, s, e;

	for (s = PULSAR_SLOT_FIRST; (e = readl(b + PULSAR_SLOT_A(s))); s++) {
		u32 *win = (u32 *)(b + PULSAR_SLOT_WIN(s)) + (pos & 127), *ring;

		if (s >= 0x200) { CHECK(!"the table has an end"); exit(1); }
		if (s < PULSAR_SLOT_PC_FIRST && !(e & 1))
			continue;
		if (e != PULSAR_SLOT_IDLE) {
			u32 len = e & 2 ? 0x8000 : 0x1000;

			ring = (u32 *)(uintptr_t)(e & ~(u32)0x3fff) + ((count + ((e & 0x3ffc) >> 2)) & (len - 1));
			if (e & 1) { *ring = dsp_out[s]; continue; }
			*win = *ring;
			if (!((((uintptr_t)ring >> 2) + 1) & (len - 1))) {      /* the bus reads ahead, over the end of the ring. Seen on the card */
				beyond += !low_mapped((uintptr_t)ring + 4) || !low_mapped((uintptr_t)ring + 4 + 0xfff);
			}
		}
		dsp_in[s] = *win;
	}
	writel(++count, b + PULSAR_REG_SAMPLE_COUNT);
	if (chip->route.block && !(count % chip->route.block)) {
		pulsar_pcm_interrupt(chip);
		pulsar_delay_interrupt(chip);
	}
}
static void samples(int n) { while (n--) sample(); }
static void to_wrap(void) { do sample(); while (count & 0xfff); samples(1); }

static unsigned int only;                      /* so many channels are opened, 0: all */
static struct snd_pcm_substream *open_pcm(struct snd_pcm *pcm, int stream, int *err)
{
	struct snd_pcm_hw_params hw;
	struct snd_pcm_substream *s = calloc(1, sizeof(*s));

	s->pcm = pcm; s->stream = stream; s->runtime = calloc(1, sizeof(*s->runtime));
	*err = pcm->ops[stream]->open(s);
	if (*err) return NULL;
	CHECK(s->runtime->hw.channels_max * PULSAR_RING_BYTES <= pcm->bytes);
	s->runtime->dma_area = low_memory(pcm->bytes);
	s->runtime->dma_addr = (uintptr_t)s->runtime->dma_area;
	memset(s->runtime->dma_area, 0x55, pcm->bytes);
	hw.channels = only ? only : s->runtime->hw.channels_max;
	CHECK(hw.channels >= s->runtime->hw.channels_min && hw.channels <= s->runtime->hw.channels_max);
	CHECK(!pcm->ops[stream]->hw_params(s, &hw) && !pcm->ops[stream]->prepare(s));
	return s;
}
static void start(struct snd_pcm_substream *s) { spinlock_t *l = &chip->reg_lock; (void)l; s->pcm->ops[s->stream]->trigger(s, SNDRV_PCM_TRIGGER_START); s->state = SNDRV_PCM_STATE_RUNNING; }
static void close_pcm(struct snd_pcm_substream *s)
{
	if (snd_pcm_running(s)) snd_pcm_stop(s, SNDRV_PCM_STATE_SETUP);
	s->pcm->ops[s->stream]->hw_free(s);
	memset(s->runtime->dma_area, 0x55, s->pcm->bytes);                  /* somebody else's memory now */
	s->pcm->ops[s->stream]->close(s);
}
static u32 *ring(struct snd_pcm_substream *s, int c) { return (u32 *)s->runtime->dma_area + c * 0x1000; }

static const struct pulsar_pcm_route ROUTE = {.rate = 44100, .block = 1024, .play_slot = {0x180, 0x181}, .cap_slot = {0x52, 0x53}, .play_channels = 2, .cap_channels = 2};
static struct pulsar_bridge_route bridge16(void)
{
	struct pulsar_bridge_route r = {.play_channels = 16, .cap_channels = 16};

	for (int c = 0; c < 16; c++) r.play_slot[c] = 0x182 + c;
	return r;
}
static unsigned int header_count(void) { u32 w = readl(chip->iobase + PULSAR_SLOT_A(0)); return (w >> 25 & 0x1f) | (w >> 17 & 0xe0); }

/* The gliding line. A ramp goes in, so what comes out says from when it is. The engine here has no round trip of its own. */
static double heard(u32 out) { return (double)(count - 1) - (s32)out / 512. + DLY_LAT; }
static double glide_run(u32 in, u32 time, u32 tap, double samples_late, long n, double *lo, double *hi)
{
	double last = heard(dsp_in[tap]), now = last;

	*lo = 1e9; *hi = -1e9;
	while (n--) {
		dsp_out[in] = count * 512; dsp_out[time] = (u32)(samples_late * 2048);
		sample();
		now = heard(dsp_in[tap]);
		*lo = min(*lo, now - last); *hi = max(*hi, now - last); last = now;
	}
	return now;
}
static void run_on(int ms) { while (ms-- > 0) samples(44); }
static void glide(void)
{
	struct pulsar_delay_alloc a = {.kind = PULSAR_DELAY_GLIDE, .write_slot = 0x62, .time_slot = 0x63, .ntaps = 1, .tap_slot = {0x1b3}}, b;
	const double least = 2 * 1024 + 130, most = PULSAR_GLIDE_MAX;
	double lo, hi, d, want, was;
	unsigned int before = header_count();
	int i;

	stub_sleep = run_on;
	b = a; b.ntaps = 0; CHECK(!pulsar_delay_alloc(chip, &b) && !b.handle && header_count() == before);   /* only asks */
	b = a; b.time_slot = 0x62; CHECK(pulsar_delay_alloc(chip, &b) == -EINVAL);
	b = a; b.time_slot = 0; CHECK(pulsar_delay_alloc(chip, &b) == -EINVAL);
	b = a; b.time_slot = 0x52; CHECK(pulsar_delay_alloc(chip, &b) == -EBUSY);                             /* the stereo device has it */
	b = a; b.ntaps = 2; CHECK(pulsar_delay_alloc(chip, &b) == -EINVAL);
	CHECK(!pulsar_delay_alloc(chip, &a) && a.tap_slot[0] == 0x1b3);
	b = a; b.write_slot = 0x64; b.time_slot = 0x63; b.tap_slot[0] = 0; CHECK(pulsar_delay_alloc(chip, &b) == -EBUSY);
	{ struct pulsar_bridge_route t = bridge16(); t.cap_slot[1] = 0x63; CHECK(pulsar_pcm_set_bridge(chip, &t) == -EBUSY); }

	/* the first time is there at once, to the sample */
	glide_run(0x62, 0x63, 0x1b3, 5000, 20000, &lo, &hi);
	CHECK(glide_run(0x62, 0x63, 0x1b3, 5000, 5000, &lo, &hi) == 5000 && lo == 0 && hi == 0);
	/* another one is reached as in Rack: 1 - 4^-(distance / 10000) samples a sample */
	for (i = 0; i < 6; i++) {
		static const double to[] = {5425.7, 11077, 69894, 4410, 200000, 3000};
		long n = 0;

		for (d = was = glide_run(0x62, 0x63, 0x1b3, to[i], 1, &lo, &hi); n < 3000 && d == was; n++) d = glide_run(0x62, 0x63, 0x1b3, to[i], 1, &lo, &hi);
		CHECK(n > 0 && n <= 3 * 1024);
		for (n = 0, want = was; n < 400000; n++) {
			double x = (floor(to[i] + .5) - want) / 10000;

			x = x > 1 ? 1 : x < -1 ? -1 : x;
			want += 1 - pow(4, -x);
			d = glide_run(0x62, 0x63, 0x1b3, to[i], 1, &lo, &hi);
			if (fabs(d - want) > 4 || hi > .7501 || lo < -3.001) break;
		}
		if (n < 400000) printf("to %.1f, after %ld samples: %.2f instead of %.2f, steps %.3f..%.3f\n", to[i], n, d, want, lo, hi);
		CHECK(n == 400000);
		CHECK(d == floor(to[i] + .5));                                       /* whole samples in the end: nothing is lost */
	}
	/* from the shortest to the longest */
	glide_run(0x62, 0x63, 0x1b3, 1, 120000, &lo, &hi);
	CHECK(glide_run(0x62, 0x63, 0x1b3, 1, 9, &lo, &hi) == least);
	/* below it goes on unheard: 0.25 s in the time of 1000 samples, back it takes as long to appear */
	glide_run(0x62, 0x63, 0x1b3, 1000, 120000, &lo, &hi);
	for (i = 0, d = least; d == least && i < 60000; i++) d = glide_run(0x62, 0x63, 0x1b3, 2500, 1, &lo, &hi);
	CHECK(i > 9000 && i < 15000);                                            /* 7200 * ln(1500 / 322) and two blocks */
	CHECK(count < 3900000);                                                  /* the ramp still fits */
	pulsar_delay_free(chip, a.handle);
	CHECK(header_count() == before);
	for (i = 0; i < 300; i++) { sample(); if (dsp_in[0x1b3]) break; }
	CHECK(i == 300);                                                         /* no last sound that repeats for ever */
	count = 0; writel(0, chip->iobase + PULSAR_REG_SAMPLE_COUNT);
	CHECK(!pulsar_delay_alloc(chip, &a));
	glide_run(0x62, 0x63, 0x1b3, 1048575.9, 1200000, &lo, &hi);
	d = glide_run(0x62, 0x63, 0x1b3, 1048575.9, 5000, &lo, &hi);
	CHECK(d == most && lo == 0 && hi == 0);
	CHECK(!pulsar_delay_free(chip, a.handle));
}

/* As many channels as the bridge has. A program may open only the first of them. */
static void wide(void)
{
	enum { N = PULSAR_BRIDGE_CHANNELS };
	struct pulsar_bridge_route r = {.play_channels = N, .cap_channels = N}, small = bridge16();
	struct snd_pcm_substream *play, *cap;
	int err, c, i;

	CHECK(N == 64);
	for (c = 0; c < N; c++) r.play_slot[c] = 0x182 + c;
	r.cap_slot[8] = 0xa8; dsp_out[0xa8] = 108;
	CHECK(!pulsar_pcm_set_bridge(chip, &r) && header_count() == N + 2 && chip->slot_end == 0x182 + N);
	play = open_pcm(chip->bridge_pcm, SNDRV_PCM_STREAM_PLAYBACK, &err); CHECK(!err && play->runtime->hw.channels_min == 16);
	cap = open_pcm(chip->bridge_pcm, SNDRV_PCM_STREAM_CAPTURE, &err); CHECK(!err);
	for (c = 0; c < N; c++) { CHECK(ring(cap, c)[7] == 0); for (i = 0; i < 0x1000; i++) ring(play, c)[i] = (c + 1) << 16 | i; }
	start(play); start(cap); to_wrap(); samples(100);
	for (c = 0; c < N; c++) CHECK(dsp_in[0x182 + c] == (u32)((c + 1) << 16 | 100));
	/* 32 further than another one: neither is taken for the other */
	r.cap_slot[40] = 0xb0; dsp_out[0xb0] = 140; r.cap_slot[N - 1] = 0xb1; dsp_out[0xb1] = 163;
	CHECK(!pulsar_pcm_set_bridge(chip, &r));
	samples(0x1000);
	CHECK(ring(cap, 8)[5] == 108 && ring(cap, 40)[5] == 140 && ring(cap, N - 1)[5] == 163);
	r.cap_slot[40] = 0;
	CHECK(!pulsar_pcm_set_bridge(chip, &r) && ring(cap, 40)[9] == 0 && ring(cap, 8)[9] == 108);
	ring(cap, 40)[9] = 140;                                               /* was on its way */
	samples(2 * 1024 + 1);
	CHECK(ring(cap, 40)[9] == 0 && ring(cap, 8)[9] == 108 && ring(cap, N - 1)[9] == 163);
	close_pcm(play); close_pcm(cap); samples(5000);

	/* the first sixteen: the card reads and writes nothing beyond them */
	only = 16;
	play = open_pcm(chip->bridge_pcm, SNDRV_PCM_STREAM_PLAYBACK, &err); CHECK(!err);
	cap = open_pcm(chip->bridge_pcm, SNDRV_PCM_STREAM_CAPTURE, &err); CHECK(!err);
	for (c = 0; c < N; c++) for (i = 0; i < 0x1000; i++) ring(play, c)[i] = (c + 1) << 16 | i;
	memset(ring(cap, 16), 0x33, (N - 16) * PULSAR_RING_BYTES);
	start(play); start(cap); to_wrap(); samples(0x1000 + 100);
	for (c = 0; c < N; c++) CHECK(dsp_in[0x182 + c] == (c < 16 ? (u32)((c + 1) << 16 | 100) : 0));
	r.cap_slot[41] = 0xb2; dsp_out[0xb2] = 141;                             /* a wire to a channel nobody opened */
	CHECK(!pulsar_pcm_set_bridge(chip, &r)); samples(0x1000);
	r.cap_slot[N - 1] = 0;
	CHECK(!pulsar_pcm_set_bridge(chip, &r)); samples(0x1000);
	CHECK(ring(cap, 8)[5] == 108);
	for (c = 16; c < N; c++) for (i = 0; i < 0x1000; i++) if (ring(cap, c)[i] != 0x33333333) { CHECK(!"written beyond the open channels"); c = N; break; }
	close_pcm(play); close_pcm(cap); samples(5000);
	only = 0;
	CHECK(!pulsar_pcm_set_bridge(chip, &small) && header_count() == 18);
}

int main(void)
{
	struct pulsar_bridge_route r = bridge16(), bad;
	struct snd_pcm_substream *play, *cap, *stereo, *again;
	struct pulsar_delay_alloc d = {.kind = PULSAR_DELAY_4K, .write_slot = 0x60, .ntaps = 1, .delay = {200}};
	int err, c, i;

	setvbuf(stdout, NULL, _IONBF, 0);
	card.pci = &pci; card.card = &snd; card.iobase = low_memory(4 << 20);
	writel(0x8400C300, chip->iobase + PULSAR_SLOT_A(0));
	pulsar_delay_init(chip);

	/* refused */
	CHECK(pulsar_pcm_set_bridge(chip, &r) == -EINVAL);                    /* no route yet */
	CHECK(!pulsar_pcm_set_route(chip, &ROUTE) && header_count() == 2);
	bad = r; bad.play_slot[3] = 0x181; CHECK(pulsar_pcm_set_bridge(chip, &bad) == -EINVAL);   /* the stereo device has it */
	bad = r; bad.play_slot[3] = 0x182; CHECK(pulsar_pcm_set_bridge(chip, &bad) == -EINVAL);   /* twice */
	bad = r; bad.play_slot[3] = 0x1ff; CHECK(pulsar_pcm_set_bridge(chip, &bad) == -EINVAL);   /* no room for the end */
	bad = r; bad.cap_slot[3] = 0x52; CHECK(pulsar_pcm_set_bridge(chip, &bad) == -EINVAL);
	bad = r; bad.cap_slot[3] = bad.cap_slot[9] = 0x70; CHECK(pulsar_pcm_set_bridge(chip, &bad) == -EINVAL);
	bad = r; bad.cap_slot[3] = 0x20; CHECK(pulsar_pcm_set_bridge(chip, &bad) == -EINVAL);
	bad = r; bad.play_channels = PULSAR_BRIDGE_CHANNELS + 1; CHECK(pulsar_pcm_set_bridge(chip, &bad) == -EINVAL);
	CHECK(!chip->bridge_pcm);

	{ struct pulsar_pcm_route nine = ROUTE; nine.play_channels = 9; CHECK(pulsar_pcm_set_route(chip, &nine) == -EINVAL); }
	CHECK(bridge_ok(chip, &r));                                           /* so each was refused for its own fault */

	/* the stereo device plays on while the bridge appears */
	stereo = open_pcm(chip->pcm, SNDRV_PCM_STREAM_PLAYBACK, &err);
	CHECK(!err);
	for (i = 0; i < 0x1000; i++) ring(stereo, 0)[i] = i + 1;
	start(stereo); to_wrap();
	CHECK(dsp_in[0x180] == 1);
	CHECK(!pulsar_pcm_set_bridge(chip, &r) && header_count() == 18 && chip->slot_end == 0x192);
	samples(10);
	CHECK(dsp_in[0x180] == 11 && readl(chip->iobase + PULSAR_SLOT_A(0x192)) == 0);

	/* sixteen channels to the DSPs, all in the same sample */
	play = open_pcm(chip->bridge_pcm, SNDRV_PCM_STREAM_PLAYBACK, &err); CHECK(!err && play->runtime->hw.channels_min == 16);
	cap = open_pcm(chip->bridge_pcm, SNDRV_PCM_STREAM_CAPTURE, &err); CHECK(!err);
	for (c = 0; c < 16; c++) { CHECK(ring(cap, c)[7] == 0); for (i = 0; i < 0x1000; i++) ring(play, c)[i] = (c + 1) << 16 | i; }
	CHECK(pulsar_pcm_set_route(chip, &ROUTE) == -EBUSY);
	bad = r; bad.play_slot[0] = 0x1a0; CHECK(pulsar_pcm_set_bridge(chip, &bad) == -EBUSY);
	start(play); start(cap); samples(5);
	CHECK(dsp_in[0x182] == 0);                                            /* starts at the next wrap */
	to_wrap(); samples(100);
	for (c = 0; c < 16; c++) CHECK(dsp_in[0x182 + c] == (u32)((c + 1) << 16 | 100));
	CHECK(play->pcm->ops[0]->pointer(play) == 101);

	/* from the DSPs, plugged in while it runs */
	dsp_out[0x70] = 70; dsp_out[0x91] = 91;
	r.cap_slot[0] = 0x70; r.cap_slot[15] = 0x91;
	CHECK(!pulsar_pcm_set_bridge(chip, &r));
	samples(0x1000);
	CHECK(ring(cap, 0)[5] == 70 && ring(cap, 15)[2000] == 91 && ring(cap, 1)[2000] == 0);
	/* swapped: nothing gets lost or mixed */
	r.cap_slot[0] = 0x91; r.cap_slot[15] = 0x70;
	CHECK(!pulsar_pcm_set_bridge(chip, &r));
	samples(0x1000);
	for (i = 0; i < 0x1000; i++) if (ring(cap, 0)[i] != 91 || ring(cap, 15)[i] != 70) break;
	CHECK(i == 0x1000);
	/* unplugged: silent, not the last ring again */
	r.cap_slot[0] = 0;
	CHECK(!pulsar_pcm_set_bridge(chip, &r) && ring(cap, 0)[9] == 0);
	ring(cap, 0)[9] = 91;                                                 /* was on its way */
	samples(2 * 1024 + 1);
	CHECK(ring(cap, 0)[9] == 0 && ring(cap, 15)[9] == 70);

	/* a delay line takes other slots, the bridge keeps its own when it goes */
	CHECK(!pulsar_delay_alloc(chip, &d) && d.tap_slot[0] == 0x192 && header_count() == 19);
	CHECK(!pulsar_delay_free(chip, d.handle) && header_count() == 18);
	samples(3);
	CHECK(dsp_in[0x191] >> 16 == 16);

	/* recording: the card writes what a DSP sends into a ring, sample by sample, without gaps */
	{
		static u32 got[0x8000];
		struct pulsar_delay_alloc a = {.kind = PULSAR_DELAY_RECORD, .write_slot = 0x61};
		struct pulsar_delay_read q = {0};
		u32 last, wrong = 0, seen = 0;

		a.ntaps = 1; CHECK(pulsar_delay_alloc(chip, &a) == -EINVAL);          /* it plays nothing back */
		a.ntaps = 0; a.write_slot = 0x70; CHECK(pulsar_delay_alloc(chip, &a) == -EBUSY);   /* the bridge has it */
		a.write_slot = 0x61;
		CHECK(!pulsar_delay_alloc(chip, &a) && a.handle && header_count() == 18);
		d.write_slot = 0x61; CHECK(pulsar_delay_alloc(chip, &d) == -EBUSY); d.write_slot = 0x60;
		CHECK(!pulsar_delay_read(chip, &q) && !(q.end & 63));                 /* only the position */
		last = q.end;
		for (i = 0; i < 300; i++) {                                          /* four times round, in uneven steps */
			for (c = 0; c < 100 + 7 * (i % 90); c++) { dsp_out[0x61] = count * 3; sample(); }
			q = (struct pulsar_delay_read){0};
			CHECK(!pulsar_delay_read(chip, &q));
			CHECK(((count - q.end) & 0x7fff) >= 64 && ((count - q.end) & 0x7fff) < 192);
			q.handle = a.handle; q.start = last; q.count = (q.end - last) & 0x7fff; q.data = (uintptr_t)got;
			CHECK(!pulsar_delay_read(chip, &q));
			for (c = 0; c < (int)q.count; c++) {
				u32 age = (count - (last + c)) & 0x7fff;             /* written `age` samples ago */
				if (++seen > 200 && got[c] != (count - age) * 3) wrong++;
			}
			last = (last + q.count) & 0x7fff;
		}
		CHECK(!wrong && seen > 0x18000);
		q.count = PULSAR_RECORD_MAX + 1; CHECK(pulsar_delay_read(chip, &q) == -EINVAL);   /* would run into what is written */
		q.count = 10; q.data = 0; CHECK(pulsar_delay_read(chip, &q) == -EFAULT);
		q.data = (uintptr_t)got; q.start = 0x8000; CHECK(pulsar_delay_read(chip, &q) == -EINVAL);
		q.start = 0; q.handle = 999; CHECK(pulsar_delay_read(chip, &q) == -ENOENT);
		CHECK(!pulsar_delay_alloc(chip, &d));
		q.handle = d.handle; CHECK(pulsar_delay_read(chip, &q) == -EINVAL);      /* another ring size */
		CHECK(!pulsar_delay_free(chip, d.handle));
		{ struct pulsar_bridge_route t = r; t.cap_slot[1] = 0x61; CHECK(pulsar_pcm_set_bridge(chip, &t) == -EBUSY); }
		CHECK(!pulsar_delay_free(chip, a.handle) && header_count() == 18);
		samples(500); CHECK(dsp_in[0x191] >> 16 == 16);                       /* the bridge plays on */
	}

	/* stop: 0 V at every DSP input, at once and for good */
	snd_pcm_stop(play, SNDRV_PCM_STATE_SETUP);
	samples(1);
	for (c = 0; c < 16; c++) CHECK(dsp_in[0x182 + c] == 0);
	writel(5, chip->iobase + PULSAR_SLOT_WIN(0x182));                     /* was on its way */
	samples(2 * 1024 + 128);
	for (i = 0; i < 128; i++) { sample(); if (dsp_in[0x182]) break; }
	CHECK(i == 128 && dsp_in[0x180] != 0);                                /* the stereo device plays on */
	play->pcm->ops[0]->prepare(play); start(play); to_wrap(); samples(2 * 1024 + 9);
	CHECK(dsp_in[0x183] >> 16 == 2);                                      /* started again: not cleared under way */

	/* the program with the DSP graph ends while Rack is still open, and starts again */
	pulsar_pcm_end_bridge(chip);
	CHECK(play->state == SNDRV_PCM_STATE_XRUN && cap->state == SNDRV_PCM_STATE_XRUN);
	samples(1); CHECK(dsp_in[0x182] == 0 && dsp_in[0x180] != 0);
	open_pcm(chip->bridge_pcm, SNDRV_PCM_STREAM_PLAYBACK, &err); CHECK(err == -ENODEV);
	close_pcm(stereo);
	CHECK(!pulsar_pcm_set_route(chip, &ROUTE));
	r = bridge16();
	CHECK(pulsar_pcm_set_bridge(chip, &r) == -EBUSY);                     /* until the old streams are closed */
	close_pcm(play); close_pcm(cap);
	samples(5000);
	CHECK(!pulsar_pcm_set_bridge(chip, &r));
	again = open_pcm(chip->bridge_pcm, SNDRV_PCM_STREAM_PLAYBACK, &err); CHECK(!err);
	ring(again, 4)[0] = 44; start(again); to_wrap(); CHECK(dsp_in[0x186] == 44);
	/* killed: closed without a word */
	close_pcm(again); samples(3000);
	for (i = 0; i < 128; i++) { sample(); if (dsp_in[0x186]) break; }
	CHECK(i == 128);

	wide();
	glide();
	CHECK(!beyond);
	pulsar_pcm_quiesce(chip);
	printf("%s\n", failures ? "FAILED" : "driver bridge: ok");
	return failures > 0;
}
