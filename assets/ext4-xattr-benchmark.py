#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Tommi Rantala <tt.rantala@gmail.com>

"""Measure ext4 xattr dumps from two on-disk layouts backed by RAM."""

import argparse
import csv
import os
import platform
import re
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

FILE_COUNTS = (1000, 2000, 4000, 8000, 16000, 32000, 64000)
BLOCK_BYTES = 4096
INODE_BYTES = 128
EXTRA_INODES = 64
MIB = 1024 * 1024
DUMP_COMMAND = ["getfattr", "-R", "-d", "."]
TRACE_PROGRAM = Path(__file__).resolve().with_name("ext4-xattr-reclaim.bt")
# --fix adds and removes this xattr on every file. With 128-byte inodes there
# is no in-inode space, so it always lands in the external block.
FIX_XATTR = "user.ext4-xattr-benchmark-fix"
FIX_VALUE = b"x" * 512
FIX_COLUMNS = ("fix_pass_ms", "fixed_xattr_blocks", "fixed_ms")


def positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return number


def image_size_mib(files):
    file_bytes = (files + EXTRA_INODES) * (BLOCK_BYTES + INODE_BYTES)
    # Allow space for the journal, directories, and filesystem metadata.
    return 64 + (file_bytes + MIB - 1) // MIB


@contextmanager
def mounted(target, *arguments):
    subprocess.run(["mount", *arguments, target], stdout=sys.stderr, check=True)
    try:
        yield
    finally:
        subprocess.run(["umount", target], stdout=sys.stderr, check=True)


def xattr_block(image, file_number):
    result = subprocess.run(
        ["debugfs", "-R", f"stat /files/file_{file_number:08d}", image],
        env={**os.environ, "LC_ALL": "C"},
        capture_output=True,
        text=True,
        check=True,
    )
    match = re.search(r"\bFile ACL:\s*(\d+)", result.stdout)
    if not match or int(match[1]) == 0:
        raise RuntimeError(f"No external xattr block for file {file_number} in {image}")
    return int(match[1])


def count_xattr_blocks(image, files):
    """Count distinct external xattr blocks across all files."""
    with tempfile.NamedTemporaryFile("w", suffix=".debugfs") as commands:
        for index in range(1, files + 1):
            print(f"stat /files/file_{index:08d}", file=commands)
        commands.flush()
        result = subprocess.run(
            ["debugfs", "-f", commands.name, image],
            env={**os.environ, "LC_ALL": "C", "DEBUGFS_PAGER": "__none__"},
            capture_output=True,
            text=True,
            check=True,
        )
    blocks = [int(block) for block in re.findall(r"\bFile ACL:\s*(\d+)", result.stdout)]
    if len(blocks) != files or 0 in blocks:
        raise RuntimeError(f"Missing external xattr blocks in {image}")
    return len(set(blocks))


def fix_image(image, mountpoint):
    """Add and remove a temporary xattr on every file.

    Each change rewrites the file's block in place. When the temporary xattr
    is removed, ext4 looks the restored contents up in mbcache and switches
    the file to an identical cached block, freeing its own copy.
    """
    with mounted(mountpoint, "-t", "ext4", "-o", "loop", image):
        start = time.perf_counter_ns()
        with os.scandir(mountpoint / "files") as entries:
            for entry in entries:
                os.setxattr(entry.path, FIX_XATTR, FIX_VALUE)
                os.removexattr(entry.path, FIX_XATTR)
        return (time.perf_counter_ns() - start) / 1_000_000


def prepare_image(image, mountpoint, files, shared):
    with image.open("xb") as handle:
        handle.truncate(image_size_mib(files) * MIB)
    subprocess.run(
        [
            "mkfs.ext4",
            "-q",
            "-b",
            str(BLOCK_BYTES),
            "-I",
            str(INODE_BYTES),
            "-N",
            str(files + EXTRA_INODES),
            "-E",
            "nodiscard,lazy_itable_init=0,lazy_journal_init=0",
            image,
        ],
        stdout=sys.stderr,
        check=True,
    )
    options = "loop" if shared else "loop,nombcache"
    with mounted(mountpoint, "-t", "ext4", "-o", options, image):
        directory = mountpoint / "files"
        directory.mkdir()
        for index in range(1, files + 1):
            with (directory / f"file_{index:08d}").open("xb") as handle:
                os.setxattr(handle.fileno(), "user.example", b"ext4 xattr benchmark")

    first_block = xattr_block(image, 1)
    if files >= 2 and (first_block == xattr_block(image, 2)) != shared:
        raise RuntimeError(f"Unexpected xattr block sharing in {image}")


def dump_time_ms(image, mountpoint, options):
    with mounted(mountpoint, "-t", "ext4", "-o", options, image):
        start = time.perf_counter_ns()
        subprocess.run(
            DUMP_COMMAND,
            cwd=mountpoint / "files",
            stdout=subprocess.DEVNULL,
            check=True,
        )
        return (time.perf_counter_ns() - start) / 1_000_000


TRACE_COLUMNS = ("attempts", "peak_sampled_entries", "reclaim_calls", "evicted")
MAP_LINE = re.compile(r"^@(\w+)(?:\[\d+\])?: (\d+)$", re.MULTILINE)


def trace_dump(image, mountpoint):
    """Trace one dump and summarize cache occupancy and reclaim."""
    log = image.with_suffix(".trace")
    with mounted(mountpoint, "-t", "ext4", "-o", "loop,ro", image):
        subprocess.run(
            ["bpftrace", "-q", "-o", log, "-c", " ".join(DUMP_COMMAND), TRACE_PROGRAM],
            cwd=mountpoint / "files",
            stdout=subprocess.DEVNULL,
            check=True,
        )
    result = log.read_text()
    if "@insert_attempts:" not in result:
        raise RuntimeError(f"No mbcache insertion samples for {image.name}")
    # Keep the per-event log, including each reclaim call's source.
    print(f"{image.stem}:", result, sep="\n", end="", file=sys.stderr)
    totals = {}
    for name, value in MAP_LINE.findall(result):
        # Keyed maps are split by reclaim source; sum them.
        totals[name] = totals.get(name, 0) + int(value)
    return (
        totals.get("insert_attempts", 0),
        totals.get("peak_entries_before_insert", 0),
        totals.get("reclaim_calls", 0),
        totals.get("reclaimed_entries", 0),
    )


def prepare_pair(directory, mountpoint, files):
    images = (directory / "deduplicated.img", directory / "duplicated.img")
    prepare_image(images[0], mountpoint, files, shared=True)
    prepare_image(images[1], mountpoint, files, shared=False)
    return images


def measure_pair(images, mountpoint, repeats):
    # The last variant reads the separate blocks with mbcache disabled. It
    # pays the same block reads without the mbcache bucket scans.
    variants = (
        (images[0], "loop,ro"),
        (images[1], "loop,ro"),
        (images[1], "loop,ro,nombcache"),
    )
    timings = {variant: [] for variant in variants}
    for repeat in range(repeats):
        order = variants if repeat % 2 == 0 else variants[::-1]
        for image, options in order:
            timings[image, options].append(dump_time_ms(image, mountpoint, options))
    # Best of N: the fastest run has the least noise from unrelated work.
    return [min(timings[variant]) for variant in variants]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repeats",
        type=positive_int,
        default=3,
        help="timed dumps per layout and file count; the fastest is reported "
        "(default: %(default)s)",
    )
    parser.add_argument(
        "--fix",
        action="store_true",
        help="afterwards, try to restore sharing in the separate-block image by "
        "adding and removing a temporary xattr on every file, then count its "
        "xattr blocks and time the dump again",
    )
    parser.add_argument(
        "--trace",
        action="store_true",
        help="also trace cache occupancy and reclaim during one extra dump per "
        "layout and size (needs bpftrace and kernel BTF)",
    )
    default_counts = " ".join(str(count) for count in FILE_COUNTS)
    parser.add_argument(
        "files",
        type=positive_int,
        nargs="*",
        metavar="FILE_COUNT",
        help=f"file counts to measure (default: {default_counts})",
    )
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("run as root to mount tmpfs and ext4 loopback images")

    counts = args.files or FILE_COUNTS
    ramdisk_size = 2 * image_size_mib(max(counts)) + 8
    ramdisk = Path(tempfile.mkdtemp(prefix="ext4-xattrs-", dir="/dev/shm"))
    try:
        with mounted(
            ramdisk,
            "-t",
            "tmpfs",
            "-o",
            f"size={ramdisk_size}m,noswap,mode=0700",
            "tmpfs",
        ):
            mountpoint = ramdisk / "mnt"
            mountpoint.mkdir()
            mode = f"{args.repeats} trial(s) per layout"
            if args.trace:
                mode += ", plus one traced dump per layout"
            if args.fix:
                mode += ", plus a fix pass"
            print(f"Linux {platform.release()}, {mode}", file=sys.stderr)
            output = csv.writer(sys.stdout, lineterminator="\n")
            header = [
                "files",
                "deduplicated_ms",
                "duplicated_ms",
                "duplicated_nombcache_ms",
            ]
            if args.trace:
                for layout in ("deduplicated", "duplicated"):
                    header += [f"{layout}_{column}" for column in TRACE_COLUMNS]
            if args.fix:
                header += FIX_COLUMNS
            output.writerow(header)
            for files in counts:
                print(f"Preparing {files:,} files per layout", file=sys.stderr)
                with tempfile.TemporaryDirectory(dir=ramdisk) as directory:
                    images = prepare_pair(Path(directory), mountpoint, files)
                    best = measure_pair(images, mountpoint, args.repeats)
                    row = [files, *(f"{value:.3f}" for value in best)]
                    if args.trace:
                        # Trace after timing, so tracing overhead does not
                        # affect the timed dumps.
                        for image in images:
                            row += trace_dump(image, mountpoint)
                    if args.fix:
                        # Last, because it rewrites the separate-block image.
                        fix_ms = fix_image(images[1], mountpoint)
                        blocks = count_xattr_blocks(images[1], files)
                        fixed_ms = min(
                            dump_time_ms(images[1], mountpoint, "loop,ro")
                            for _ in range(args.repeats)
                        )
                        row += [f"{fix_ms:.3f}", blocks, f"{fixed_ms:.3f}"]
                    output.writerow(row)
                sys.stdout.flush()
    finally:
        try:
            ramdisk.rmdir()
        except OSError as error:
            print(f"Could not remove {ramdisk}: {error}", file=sys.stderr)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        sys.exit(f"ext4-xattr-benchmark: {error}")
