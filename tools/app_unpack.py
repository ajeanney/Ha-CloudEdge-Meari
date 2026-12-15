#!/usr/bin/env python3
"""Dump decrypted DEX files and loaded native libraries from a running packed app.

CloudEdge 6.4+ is packed with ijiami: the APK only contains a loader, the real
DEX files are decrypted in memory, and protected native libraries decrypt their
code when loaded. Frida attach is killed by the packer, so this reads
/proc/<pid>/maps and /proc/<pid>/mem through the root adb shell instead, then
rebuilds an APK that tools/app_decompile.sh can decompile.

Guide: docs/app-decompile.md
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import shlex
import struct
import subprocess
import sys
import tempfile
import time
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path

PAGE = 4096
MEM_CHUNK = 4 * 1024 * 1024
MAX_DEX_SIZE = 128 * 1024 * 1024
PACKER_ASSETS = {
    "assets/ijiami.ajm",
    "assets/ijiami.dat",
    "assets/IJMDal.Data",
    "assets/signed.bin",
    "assets/af.bin",
}


def note(message: str) -> None:
    print(f"==> {message}", file=sys.stderr, flush=True)


def warn(message: str) -> None:
    print(f"warning: {message}", file=sys.stderr, flush=True)


class Adb:
    """Run adb commands, using a root wrapper for /proc/<pid>/mem reads."""

    def __init__(self, serial: str | None = None) -> None:
        serial = serial or os.environ.get("ANDROID_SERIAL")
        self.base = ["adb"] + (["-s", serial] if serial else [])
        self._root_prefix: str | None = None

    def _run(self, args: list[str], *, binary: bool = False, timeout: int = 120) -> bytes | str:
        result = subprocess.run(
            self.base + args,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"adb {' '.join(args[:2])} failed: {result.stderr.decode('utf-8', 'replace').strip()}"
            )
        return result.stdout if binary else result.stdout.decode("utf-8", "replace")

    def shell_text(self, command: str) -> str:
        return str(self._run(["exec-out", command]))

    def require_root(self) -> None:
        if self._root_prefix is not None:
            return
        for prefix, probe in (
            ("", "id -u"),
            ("su 0 sh -c ", "su 0 sh -c 'id -u'"),
            ("su -c ", "su -c 'id -u'"),
        ):
            try:
                if self.shell_text(probe).strip() == "0":
                    self._root_prefix = prefix
                    return
            except (RuntimeError, subprocess.TimeoutExpired):
                continue
        raise RuntimeError(
            "this device has no root shell; use a rooted phone, an emulator without Google Play, or redroid"
        )

    def _root_command(self, command: str) -> str:
        self.require_root()
        assert self._root_prefix is not None
        return self._root_prefix + shlex.quote(command) if self._root_prefix else command

    def root_text(self, command: str) -> str:
        return str(self._run(["exec-out", self._root_command(command)]))

    def root_bytes(self, command: str) -> bytes:
        return bytes(self._run(["exec-out", self._root_command(command)], binary=True))

    def pull(self, device_path: str, local_path: Path) -> None:
        local_path.parent.mkdir(parents=True, exist_ok=True)
        self._run(["pull", device_path, str(local_path)])

    def pm_paths(self, package: str) -> list[str]:
        paths = []
        for line in self.shell_text(f"pm path {shlex.quote(package)}").splitlines():
            line = line.strip()
            if line.startswith("package:"):
                paths.append(line.removeprefix("package:"))
        return paths

    def pidof(self, package: str) -> int | None:
        output = self.root_text(f"pidof {shlex.quote(package)}").strip()
        values = [int(value) for value in output.split() if value.isdigit()]
        return values[0] if values else None

    def launch(self, package: str) -> None:
        activity = ""
        for line in self.shell_text(f"cmd package resolve-activity --brief {shlex.quote(package)}").splitlines():
            line = line.strip()
            if "/" in line:
                activity = line
        if activity:
            self.shell_text(f"am start -n {shlex.quote(activity)}")
        else:
            self.shell_text(
                f"monkey -p {shlex.quote(package)} -c android.intent.category.LAUNCHER 1"
            )

    def read_mem(self, pid: int, address: int, size: int) -> bytes:
        data = bytearray()
        pos = address
        remaining = size
        while remaining:
            chunk = min(remaining, MEM_CHUNK)
            page = pos // PAGE
            offset = pos % PAGE
            pages = (offset + chunk + PAGE - 1) // PAGE
            output = self.root_bytes(
                f"dd if=/proc/{pid}/mem bs={PAGE} skip={page} count={pages} 2>/dev/null"
            )
            end = offset + chunk
            if len(output) < end:
                raise RuntimeError(
                    f"short read at 0x{pos:x}: wanted {chunk} bytes, got {max(0, len(output) - offset)}"
                )
            data += output[offset:end]
            pos += chunk
            remaining -= chunk
        return bytes(data)


@dataclass(frozen=True)
class MapEntry:
    start: int
    end: int
    perms: str
    offset: int
    path: str


def parse_maps(text: str) -> list[MapEntry]:
    entries = []
    for line in text.splitlines():
        parts = line.split(None, 5)
        if len(parts) < 5:
            continue
        address, perms, offset, _dev, _inode = parts[:5]
        try:
            start_s, end_s = address.split("-", 1)
            entries.append(
                MapEntry(
                    start=int(start_s, 16),
                    end=int(end_s, 16),
                    perms=perms,
                    offset=int(offset, 16),
                    path=parts[5].strip() if len(parts) > 5 else "",
                )
            )
        except ValueError:
            continue
    return entries


def dex_header_size(data: bytes, pos: int) -> int | None:
    """Return the DEX file_size for a valid header at pos, else None."""
    if pos < 0 or pos + 0x70 > len(data):
        return None
    header = data[pos : pos + 0x70]
    magic = header[:8]
    if magic[:4] != b"dex\n" or magic[7] != 0 or not magic[4:7].isdigit():
        return None
    file_size, header_size, endian = struct.unpack_from("<III", header, 0x20)
    if header_size != 0x70 or endian != 0x12345678:
        return None
    if not 0x70 <= file_size <= MAX_DEX_SIZE:
        return None
    map_off = struct.unpack_from("<I", header, 0x34)[0]
    string_ids_size, string_ids_off = struct.unpack_from("<II", header, 0x38)
    data_size, data_off = struct.unpack_from("<II", header, 0x68)
    if not 0x70 <= map_off < file_size:
        return None
    if data_off + data_size > file_size:
        return None
    if string_ids_size and string_ids_off + string_ids_size * 4 > file_size:
        return None
    return file_size


def repair_dex(data: bytes) -> bytes:
    """Refresh the DEX signature and checksum after runtime patching."""
    out = bytearray(data)
    out[0x0C:0x20] = hashlib.sha1(out[0x20:]).digest()
    struct.pack_into("<I", out, 8, zlib.adler32(out[0x0C:]) & 0xFFFFFFFF)
    return bytes(out)


def scan_dexes(buffer: bytes, base_address: int = 0) -> list[tuple[int, int, bytes]]:
    """Find validated DEX files in a memory buffer: (address, size, repaired data)."""
    found = []
    seen: set[tuple[bytes, int]] = set()
    pos = 0
    while True:
        pos = buffer.find(b"dex\n", pos)
        if pos < 0:
            break
        size = dex_header_size(buffer, pos)
        if size is not None and pos + size <= len(buffer):
            raw = buffer[pos : pos + size]
            class_defs_size = struct.unpack_from("<I", raw, 0x60)[0]
            key = (hashlib.sha1(raw[0x20:]).digest(), size)
            if class_defs_size and key not in seen:
                seen.add(key)
                found.append((base_address + pos, size, repair_dex(raw)))
        pos += 4
    return found


def read_dex_groups(maps: list[MapEntry]) -> list[tuple[int, int]]:
    groups: list[tuple[int, int]] = []
    for entry in maps:
        if entry.path != "[anon:dalvik-DEX data]" or "r" not in entry.perms:
            continue
        if groups and groups[-1][1] == entry.start:
            groups[-1] = (groups[-1][0], entry.end)
        else:
            groups.append((entry.start, entry.end))
    return groups


def extract_dexes(adb: Adb, pid: int, maps: list[MapEntry]) -> list[tuple[int, int, bytes]]:
    dexes: list[tuple[int, int, bytes]] = []
    seen: set[tuple[bytes, int]] = set()
    groups = read_dex_groups(maps)
    for start, end in groups:
        try:
            buffer = adb.read_mem(pid, start, end - start)
        except RuntimeError as exc:
            warn(f"could not read DEX mapping 0x{start:x}-0x{end:x}: {exc}")
            continue
        for address, size, data in scan_dexes(buffer, start):
            key = (hashlib.sha1(data[0x20:]).digest(), size)
            if key not in seen:
                seen.add(key)
                dexes.append((address, size, data))
    if dexes:
        return dexes

    # Fallback for packers that do not label their DEX mappings.
    scanned = 0
    for entry in maps:
        if "r" not in entry.perms or entry.end - entry.start > 32 * 1024 * 1024:
            continue
        if entry.path.startswith(("/system/", "/apex/", "/vendor/", "/dev/")):
            continue
        if entry.path.endswith((".apk", ".jar", ".so")):
            continue
        if scanned > 256 * 1024 * 1024:
            break
        try:
            buffer = adb.read_mem(pid, entry.start, entry.end - entry.start)
        except RuntimeError:
            continue
        scanned += len(buffer)
        for address, size, data in scan_dexes(buffer, entry.start):
            key = (hashlib.sha1(data[0x20:]).digest(), size)
            if key not in seen:
                seen.add(key)
                dexes.append((address, size, data))
    return dexes


@dataclass(frozen=True)
class LoadSegment:
    flags: int
    offset: int
    vaddr: int
    filesz: int
    memsz: int


@dataclass
class ElfInfo:
    loads: list[LoadSegment] = field(default_factory=list)
    e_shoff: int = 0
    e_shentsize: int = 0
    e_shnum: int = 0
    e_shstrndx: int = 0
    dyn_offset: int | None = None
    dyn_size: int = 0
    dyn_vaddr: int = 0
    symtab: int | None = None
    strtab: int | None = None
    strsz: int = 0
    syment: int = 24
    nchain: int | None = None


def parse_elf64(data: bytes) -> ElfInfo | None:
    if len(data) < 64 or data[:4] != b"\x7fELF" or data[4] != 2 or data[5] != 1:
        return None
    e_phoff = struct.unpack_from("<Q", data, 0x20)[0]
    e_shoff = struct.unpack_from("<Q", data, 0x28)[0]
    e_phentsize, e_phnum = struct.unpack_from("<HH", data, 0x36)
    e_shentsize, e_shnum, e_shstrndx = struct.unpack_from("<HHH", data, 0x3A)
    info = ElfInfo(e_shoff=e_shoff, e_shentsize=e_shentsize, e_shnum=e_shnum, e_shstrndx=e_shstrndx)
    for index in range(e_phnum):
        offset = e_phoff + index * e_phentsize
        if offset + 56 > len(data):
            break
        p_type, p_flags, p_offset, p_vaddr, _paddr, p_filesz, p_memsz, _align = struct.unpack_from(
            "<IIQQQQQQ", data, offset
        )
        if p_type == 1:
            info.loads.append(LoadSegment(p_flags, p_offset, p_vaddr, p_filesz, p_memsz))
        elif p_type == 2:
            info.dyn_offset, info.dyn_size, info.dyn_vaddr = p_offset, p_filesz, p_vaddr
    if info.dyn_offset is not None:
        tags: dict[int, int] = {}
        stop = min(info.dyn_offset + info.dyn_size, len(data) - 15)
        for offset in range(info.dyn_offset, stop, 16):
            tag, value = struct.unpack_from("<qQ", data, offset)
            if tag == 0:
                break
            tags[tag] = value
        info.symtab = tags.get(6)
        info.strtab = tags.get(5)
        info.strsz = tags.get(10, 0)
        info.syment = tags.get(11, 0) or 24
        hash_off = tags.get(4)
        if hash_off is not None and hash_off + 8 <= len(data):
            info.nchain = struct.unpack_from("<I", data, hash_off + 4)[0]
    return info


def _section_names(elf: ElfInfo, data: bytes) -> list[str] | None:
    if not elf.e_shoff or not elf.e_shnum or elf.e_shentsize != 64:
        return None
    if elf.e_shstrndx >= elf.e_shnum:
        return None
    end = elf.e_shoff + elf.e_shnum * 64
    if end > len(data):
        return None
    str_off = struct.unpack_from("<Q", data, elf.e_shoff + elf.e_shstrndx * 64 + 0x18)[0]
    names = []
    for index in range(elf.e_shnum):
        off = elf.e_shoff + index * 64
        name_off = struct.unpack_from("<I", data, off)[0]
        if name_off == 0:
            names.append("")
            continue
        start = str_off + name_off
        stop = data.find(b"\0", start)
        if start >= len(data) or stop < 0:
            return None
        names.append(data[start:stop].decode("utf-8", "replace"))
    return names


def needs_elf_repair(elf: ElfInfo, data: bytes) -> bool:
    if not elf.nchain or not elf.symtab:
        return False
    expected = elf.nchain * elf.syment
    names = _section_names(elf, data)
    if names is None:
        return True
    for index, name in enumerate(names):
        if name != ".dynsym":
            continue
        sh_size = struct.unpack_from("<Q", data, elf.e_shoff + index * 64 + 0x20)[0]
        return sh_size < expected
    return True


def _vaddr_for_offset(elf: ElfInfo, offset: int) -> int:
    for segment in elf.loads:
        if segment.offset <= offset < segment.offset + segment.filesz:
            return segment.vaddr + (offset - segment.offset)
    return 0


def repair_elf(elf: ElfInfo, data: bytes) -> bytes:
    """Restore the full .dynsym section and add .text/.data so static tools see symbols."""
    if not elf.nchain or elf.symtab is None or elf.strtab is None:
        return data
    nchain = min(elf.nchain, (len(data) - elf.symtab) // elf.syment)
    if nchain <= 0:
        return data
    rx = next((segment for segment in elf.loads if segment.flags & 1), None)
    rw = next((segment for segment in elf.loads if segment.flags & 2 and not segment.flags & 1), None)
    if rx is None:
        return data
    rw = rw or rx
    out = bytearray(data)
    for index in range(nchain):
        offset = elf.symtab + index * elf.syment
        if offset + 16 > len(out):
            break
        shndx = struct.unpack_from("<H", out, offset + 6)[0]
        if shndx in (0, 0xFFF1, 0xFFF2) or shndx >= 0xFF00:
            continue
        value = struct.unpack_from("<Q", out, offset + 8)[0]
        if rx.vaddr <= value < rx.vaddr + max(rx.filesz, rx.memsz):
            new_shndx = 3
        else:
            new_shndx = 4
        struct.pack_into("<H", out, offset + 6, new_shndx)

    names = [b"", b".dynsym", b".dynstr", b".text", b".data", b".dynamic", b".shstrtab"]
    shstr = bytearray()
    name_offsets = []
    for name in names:
        name_offsets.append(len(shstr))
        shstr += name + b"\0"
    while len(out) % 8:
        out.append(0)
    shstr_off = len(out)
    out += shstr
    while len(out) % 8:
        out.append(0)
    shoff = len(out)

    def section(name_off: int, sh_type: int, flags: int, addr: int, offset: int, size: int,
                link: int = 0, info: int = 0, align: int = 1, entsize: int = 0) -> bytes:
        return struct.pack("<IIQQQQIIQQ", name_off, sh_type, flags, addr, offset, size, link, info, align, entsize)

    entries = [
        section(0, 0, 0, 0, 0, 0),
        section(name_offsets[1], 11, 2, _vaddr_for_offset(elf, elf.symtab), elf.symtab, nchain * elf.syment,
                link=2, info=1, align=8, entsize=elf.syment),
        section(name_offsets[2], 3, 2, _vaddr_for_offset(elf, elf.strtab), elf.strtab, elf.strsz, align=1),
        section(name_offsets[3], 1, 6, rx.vaddr, rx.offset, rx.filesz, align=0x1000),
        section(name_offsets[4], 1, 3, rw.vaddr, rw.offset, rw.filesz, align=0x1000),
    ]
    if elf.dyn_offset is not None:
        entries.append(
            section(name_offsets[5], 6, 3, elf.dyn_vaddr, elf.dyn_offset, elf.dyn_size,
                    link=2, align=8, entsize=16)
        )
    else:
        entries.append(section(0, 0, 0, 0, 0, 0))
    entries.append(section(name_offsets[6], 3, 0, 0, shstr_off, len(shstr), align=1))
    out += b"".join(entries)
    struct.pack_into("<Q", out, 0x28, shoff)
    struct.pack_into("<HHH", out, 0x3A, 64, len(entries), 6)
    return bytes(out)


def align_down(value: int, alignment: int) -> int:
    return value - value % alignment


def align_up(value: int, alignment: int) -> int:
    return (value + alignment - 1) // alignment * alignment


def library_base(elf: ElfInfo, file_in_so: int, map_start: int) -> int | None:
    for segment in elf.loads:
        seg_off = align_down(segment.offset, PAGE)
        seg_end = align_up(segment.offset + segment.filesz, PAGE)
        if seg_off <= file_in_so < seg_end:
            vaddr = align_down(segment.vaddr, PAGE) + (file_in_so - seg_off)
            base = map_start - vaddr
            if base > 0x10000 and base % PAGE == 0:
                return base
    return None


@dataclass
class SoEntry:
    name: str
    apk_device: str
    apk_local: Path
    data_offset: int
    data: bytes
    elf: ElfInfo | None


def read_so_entries(apks: list[tuple[str, Path]]) -> list[SoEntry]:
    entries = []
    for device_path, local_path in apks:
        with zipfile.ZipFile(local_path) as archive, open(local_path, "rb") as raw:
            for info in archive.infolist():
                if info.is_dir() or not (info.filename.startswith("lib/") and info.filename.endswith(".so")):
                    continue
                raw.seek(info.header_offset)
                local_header = raw.read(30)
                if len(local_header) < 30 or local_header[:4] != b"PK\x03\x04":
                    warn(f"skipping malformed zip header for {info.filename} in {device_path}")
                    continue
                name_len, extra_len = struct.unpack_from("<HH", local_header, 26)
                data_offset = info.header_offset + 30 + name_len + extra_len
                data = archive.read(info.filename)
                entries.append(
                    SoEntry(info.filename, device_path, local_path, data_offset, data, parse_elf64(data))
                )
    return entries


def find_library_bases(
    adb: Adb,
    pid: int,
    maps: list[MapEntry],
    entries: list[SoEntry],
    apk_paths: dict[str, Path],
) -> dict[str, int | None]:
    by_basename = {Path(device).name: local for device, local in apk_paths.items()}
    result: dict[str, int | None] = {}
    for entry in entries:
        if entry.elf is None:
            result[entry.name] = None
            continue
        candidates: dict[int, int] = {}
        for mapping in maps:
            if "r" not in mapping.perms:
                continue
            path = mapping.path.removesuffix(" (deleted)")
            file_in_so: int | None = None
            if path == entry.apk_device or by_basename.get(Path(path).name) == entry.apk_local:
                relative = mapping.offset - entry.data_offset
                if 0 <= relative < len(entry.data):
                    file_in_so = relative
            elif path.endswith("/" + Path(entry.name).name):
                file_in_so = mapping.offset
            if file_in_so is None:
                continue
            base = library_base(entry.elf, file_in_so, mapping.start)
            if base is not None:
                candidates[base] = candidates.get(base, 0) + 1
        best: int | None = None
        best_score: tuple[int, int] | None = None
        for base, count in candidates.items():
            try:
                is_elf = int(adb.read_mem(pid, base, 4) == b"\x7fELF")
            except RuntimeError:
                is_elf = 0
            score = (is_elf, count)
            if best_score is None or score > best_score:
                best, best_score = base, score
        result[entry.name] = best
    return result


def pull_apks(adb: Adb, package: str, target_dir: Path) -> list[tuple[str, Path]]:
    paths = adb.pm_paths(package)
    if not paths:
        raise RuntimeError(f"{package} is not installed on this device")
    pulled = []
    for index, device_path in enumerate(paths):
        name = Path(device_path).name or f"apk{index}.apk"
        local_path = target_dir / name
        if not local_path.exists():
            adb.pull(device_path, local_path)
        pulled.append((device_path, local_path))
    return pulled


def process_native_libs(
    adb: Adb,
    pid: int,
    maps: list[MapEntry],
    entries: list[SoEntry],
    apk_paths: dict[str, Path],
) -> tuple[dict[str, bytes], list[str], dict[str, int | None]]:
    bases = find_library_bases(adb, pid, maps, entries, apk_paths)
    processed: dict[str, bytes] = {}
    unloaded: list[str] = []
    for entry in entries:
        elf = entry.elf
        if elf is None:
            processed[entry.name] = entry.data
            continue
        protected = needs_elf_repair(elf, entry.data)
        base = bases.get(entry.name)
        loaded = base is not None
        out = bytearray(entry.data)
        if protected:
            if loaded and base is not None:
                changed = False
                for segment in elf.loads:
                    if not segment.flags & 1 or not segment.filesz:
                        continue
                    try:
                        memory = adb.read_mem(pid, base + segment.vaddr, segment.filesz)
                    except RuntimeError as exc:
                        warn(f"{entry.name}: could not read RX segment: {exc}")
                        continue
                    if memory != bytes(out[segment.offset : segment.offset + segment.filesz]):
                        out[segment.offset : segment.offset + segment.filesz] = memory
                        changed = True
                if changed:
                    out = bytearray(repair_elf(elf, bytes(out)))
                    note(f"native {entry.name}: decrypted from memory (base 0x{base:x})")
                else:
                    warn(f"{entry.name}: protected and loaded, but no changed code pages were found")
            else:
                unloaded.append(entry.name)
                out = bytearray(repair_elf(elf, bytes(out)))
        processed[entry.name] = bytes(out)
    return processed, unloaded, bases


def build_rebuilt_apk(
    output: Path,
    base_local: Path,
    dexes: list[tuple[int, int, bytes]],
    libs: dict[str, bytes],
) -> None:
    dexes = sorted(dexes, key=lambda item: item[1], reverse=True)
    extra: dict[str, bytes] = {}
    seen_dexes = {hashlib.sha1(data).digest() for _address, _size, data in dexes}
    for index, (_address, _size, data) in enumerate(dexes):
        name = "classes.dex" if index == 0 else f"classes{index + 1}.dex"
        extra[name] = data
    dex_count = len(extra)
    with zipfile.ZipFile(base_local) as base:
        base_dexes = sorted(
            info.filename
            for info in base.infolist()
            if re.fullmatch(r"classes\d*\.dex", info.filename)
        )
        for name in base_dexes:
            data = base.read(name)
            digest = hashlib.sha1(data).digest()
            if digest in seen_dexes:
                continue
            seen_dexes.add(digest)
            dex_count += 1
            extra[f"classes{dex_count}.dex"] = data
    extra.update(libs)
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(base_local) as source, zipfile.ZipFile(
        output, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True
    ) as target:
        for info in source.infolist():
            name = info.filename
            if re.fullmatch(r"classes\d*\.dex", name):
                continue
            if name.startswith("assets/ijm_lib/") or name in PACKER_ASSETS or name in extra:
                continue
            target.writestr(info, source.read(name))
        for name, data in extra.items():
            target.writestr(name, data)


def ensure_running(adb: Adb, package: str, *, no_launch: bool) -> tuple[int, bool]:
    pid = adb.pidof(package)
    if pid is not None:
        note(f"using running {package} (pid {pid})")
        return pid, False
    if no_launch:
        raise RuntimeError(f"{package} is not running; start it and rerun")
    note(f"{package} is not running; launching it")
    adb.launch(package)
    for _ in range(15):
        time.sleep(1)
        pid = adb.pidof(package)
        if pid is not None:
            return pid, True
    raise RuntimeError(f"could not launch {package}; start it manually and rerun")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", required=True, help="app package name (e.g. com.cloudedge.smarteye)")
    parser.add_argument("--output", required=True, type=Path, help="path of the rebuilt APK")
    parser.add_argument("--no-launch", action="store_true", help="do not start the app if it is not running")
    parser.add_argument("--serial", default=None, help="adb serial (default: ANDROID_SERIAL or the only device)")
    args = parser.parse_args(argv)
    adb = Adb(args.serial)
    try:
        adb.require_root()
        pid, launched = ensure_running(adb, args.package, no_launch=args.no_launch)
        if launched:
            time.sleep(3)
        maps = parse_maps(adb.root_text(f"cat /proc/{pid}/maps"))
        if not any("dalvik-DEX data" in entry.path for entry in maps):
            if launched:
                time.sleep(3)
                maps = parse_maps(adb.root_text(f"cat /proc/{pid}/maps"))
        with tempfile.TemporaryDirectory(prefix="cloudplus-unpack-") as workdir:
            apks = pull_apks(adb, args.package, Path(workdir))
            apk_paths = dict(apks)
            dexes = extract_dexes(adb, pid, maps)
            if not dexes:
                raise RuntimeError(
                    "no decrypted DEX was found in memory; open the app first, then rerun (see docs/app-decompile.md)"
                )
            for address, size, _data in sorted(dexes, key=lambda item: item[1], reverse=True):
                note(f"dex: {size:,} bytes at 0x{address:x}")
            entries = read_so_entries(apks)
            libs, unloaded, _bases = process_native_libs(adb, pid, maps, entries, apk_paths)
            if unloaded:
                warn(
                    "protected libraries not loaded in this process (still packed; open the camera/feature and rerun): "
                    + ", ".join(Path(name).name for name in sorted(unloaded))
                )
            base_local = next(
                (local for device, local in apks if Path(device).name == "base.apk"), apks[0][1]
            )
            build_rebuilt_apk(args.output, base_local, dexes, libs)
            note(f"rebuilt APK: {args.output} ({args.output.stat().st_size:,} bytes)")
    except (RuntimeError, subprocess.TimeoutExpired, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
