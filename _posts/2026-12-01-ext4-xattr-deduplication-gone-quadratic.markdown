---
layout: post
title:  "ext4 xattr deduplication gone quadratic"
date:   2026-12-01 12:00:00 +0200
description: "Investigating ext4 extended attribute deduplication, mbcache overhead, and pathological O(N^2) scaling"
---

**TLDR:** identical ext4 xattrs stored in separate blocks all have the same
hash, so they pile into one bucket of the in-memory `mbcache`. Even a
read-only `getfattr -R -d` then scans that bucket on every insert: quadratic
while the bucket fills, then linear but slow once reclaim caps it near 16,384
entries.

## Filesystem Extended Attributes

Quick background: [Filesystem extended attributes (xattrs)](https://man7.org/linux/man-pages/man7/xattr.7.html)
are name-value pairs attached to files and directories. They can store SELinux labels, access
control lists (ACLs), and application metadata. Example:

```
$ getfattr -d -m - /var/log/journal/*/system.journal
security.selinux="system_u:object_r:var_log_t:s0"
system.posix_acl_access=0sAgAAAAE...
user.crtime_usec=0sb/bP/5bUBQA=
```

[Ext4](https://www.kernel.org/doc/html/latest/filesystems/ext4/attributes.html)
keeps xattrs inside the inode when they fit. The rest go to one external block
per inode, pointed to by `i_file_acl`. 128-byte inodes have no inline space at
all. Files with identical external xattrs can share one block, which saves
space and cache.

![Two 256-byte inodes each keep their own xattrs in the in-inode area after offset 160, while i_file_acl at offset 0x68 in both points to the same external xattr block with h_refcount = 2. A 128-byte inode has no in-inode xattr space.]({{ '/assets/ext4-xattr-storage.svg' | relative_url }})

## How ext4 xattr deduplication works (`mbcache`)

Ext4 deduplicates external xattr blocks with `mbcache`: a small in-memory hash
table, one per mounted filesystem, that maps a hash of a block's contents to
the block's number. A filesystem mounted with `nombcache` has no cache, and a
pathological cache on one filesystem does not slow down xattr access on the
others.

### Sharing a block on write

Every external xattr block header stores a 32-bit `h_hash` of its contents,
so identical blocks always have the same hash. When ext4 writes an inode's
external xattrs (`ext4_xattr_block_set()`), it:

1. Looks up `h_hash` in `mbcache`, skipping entries no longer marked
   reusable.
2. Reads each candidate block and compares its contents, because different
   contents can share a hash.
3. On a match, increments the shared block's `h_refcount` and points the
   inode's `i_file_acl` at it.
4. Otherwise, writes its own block and inserts it into `mbcache`.

A shared block can have at most **1,024** references
(`EXT4_XATTR_REFCOUNT_MAX`). Then its cache entry stops being reusable, and
the next inode with identical xattrs gets a new block.

Reads populate the cache too: every external block that ext4 reads xattrs from
is inserted, so that a later write can share it. This matters for the
pathological case below.

### Cache size and reclaim

Ext4's cache has **1,024** hash buckets and a soft limit of
**`c_max_entries = 16,384`** entries, both fixed at compile time and the same
for every mount. At that limit, each insertion schedules background reclaim
of up to 1,024 entries. At twice the limit, it also reclaims up to 64 entries
synchronously. Memory pressure can trigger reclaim at any time.

### Data structures

The cache is defined in `fs/mbcache.c` and `include/linux/mbcache.h` (Linux
7.4, comments trimmed):

```c
struct mb_cache {
	struct hlist_bl_head	*c_hash;	/* hash table of entries */
	int			c_bucket_bits;	/* log2 of hash table size */
	unsigned long		c_max_entries;
	spinlock_t		c_list_lock;	/* protects c_list, c_entry_count */
	struct list_head	c_list;
	unsigned long		c_entry_count;
	struct shrinker		*c_shrink;
	struct work_struct	c_shrink_work;
};

struct mb_cache_entry {
	struct list_head	e_list;		/* in cache->c_list */
	struct hlist_bl_node	e_hash_list;	/* in a c_hash bucket */
	atomic_t		e_refcnt;
	u32			e_key;		/* ext4: block's h_hash */
	unsigned long		e_flags;	/* MBE_REFERENCED_B, MBE_REUSABLE_B */
	u64			e_value;	/* ext4: block number */
};
```

Each bucket is a `struct hlist_bl_head`: a singly linked list head whose
`first` pointer also carries the bucket's bit spinlock in bit 0. Nodes keep
`pprev`, the address of the pointer that points to them, so an entry can unlink itself without walking the chain:

```c
struct hlist_bl_head {
	struct hlist_bl_node *first;
};

struct hlist_bl_node {
	struct hlist_bl_node *next, **pprev;
};
```

Every entry is on two lists at once. `e_hash_list` links it into the chain
of its bucket, which lookups and duplicate checks walk. `e_list` links it
into the cache-wide `c_list`, in insertion order, which reclaim scans from
the front:

![struct mb_cache points to 1,024 hlist_bl buckets. Bucket H chains separate blocks 501 and 500, which share hash H, through e_hash_list, with next pointers forward and pprev pointers back. All entries are also linked through e_list into the cache-wide c_list in insertion order, which reclaim scans from the front.]({{ '/assets/ext4-mbcache-hlist.svg' | relative_url }})

### History

`mbcache` itself is generic (`fs/mbcache.c`), but only ext2 and ext4 use it,
and ext3 filesystems are handled by the ext4 driver. ext2 uses the same
design, without a `nombcache` option.

Sharing of xattr blocks goes back to ext2/ext3 and the original `mbcache`. In
**v4.6**, `mbcache` was reimplemented
([`f9a61eb4e247`](https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/commit/?id=f9a61eb4e247))
and ext4 converted to the new version
([`82939d7999df`](https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/commit/?id=82939d7999df)).

**v4.13** added a second cache for large xattr values (up to 64 KiB) stored in
their own inodes
([`dec214d00e0d`](https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/commit/?id=dec214d00e0d)).
It needs the `ea_inode` filesystem feature, which is off by default.

**v7.3** fixed an endless loop in the block sharing code
([`54b6bd40898d`](https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/commit/?id=54b6bd40898de7906acb2bccc9a96d1b8e6b4323),
CVE-2026-80808). If a block already had 1,024 references but its cache entry was
still marked reusable, which a corrupted filesystem can cause, a write kept
picking the same entry forever. The fix was also backported to stable kernels,
including v7.2.1, v7.1.11, v6.18.47, and v6.12.106.

## Pathological Case: Unshared Identical Blocks

Deduplication turns pathological when identical xattr blocks are *not*
shared. Identical blocks have the same `h_hash`, which is their `mbcache` key,
so all of them land in the **same** bucket. Unshared identical blocks appear
when:
- The filesystem was populated while mounted with `nombcache` (which is how
  the benchmark below creates separate blocks).
- Files were written on a pre-v4.13 kernel. After updating a block in place,
  ext4 reinserted it into `mbcache` before looking for an identical block, so
  the lookup found the block itself
  ([fix](https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/commit/?id=ec00022030da5761518476096626338bd67df57a)).
  This bug, back in 2017, is where this post started; see the
  [LKML discussion](https://lore.kernel.org/lkml/f3db4b3f-9cb6-c96c-8d31-f2a5f8b4082c@nokia.com/).
- Best-effort deduplication missed: a write can only reuse an on-disk block
  that is currently indexed in `mbcache`. The index lives in memory, starts
  empty on every mount, and loses entries to reclaim.

Rarer causes pile blocks into one bucket even when their contents differ:
32-bit `h_hash` collisions, and blocks with `h_hash == 0`, which ext4 never
shares but still inserts into `mbcache` under key 0.

What makes this surprising is that even a **read-only** dump such as
`getfattr -R -d` fills `mbcache`, because every block it reads is inserted.
Before inserting, `mb_cache_entry_create()` scans the whole bucket for a
duplicate entry. Inserting N different blocks with the same hash therefore
takes O(N²) comparisons while the bucket fills. Once reclaim caps the bucket
near 16,384 entries, each further insert scans about that many, so the work
grows linearly, with a large constant.

The diagram below compares how three layouts fill the 1,024 buckets:

![Whole mb_cache c_hash bucket distribution across shared, distinct, and colliding xattr blocks]({{ '/assets/ext4-mbcache-data-structure.svg' | relative_url }})

Each insert pays for the length of its bucket's chain, so the same 16,000
blocks cost about 1,024 times as many comparisons when they share one bucket:

![Two panels. Regular: 16,000 unique blocks spread over 1,024 buckets; an insert scans about 8 entries on average, about 125 thousand comparisons in total. Pathological: 16,000 separate blocks with hash H share one bucket; inserting block 16499 scans all 15,999 earlier entries, about 8,000 per insert on average and 128 million in total.]({{ '/assets/ext4-mbcache-insert-cost.svg' | relative_url }})

### Benchmark: when deduplication works, and when it doesn't

The benchmark ran on an AMD Ryzen laptop with the Ubuntu 7.0 kernel, using
tmpfs-backed ext4 images. Each number is the best of three `getfattr -R -d`
runs.

![Best-of-three ext4 xattr dump times on Linux 7.0. A dashed line at 16,384 files separates the quadratic phase, while the bucket fills, from the linear phase, once reclaim caps it. At 64,000 files, the dump took about 385 ms when deduplication worked, about 4,197 ms when it failed, and about 736 ms when it failed but the filesystem was mounted with nombcache.]({{ '/assets/ext4-mbcache-scaling.svg' | relative_url }})

| Files | Deduplication working (ms) | Deduplication failed (ms) | `nombcache` (ms) |
| ----: | -------------------------: | ------------------------: | ---------------: |
| 1,000 | 12.713 | 18.520 | 15.640 |
| 2,000 | 14.651 | 32.978 | 26.581 |
| 4,000 | 28.747 | 88.746 | 61.717 |
| 8,000 | 50.581 | 169.937 | 91.962 |
| 16,000 | 97.523 | 526.533 | 192.033 |
| 32,000 | 199.558 | 1682.407 | 362.669 |
| 64,000 | 384.801 | 4197.386 | 736.349 |

At 64,000 files, the dump took about 385 ms when deduplication worked and
4.20 s when it failed, about 10.9 times as long. Not all of that is `mbcache`:
the failed case also reads one xattr block per file (64,000 blocks versus
63). The last column separates the two. It dumps the same separate blocks
with `mbcache` turned off (`nombcache`), which took 736 ms at 64,000 files.
The remaining 3.46 s, over 80% of the total, is the cost of enabling
`mbcache`.

That part has two phases, split by the dashed line in the chart. Up to
16,384 files, every file adds an entry to the one bucket, so the scan work
grows quadratically. After that, reclaim caps the cache, and with it the
single bucket, near 16,384 entries. Each further insert scans about 16k
entries, so the work grows linearly. From 16,000 to 32,000 files, across the
boundary, the time with failed deduplication grew 3.20x. From 32,000 to
64,000 it grew 2.49x, while the other two columns roughly doubled.

A traced dump at 64,000 files confirms the cap. With `mbcache` enabled, both
cases started with an empty cache and made 256,000 insertion attempts, and the
trace sampled the cache occupancy before each one. There are four attempts per file, because
`getfattr` calls `listxattr()` and `getxattr()` twice each (once for the
size, once for the data). Only the first attempt per block inserts an entry;
the rest find it and return early.

| Case | Peak sampled entries | Reclaim calls | Entries evicted |
| ---- | -------------------: | ------------: | --------------: |
| Deduplication working | 63 | 0 | 0 |
| Deduplication failed | 16,384 | 47 | 48,128 |
| `nombcache` | – | – | – |

With working deduplication, the 63 entries are the minimum number of shared
blocks for 64,000 files at 1,024 references per block. With failed
deduplication, all 47 reclaim calls ran in the background and evicted 1,024
entries each: 46 started at 16,384 entries and one at 15,361. The cache
stayed near the 16,384-entry soft limit for the rest of the run. With
`nombcache` there is no cache, so nothing is inserted, sampled, or reclaimed.

Summing bucket lengths over all insertions predicts that the number of
comparisons grows 3.0x from 16,000 to 32,000 files and 2.33x from 32,000 to
64,000. With the `nombcache` times subtracted, the time grew 3.95x and 2.62x,
faster than that model. The subtraction covers everything `mbcache` costs,
including allocation, locking, and reclaim, so it does not isolate the cost
of a comparison. One possible explanation is that comparisons get slower as
the chain outgrows the CPU caches.

#### Rerunning the benchmark

To measure the same comparison on your kernel, download
[ext4-xattr-benchmark.py]({{ '/assets/ext4-xattr-benchmark.py' | relative_url }})
and [ext4-xattr-reclaim.bt]({{ '/assets/ext4-xattr-reclaim.bt' | relative_url }}).
The script requires Linux 6.4 or later (for tmpfs `noswap`), Python, e2fsprogs, and `getfattr`.
`--trace` also needs `bpftrace` and kernel BTF. `--fix` then repairs the
separate-block image as described in the takeaways below, and adds the fix
pass time, the resulting number of xattr blocks, and the new dump time.

```bash
sudo unshare --mount --propagation private -- ./ext4-xattr-benchmark.py --trace
```

## The `nombcache` mount option

Since v4.13
([`cdb7ee4c6327`](https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/commit/?id=cdb7ee4c6327)),
mounting with `nombcache` turns `mbcache` off. Ext4 then stops sharing new
xattr blocks, and reads no longer fill the cache, so the bucket scans above
disappear too: the benchmark's `nombcache` control reads the same separate
blocks without them. The [`ext4(5)` man
page](https://man7.org/linux/man-pages/man5/ext4.5.html) recommends it where
xattrs are rarely shared:

```
nombcache
    This option disables use of mbcache for extended attribute
    deduplication. On systems where extended attributes are
    rarely or never shared between files, use of mbcache for
    deduplication adds unnecessary computational overhead.
```

It can only be set at mount time; ext4 rejects changing it on remount.

## Spotting it with bpftrace

To see whether many distinct xattr blocks pile up under the same hash, count
successful `mbcache` insertions per cache and key while running
`getfattr -R -d` in another terminal:

```bash
sudo bpftrace -e '
kprobe:mb_cache_entry_create {
  @cache[tid] = (struct mb_cache *)arg0;
  @key[tid] = (uint32)arg2;
}
kretprobe:mb_cache_entry_create {
  if (retval == 0) { @inserted[@cache[tid], @key[tid]] = count(); }
  delete(@cache[tid]);
  delete(@key[tid]);
}
END { clear(@cache); clear(@key); }'
```

bpftrace prints the map sorted by count, so the largest counts come last. The
counts are cumulative: a block that is evicted and read again counts twice.
Tens of insertions under one key can be normal, because a shared block holds
at most 1,024 references. Thousands under one key are a strong clue, but the
scans only get slow when many of those entries are in the bucket at the same
time.

## Takeaways

‣ **Deduplication is best-effort**: shared blocks and their reference counts
live on disk and survive remounts, but `mbcache`, the index used to find
them, lives only in memory. It starts empty on every mount, fills as ext4
reads and writes xattr blocks, and reclaim trims it back to about 16,384
entries. A write can only share an identical block that is currently in the
index, so identical xattrs do not guarantee shared blocks.

‣ **Unshared duplicates make even reads slow**: `getfattr`, backup tools, and
anything else that lists xattrs insert every external block they read into
`mbcache`, and identical blocks that were not shared all land in one bucket.

‣ **Fixing a mounted filesystem**: rewriting an xattr with its current value
does nothing, because ext4 skips unchanged values. Adding and then removing a
temporary xattr does work. Each step rewrites the file's block in place, and
after the removal ext4 looks the restored contents up in `mbcache` and
switches the file to an identical shared block. On the benchmark's
64,000-file image, one pass took 0.9 s and restored full sharing (63 blocks),
and the next dump took 392 ms instead of 4.24 s. The temporary value must be
too big to fit inside the inode, so that it lands in the external block, and
the filesystem must not be mounted with `nombcache`:

```bash
find /mnt/data -type f -exec sh -c '
  for f; do
    setfattr -n user.tmp -v "$(printf %0512d 0)" "$f" &&
    setfattr -x user.tmp "$f"
  done' sh {} +
```

‣ **How to check your own filesystem**: Compare `File ACL:` block numbers
across files with identical xattrs to see whether blocks are shared, e.g.
`sudo debugfs -R 'stat /data/a' /dev/nvme0n1p2`. The path is relative to the
filesystem's root, not where it is mounted. debugfs opens the device read-only
by default, so this is safe on a mounted filesystem. To watch the cache
itself, use the bpftrace probe above.

‣ To support my work and to motivate me:
<script type="text/javascript" src="https://cdnjs.buymeacoffee.com/1.0.0/button.prod.min.js" data-name="bmc-button" data-slug="trantala" data-color="#FFDD00" data-emoji="☕"  data-font="Cookie" data-text="Buy me a coffee" data-outline-color="#000000" data-font-color="#000000" data-coffee-color="#ffffff" ></script>
