---
layout: post
title:  "nfsd was accidentally quadratic from v5.2 to v7.4"
date:   2026-12-28 12:00:00 +0200
description: "A hardcoded 8 in clientstr_hashval() put every Linux NFSv4 client in the same nfsd hash bucket"
---

Analyzing a recent NFS server bugfix
([`e42cda387845`](https://github.com/torvalds/linux/commit/e42cda387845))
revealed that it fixes more than the out-of-bounds read in its commit message.
The same one-line change also untangles a hash table that had all Linux clients
in one bucket.

**TLDR:** the Linux NFS server was accidentally quadratic in the number of
Linux NFSv4 clients in kernels v5.2-v7.4. A hash function looked only at the
first 8 bytes of the client name. For Linux clients that is always `Linux NF`,
so they all landed in the same bucket. It is mostly theoretical, unless you have
a massive number of clients. The fix is already in mainline, heading for the
v7.5 release.

## The bug

[`fs/nfsd/nfs4state.c`](https://github.com/torvalds/linux/blob/v7.4/fs/nfsd/nfs4state.c#L1650-L1653)
in Linux 7.4:

```c
static unsigned int clientstr_hashval(struct xdr_netobj name)
{
	return opaque_hashval(name.data, 8) & CLIENT_HASH_MASK;
}
```

The Linux client sends names like these:

```
Linux NFSv4.0 <hostname>/<server address>
Linux NFSv4.2 <hostname>
Linux NFSv4.2 <uniquifier>/<hostname>
```

Everything that tells the clients apart comes after the first 8 bytes. So out
of 16 buckets, every Linux client gets bucket 12:

![A row of 16 buckets holding 1,000 Linux clients. Only the first 8 bytes of the name are hashed, so bucket 12 holds all 1,000 and the other 15 are empty.]({{ '/assets/nfsd-reclaim-buckets.svg' | relative_url }})

## When it hurts

The table, `reclaim_str_hashtbl`, holds the clients that nfsd knew before a
restart. Only they may reclaim their open files and locks during the *grace
period* that follows. With the `nfsdcld` daemon, which stores the names on
disk, nfsd scans the one big bucket:

| When | Since | Total work |
| ---- | ----- | ---------- |
| N clients finish reclaiming (`RECLAIM_COMPLETE`, NFSv4.1+) | v5.2 | O(N²) |
| N clients reclaim F open files each | v5.2 | O(F·N²) |
| nfsd loads N names at startup | v7.3 | O(N²) |

## How the 8 got there

1. **v2.6.13 (2005)**: the table is keyed by the MD5 of the client name, in
   hex. Any 8 characters of an MD5 are as good as random, so hashing 8 bytes is
   fine ([`a55370a3c010`](https://github.com/torvalds/linux/commit/a55370a3c010)).
2. **v5.2 (2019)**: for `nfsdcld`, the key becomes the raw client name. The 8
   stays, and the table is now one long list
   ([`6b1891052a3f`](https://github.com/torvalds/linux/commit/6b1891052a3f)).
3. **v7.3 (2026)**: a bug fix adds a duplicate check before each insert, so
   loading the table becomes quadratic too
   ([`9b57793863f6`](https://github.com/torvalds/linux/commit/9b57793863f6)).

## Does it matter?

Mostly not. The problem is largely theoretical unless you have a massive number
of NFS clients. Loading N names takes N(N-1)/2 comparisons: about 500 thousand
for 1,000 clients, which is nothing, but 5 billion for 100,000 clients.

## Too short is also a bug

A client name can be shorter than 8 bytes. The hash then reads past the end of
the name. That is how the bug was found: KASAN, the kernel's memory error
detector, reported a slab-out-of-bounds read.

The extra bytes can be leftovers from an earlier allocation, so the same name
can hash to different buckets, and nfsd may fail to find a client it knows.
Kernels that zero memory on allocation (`init_on_alloc`) avoid the wrong
bucket, but not the out-of-bounds read. Linux clients are not affected, as their
names are always longer.

## The fix

[`e42cda387845`](https://github.com/torvalds/linux/commit/e42cda387845) by
Boyan Liu:

```diff
-	return opaque_hashval(name.data, 8) & CLIENT_HASH_MASK;
+	return opaque_hashval(name.data, name.len) & CLIENT_HASH_MASK;
```

The fix spreads clients over all 16 buckets, but the table never grows, so
doubling the clients still quadruples the work.

## Takeaways

‣ **One bad bucket can hide for years**: Linux clients still got the right
answers, only slower. It took a memory error, not a slow server, to get the
line fixed.

‣ To support my work and to motivate me:
<script type="text/javascript" src="https://cdnjs.buymeacoffee.com/1.0.0/button.prod.min.js" data-name="bmc-button" data-slug="trantala" data-color="#FFDD00" data-emoji="☕"  data-font="Cookie" data-text="Buy me a coffee" data-outline-color="#000000" data-font-color="#000000" data-coffee-color="#ffffff" ></script>
