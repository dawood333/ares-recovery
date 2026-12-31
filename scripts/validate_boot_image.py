#!/usr/bin/env python3
"""Validate an Android boot v2 image and its gzip-compressed newc ramdisk."""
from __future__ import annotations

import argparse
import gzip
import os
import struct
import sys
from pathlib import Path


PAGE_FIELDS = {
    "kernel_size": 8,
    "ramdisk_size": 16,
    "second_size": 24,
    "page_size": 36,
    "header_version": 40,
    "recovery_dtbo_size": 1632,
    "recovery_dtbo_offset": 1636,
    "header_size": 1644,
    "dtb_size": 1648,
}


def u32(data: bytes, offset: int) -> int:
    if offset + 4 > len(data):
        raise ValueError(f"truncated header at offset {offset}")
    return struct.unpack_from("<I", data, offset)[0]


def align(value: int, page: int) -> int:
    return (value + page - 1) // page * page


def inspect_newc(data: bytes) -> tuple[int, int]:
    """Return (entry_count, trailer_offset), validating every newc record."""
    pos = 0
    count = 0
    while pos < len(data):
        # cpio pads the archive to a 4-byte boundary; tolerate final zero fill.
        if data[pos : pos + 6] == b"\0" * 6:
            if any(data[pos:]):
                raise ValueError(f"non-zero data after CPIO padding at byte {pos}")
            break
        if pos + 110 > len(data):
            raise ValueError(f"truncated CPIO header at byte {pos}")
        magic = data[pos : pos + 6]
        if magic not in (b"070701", b"070702"):
            raise ValueError(f"invalid CPIO magic {magic!r} at byte {pos}")
        fields = [
            int(data[pos + 6 + i * 8 : pos + 14 + i * 8], 16)
            for i in range(13)
        ]
        file_size = fields[6]
        name_size = fields[11]
        if name_size < 1:
            raise ValueError(f"invalid CPIO name size at byte {pos}")
        name_start = pos + 110
        name_end = name_start + name_size
        if name_end > len(data) or data[name_end - 1] != 0:
            raise ValueError(f"invalid/truncated CPIO name at byte {pos}")
        name = data[name_start : name_end - 1].decode("utf-8", "replace")
        data_start = (name_end + 3) & ~3
        data_end = data_start + file_size
        if data_end > len(data):
            raise ValueError(f"truncated CPIO payload for {name!r}")
        next_pos = (data_end + 3) & ~3
        if name == "TRAILER!!!":
            return count, next_pos
        count += 1
        pos = next_pos
    raise ValueError("CPIO TRAILER!!! entry is missing")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("image", type=Path)
    parser.add_argument("--partition-size", type=int, default=134217728)
    parser.add_argument("--expected-dtb-size", type=int, default=291218)
    args = parser.parse_args()

    image = args.image
    raw = image.read_bytes()
    if len(raw) < 1660 or raw[:8] != b"ANDROID!":
        raise ValueError("output is not a valid Android boot image")
    values = {name: u32(raw, offset) for name, offset in PAGE_FIELDS.items()}
    page = values["page_size"]
    if values["header_version"] != 2:
        raise ValueError(f"expected boot header v2, got v{values['header_version']}")
    if page < 2048 or page & (page - 1):
        raise ValueError(f"invalid boot page size: {page}")
    if values["header_size"] < 1660 or values["header_size"] > page:
        raise ValueError(f"invalid v2 header_size: {values['header_size']}")
    if len(raw) > args.partition_size:
        raise ValueError(
            f"boot image is {len(raw)} bytes, larger than partition "
            f"({args.partition_size} bytes)"
        )

    kernel_off = page
    ramdisk_off = kernel_off + align(values["kernel_size"], page)
    second_off = ramdisk_off + align(values["ramdisk_size"], page)
    recovery_off = second_off + align(values["second_size"], page)
    dtb_off = recovery_off + align(values["recovery_dtbo_size"], page)
    dtb_end = dtb_off + values["dtb_size"]
    if values["recovery_dtbo_size"] and values["recovery_dtbo_offset"] != recovery_off:
        raise ValueError(
            "recovery_dtbo_offset does not match calculated image layout: "
            f"{values['recovery_dtbo_offset']} != {recovery_off}"
        )
    if dtb_end > len(raw):
        raise ValueError(f"truncated boot image: DTB ends at {dtb_end}, file is {len(raw)}")
    if args.expected_dtb_size and values["dtb_size"] != args.expected_dtb_size:
        raise ValueError(
            f"unexpected DTB size {values['dtb_size']} "
            f"(expected {args.expected_dtb_size})"
        )

    kernel = raw[kernel_off : kernel_off + values["kernel_size"]]
    ramdisk = raw[ramdisk_off : ramdisk_off + values["ramdisk_size"]]
    # The build workflow expands prebuilt Image.gz into a raw ARM64 Image
    # before packaging. Accept that raw image; also tolerate a gzip kernel
    # for trees that intentionally keep the compressed payload.
    if kernel.startswith(b"\x1f\x8b"):
        kernel_format = "gzip"
        gzip.decompress(kernel)  # verify the complete gzip stream
    elif len(kernel) >= 64 and kernel[0x38:0x3C] == bytes.fromhex("41524d64"):
        kernel_format = "raw ARM64 Image"
    else:
        raise ValueError(
            "kernel payload is neither gzip nor a valid ARM64 Image "
            "(missing ARM64 magic at offset 0x38)"
        )
    if not ramdisk.startswith(b"\x1f\x8b"):
        raise ValueError("ramdisk payload is not gzip-compressed")

    unpacked = gzip.decompress(ramdisk)
    entries, trailer = inspect_newc(unpacked)
    if entries == 0:
        raise ValueError("ramdisk CPIO contains no entries")

    print(f"image: {image}")
    print(f"file_size: {len(raw)} / partition_size: {args.partition_size}")
    print(f"header: v2, page_size={page}, header_size={values['header_size']}")
    print(f"kernel: offset={kernel_off}, size={values['kernel_size']} ({kernel_format})")
    print(
        f"ramdisk: offset={ramdisk_off}, compressed={values['ramdisk_size']}, "
        f"uncompressed={len(unpacked)} (gzip)"
    )
    print(f"cpio: {entries} entries, TRAILER!!! verified at byte {trailer}")
    print(
        f"recovery_dtbo: size={values['recovery_dtbo_size']}, "
        f"offset={values['recovery_dtbo_offset']}"
    )
    print(f"dtb: offset={dtb_off}, size={values['dtb_size']}")
    print("RESULT: PASS")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, struct.error) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
