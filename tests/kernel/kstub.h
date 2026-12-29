/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Just enough of the kernel to run pulsar_pcm.c and pulsar_delay.c as a program, with memory for a card. */
#ifndef KSTUB_H
#define KSTUB_H
#include <errno.h>
#include <linux/ioctl.h>
#include <linux/types.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>

typedef uint8_t u8; typedef uint16_t u16; typedef uint32_t u32; typedef int32_t s32; typedef int64_t s64; typedef uint64_t u64;
typedef u64 dma_addr_t; typedef u64 resource_size_t; typedef unsigned long snd_pcm_uframes_t;
#define __iomem
#define __user
#define KBUILD_MODNAME "test"
#define BIT(n) (1u << (n))
#define spin_lock_irq(l) spin_lock(l)
#define spin_unlock_irq(l) spin_unlock(l)
#define BIT_ULL(n) (1ull << (n))
#define GFP_KERNEL 0
#define S32_MIN INT32_MIN
#define U32_MAX UINT32_MAX
#define S32_MAX INT32_MAX
#define min(a, b) ((a) < (b) ? (a) : (b))
#define max(a, b) ((a) > (b) ? (a) : (b))
#define max_t(t, a, b) max((t)(a), (t)(b))
#define min_t(t, a, b) min((t)(a), (t)(b))
#define clamp_t(t, v, lo, hi) min_t(t, max_t(t, v, lo), hi)
#define lower_32_bits(x) ((u32)(x))
#define upper_32_bits(x) ((u32)((u64)(x) >> 32))
#define READ_ONCE(x) (x)
#define WRITE_ONCE(x, v) ((x) = (v))

/* locks: the tests are one thread, taking one twice is a deadlock */
typedef struct { int held; } spinlock_t;
struct mutex { int held; };
typedef struct { int v; } atomic_t;
#define TAKE(l) do { if ((l)->held++) { printf("deadlock %s:%d\n", __FILE__, __LINE__); abort(); } } while (0)
#define GIVE(l) do { if (--(l)->held) { printf("not locked %s:%d\n", __FILE__, __LINE__); abort(); } } while (0)
#define spin_lock(l) TAKE(l)
#define spin_unlock(l) GIVE(l)
#define spin_lock_irqsave(l, f) do { (void)(f); TAKE(l); } while (0)
#define spin_unlock_irqrestore(l, f) GIVE(l)
#define mutex_init(m) ((m)->held = 0)
#define mutex_lock(m) TAKE(m)
#define mutex_unlock(m) GIVE(m)

struct list_head { struct list_head *next, *prev; };
#define INIT_LIST_HEAD(h) ((h)->next = (h)->prev = (h))
#define list_empty(h) ((h)->next == (h))
#define list_entry(p, t, m) ((t *)((char *)(p) - offsetof(t, m)))
#define list_first_entry(h, t, m) list_entry((h)->next, t, m)
#define list_for_each_entry(p, h, m) for (p = list_entry((h)->next, __typeof__(*p), m); &p->m != (h); p = list_entry(p->m.next, __typeof__(*p), m))
static inline void list_add_tail(struct list_head *n, struct list_head *h) { n->prev = h->prev; n->next = h; h->prev->next = n; h->prev = n; }
static inline void list_del(struct list_head *n) { n->prev->next = n->next; n->next->prev = n->prev; }

static inline u32 readl(const void *p) { return *(const volatile u32 *)p; }
static inline void writel(u32 v, void *p) { *(volatile u32 *)p = v; }
#define memset_io memset
#define u64_to_user_ptr(x) ((void *)(uintptr_t)(x))
static inline unsigned long copy_to_user(void *to, const void *from, unsigned long n) { if (!to) return n; memcpy(to, from, n); return 0; }
static char *low_start; static size_t low_size[1024];           /* bytes asked for, for every 128 KB */
static inline void *low_memory(size_t n)      /* below 2 GB and aligned to 128 KB, as the card needs */
{
	static char *pool, *at;
	if (!pool) {
		pool = mmap(NULL, 64 << 20, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS | MAP_32BIT, -1, 0);
		if (pool == MAP_FAILED) abort();
		at = low_start = (char *)(((uintptr_t)pool + 0x1ffff) & ~(uintptr_t)0x1ffff);
	}
	low_size[(at - low_start) >> 17] = n;
	at += (n + 0x1ffff) & ~(size_t)0x1ffff;
	return at - ((n + 0x1ffff) & ~(size_t)0x1ffff);
}
static inline int low_mapped(uintptr_t a)     /* does the byte belong to an allocation, may the card touch it? */
{
	size_t k = (a - (uintptr_t)low_start) >> 17, first = k;

	while (first && !low_size[first]) first--;
	return a - (uintptr_t)low_start - (first << 17) < low_size[first];
}
struct device { int x; };
static inline void *dma_alloc_coherent(struct device *d, size_t n, dma_addr_t *a, int f) { void *p = low_memory(n); (void)d; (void)f; memset(p, 0, n); *a = (uintptr_t)p; return p; }
#define dma_free_coherent(d, n, p, a) ((void)(d), (void)(p))
#define kzalloc(n, f) calloc(1, n)
#define kfree free
#define vzalloc(n) calloc(1, n)
#define vfree free
static void (*stub_sleep)(int ms);                /* a test may let the card run meanwhile */
#define msleep(n) do { if (stub_sleep) stub_sleep(n); } while (0)
#define synchronize_irq(n) ((void)(n))
#define dev_err(d, ...) ((void)(d), printf(__VA_ARGS__))
struct pci_dev { struct device dev; };

struct kobject { int x; };
#define KOBJ_CHANGE 0
#define kobject_uevent(k, e) ((void)(k))
struct snd_card { struct { struct kobject kobj; } card_dev; struct device *dev; };
struct snd_hwdep;
#define snd_card_register(c) ((void)(c), 0)
#define strscpy(d, s, n) snprintf(d, n, "%s", s)

enum { SNDRV_PCM_STREAM_PLAYBACK, SNDRV_PCM_STREAM_CAPTURE };
enum { SNDRV_PCM_TRIGGER_STOP, SNDRV_PCM_TRIGGER_START };
enum { SNDRV_PCM_STATE_SETUP, SNDRV_PCM_STATE_RUNNING, SNDRV_PCM_STATE_XRUN };
enum { SNDRV_PCM_HW_PARAM_BUFFER_SIZE, SNDRV_PCM_HW_PARAM_PERIOD_SIZE, SNDRV_DMA_TYPE_DEV };
#define SNDRV_PCM_INFO_MMAP 0
#define SNDRV_PCM_INFO_MMAP_VALID 0
#define SNDRV_PCM_INFO_NONINTERLEAVED 0
#define SNDRV_PCM_INFO_BLOCK_TRANSFER 0
#define SNDRV_PCM_FMTBIT_S32_LE 0
#define SNDRV_PCM_RATE_KNOT 0
struct snd_pcm_hardware { unsigned info, formats, rates, rate_min, rate_max, channels_min, channels_max, buffer_bytes_max, period_bytes_min, period_bytes_max, periods_min, periods_max; };
struct snd_pcm_runtime { struct snd_pcm_hardware hw; dma_addr_t dma_addr; unsigned char *dma_area; };
struct snd_pcm_hw_params { unsigned channels; };
#define params_channels(p) ((p)->channels)
struct snd_pcm_substream;
struct snd_pcm_ops {
	int (*open)(struct snd_pcm_substream *); int (*close)(struct snd_pcm_substream *);
	int (*hw_params)(struct snd_pcm_substream *, struct snd_pcm_hw_params *); int (*hw_free)(struct snd_pcm_substream *);
	int (*prepare)(struct snd_pcm_substream *); int (*trigger)(struct snd_pcm_substream *, int);
	snd_pcm_uframes_t (*pointer)(struct snd_pcm_substream *);
};
struct snd_pcm { struct snd_card *card; unsigned int device; void *private_data; char name[80]; const struct snd_pcm_ops *ops[2]; size_t bytes; };
struct snd_pcm_substream { struct snd_pcm *pcm; int stream; struct snd_pcm_runtime *runtime; int state, elapsed, lock; };
#define snd_pcm_substream_chip(s) ((s)->pcm->private_data)
#define snd_pcm_hw_constraint_single(r, p, v) ((void)(r), 0)
static inline int snd_pcm_new(struct snd_card *c, const char *id, int dev, int p, int cap, struct snd_pcm **r)
{ (void)id; (void)p; (void)cap; *r = calloc(1, sizeof(**r)); (*r)->card = c; (*r)->device = dev; return 0; }
static inline void snd_pcm_set_ops(struct snd_pcm *p, int s, const struct snd_pcm_ops *o) { p->ops[s] = o; }
#define snd_pcm_set_managed_buffer_all(p, t, d, n, m) ((p)->bytes = (n))
#define snd_pcm_period_elapsed(s) ((s)->elapsed++)
#define snd_pcm_stream_lock_irqsave(s, f) do { (void)(f); (s)->lock++; } while (0)
#define snd_pcm_stream_unlock_irqrestore(s, f) ((s)->lock--)
#define snd_pcm_running(s) ((s)->state == SNDRV_PCM_STATE_RUNNING)
static inline void snd_pcm_stop(struct snd_pcm_substream *s, int state) { s->pcm->ops[s->stream]->trigger(s, SNDRV_PCM_TRIGGER_STOP); s->state = state; }
#endif
