# -*- coding: utf-8 -*-
"""Farmer's Diary - read the ACCEPTED delivery orders straight from the running game.

Strictly read-only: the process is opened with PROCESS_QUERY_INFORMATION | PROCESS_VM_READ
and only ReadProcessMemory is used. Nothing is written, injected, suspended or debugged, and
no game/save file is touched (the save file is not needed).

How the data is found (no hard-coded addresses, everything is re-discovered on every start):
  1. FNamePool      - structural scan of the exe's writable sections (block table whose first
                      block starts with the FNameEntry "None").
  2. GUObjectArray  - structural scan of the same sections (chunk table + Num/Max counters),
                      item stride / object offset verified through UObject::InternalIndex.
  3. The class BP_OrderBoard_C and its live instance are found by name through the object array.
     Fallback when the object array cannot be found: pointers to UWorld objects in the data
     section -> World.PersistentLevel -> the level's actor array -> the BP_OrderBoard_C actor.
  4. Engine reflection (UStruct::ChildProperties -> FProperty chain) gives the offset of the
     "AcceptedOrders" array and of every field of F_OrderData / F_OrderIngredientData.
     The FField/FProperty/UStruct member offsets themselves are calibrated at runtime.
     Fallback when reflection cannot be decoded: the layout observed on 2026-12-26; every read
     is sanity-checked (item pointers must resolve to /Game/... assets, plausible numbers).
  5. Display names: the FText of the asset is decoded to its FTextId (namespace, key) - through
     the loaded UStringTable when it is a string-table text - and looked up in the engine's live
     display-string map (FTextLocalizationManager, found structurally in the exe's data). That map
     is what the game renders from, so the names follow the game's language. Resolved names are
     cached per object and re-read every NAMES_TTL seconds (language change).

API:
    read_orders(progress=None) -> [{"guid","npc","npc_name","npc_class","place_name","hours","money",
                                    "min_quality","items":[{"en","name","qty","path"}]}]
        "name" / "npc_name" / "place_name" are the strings the GAME ITSELF displays, in the game's
        current language (item data asset "Name", requester npcData "Name", delivery point
        "DefaultName"), read from the engine's live text tables - see "display names" below.
        They are None when they cannot be read; nothing is ever translated here.
        "en" / "npc" are internal names derived from the asset / class name (always present).
        "money" is the raw Money field of the order = the BASE reward. It is NOT the payout the game
        shows (the HUD / order paper showed about 6% more, e.g. 1648 -> 1,746); do not display it as such.
        progress: optional callable(str), called while the (about 1 s) initial locate runs
        raises ProcessLookupError  if the game is not running
        raises OrderBoardNotFound  if the game runs but no order board exists (main menu / loading)
    A refresh after the first call costs a few milliseconds.
CLI:
    python live_reader.py            print the list as JSON (utf-8)
    python live_reader.py --watch    print again whenever it changes
    python live_reader.py --debug    also print how/where things were located + timings (stderr)
    python live_reader.py --world    force the UWorld fallback path (testing)
    python live_reader.py --fixed    force the fixed-layout fallback (testing)
"""
import ctypes
import json
import os
import re
import struct
import sys
import time
from ctypes import wintypes as wt

sys.dont_write_bytecode = True


def pretty_item(path):
    """Internal English name from the asset name: .../DA_VendorSweetCookies -> 'Sweet Cookies'."""
    name = re.sub(r"^DA_(Vendor)?", "", path.rsplit(".", 1)[-1])
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name)


def pretty_npc(sub):
    """Internal English name from the NPC class name: NPC_QuestVideoRental_C -> 'Video Rental'."""
    m = re.search(r"NPC_Quest([A-Za-z]+)_C", sub or "")
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", m.group(1)) if m else "?"


EXE = "FarmersDiary-Win64-Shipping.exe"
BOARD_CLASS = "BP_OrderBoard_C"
ACCEPTED_PROP = "AcceptedOrders"
RETRY_SECONDS = 4.0  # while there is no order board (main menu), look again at most this often
NAMES_TTL = 30.0     # resolved display names are re-read this often (the game language can change)

# layout observed on 2026-12-26 (three independent readers agreed); only used if reflection fails
_FIXED_ACCEPTED = 0x308
_FIXED_ORDER = (0x48, {"OrderGuid": 0x00, "IngredientData": 0x10, "OrderCollecter": 0x20, "DeliveryPoint": 0x28,
                       "RemainingHours": 0x30, "Money": 0x34, "XP": 0x38, "MinQuality": 0x40, "RandomOrder": 0x44})
_FIXED_ING = (0x10, {"Item": 0x00, "Quantity": 0x08})


class OrderBoardNotFound(RuntimeError):
    """The game is running but there is no order board object (main menu / still loading)."""


class _Stale(Exception):
    """Cached addresses are no longer valid -> locate again."""


# ------------------------------------------------------------------ read-only process access
_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_PROCESS_QUERY_INFORMATION, _PROCESS_VM_READ = 0x0400, 0x0010


class _PE32(ctypes.Structure):
    _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wt.DWORD), ("cntThreads", wt.DWORD),
                ("th32ParentProcessID", wt.DWORD), ("pcPriClassBase", ctypes.c_long), ("dwFlags", wt.DWORD),
                ("szExeFile", ctypes.c_wchar * 260)]


class _ME32(ctypes.Structure):
    _fields_ = [("dwSize", wt.DWORD), ("th32ModuleID", wt.DWORD), ("th32ProcessID", wt.DWORD),
                ("GlblcntUsage", wt.DWORD), ("ProccntUsage", wt.DWORD), ("modBaseAddr", ctypes.c_void_p),
                ("modBaseSize", wt.DWORD), ("hModule", wt.HMODULE), ("szModule", ctypes.c_wchar * 256),
                ("szExePath", ctypes.c_wchar * 260)]


_k32.CreateToolhelp32Snapshot.restype = wt.HANDLE
_k32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
_k32.Process32FirstW.argtypes = _k32.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(_PE32)]
_k32.Module32FirstW.argtypes = _k32.Module32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(_ME32)]
_k32.OpenProcess.restype = wt.HANDLE
_k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
_k32.CloseHandle.argtypes = [wt.HANDLE]
_k32.ReadProcessMemory.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
                                   ctypes.POINTER(ctypes.c_size_t)]
_k32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
_INVALID = wt.HANDLE(-1).value


def _find_pid(exe):
    snap = _k32.CreateToolhelp32Snapshot(0x2, 0)
    if snap == _INVALID:
        return None
    try:
        pe = _PE32()
        pe.dwSize = ctypes.sizeof(pe)
        ok = _k32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
            if pe.szExeFile.lower() == exe.lower():
                return pe.th32ProcessID
            ok = _k32.Process32NextW(snap, ctypes.byref(pe))
    finally:
        _k32.CloseHandle(snap)
    return None


def _module(pid, exe):
    snap = _INVALID
    for _ in range(50):
        snap = _k32.CreateToolhelp32Snapshot(0x8 | 0x10, pid)
        if snap != _INVALID or ctypes.get_last_error() != 24:  # ERROR_BAD_LENGTH -> retry
            break
    if snap == _INVALID:
        raise ProcessLookupError("cannot list modules of pid %d (error %d)" % (pid, ctypes.get_last_error()))
    try:
        me = _ME32()
        me.dwSize = ctypes.sizeof(me)
        ok = _k32.Module32FirstW(snap, ctypes.byref(me))
        while ok:
            if me.szModule.lower() == exe.lower():
                return me.modBaseAddr, me.modBaseSize
            ok = _k32.Module32NextW(snap, ctypes.byref(me))
    finally:
        _k32.CloseHandle(snap)
    raise ProcessLookupError("main module not found in pid %d" % pid)


class _Proc:
    def __init__(self, exe):
        self.pid = _find_pid(exe)
        if not self.pid:
            raise ProcessLookupError(exe + " is not running")
        self.h = _k32.OpenProcess(_PROCESS_QUERY_INFORMATION | _PROCESS_VM_READ, False, self.pid)
        if not self.h:
            raise ProcessLookupError("OpenProcess(%d) failed, error %d" % (self.pid, ctypes.get_last_error()))
        try:
            self.base, self.size = _module(self.pid, exe)
        except Exception:
            self.close()
            raise

    def close(self):
        if self.h:
            _k32.CloseHandle(self.h)
            self.h = None

    def alive(self):
        code = wt.DWORD()
        return bool(self.h and _k32.GetExitCodeProcess(self.h, ctypes.byref(code)) and code.value == 259)

    def read(self, addr, n):
        """n bytes, or None if any part is unreadable."""
        if n <= 0 or not 0x10000 <= addr < 0x7FFFFFFF0000:
            return None
        buf = ctypes.create_string_buffer(n)
        got = ctypes.c_size_t()
        if _k32.ReadProcessMemory(self.h, ctypes.c_void_p(addr), buf, n, ctypes.byref(got)) and got.value == n:
            return buf.raw
        return None

    def u64(self, addr):
        d = self.read(addr, 8)
        return struct.unpack("<Q", d)[0] if d else 0


def _isptr(q):
    return 0x10000 <= q < 0x7FFFFFFF0000 and not q & 7


# ------------------------------------------------------------------ the reader
class LiveReader:
    # UObject layout (stable since UE4): flags@8, InternalIndex@0xC, Class@0x10, FName@0x18, Outer@0x20
    def __init__(self, debug=False, use_object_table=True, use_reflection=True):
        self.debug = debug
        self.use_object_table = use_object_table
        self.use_reflection = use_reflection
        self.progress = None
        self.p = None
        self._reset()

    def _log(self, *a):
        if self.debug and sys.stderr:
            print("[live_reader]", *a, file=sys.stderr)

    def _say(self, text):
        self._log(text)
        if self.progress:
            try:
                self.progress(text)
            except Exception:
                pass

    def _reset(self):
        if self.p:
            self.p.close()
        self.p = None
        self.ready = False
        self.names = {}
        self.info = {}
        self._names_reset()

    # ---------------------------------------------------------------- globals
    def _open(self):
        self.p = p = _Proc(EXE)
        hdr = p.read(p.base, 0x1000)
        if not hdr:
            raise ProcessLookupError("cannot read the game's memory")
        pe = struct.unpack_from("<I", hdr, 0x3C)[0]
        nsec, = struct.unpack_from("<H", hdr, pe + 6)
        opt, = struct.unpack_from("<H", hdr, pe + 20)
        self.sections = []
        for i in range(nsec):
            so = pe + 24 + opt + 40 * i
            vsize, va = struct.unpack_from("<II", hdr, so + 8)
            ch, = struct.unpack_from("<I", hdr, so + 36)
            if ch & 0x80000000 and ch & 0x40 and vsize >= 0x1000:  # writable initialised data
                self.sections.append((va, vsize))
        if not self.sections:
            raise _Stale("no writable data section")

    def _read_section(self, va, size):
        p, out = self.p, []
        for off in range(0, size, 0x100000):  # tolerate an unreadable page
            n = min(0x100000, size - off)
            out.append(p.read(p.base + va + off, n) or b"\0" * n)
        return b"".join(out)

    def _find_globals(self):
        p = self.p
        self.pool = self.gobj = None
        for va, vsize in self.sections:
            data = self._read_section(va, vsize)
            n = len(data) // 8
            qs = struct.unpack_from("<%dQ" % n, data)
            ds = struct.unpack_from("<%dI" % (n * 2), data)
            for i in range(n - 6):
                q = qs[i]
                # --- FNamePool: [u32 CurrentBlock][u32 ByteCursor][Blocks[0..CurrentBlock]] [0]
                if not self.pool and q and (q & 0xFFFFFFFF) < 8192 and (q >> 32) <= 0x100000:
                    cur = q & 0xFFFFFFFF
                    if (i + 2 + cur < n and _isptr(qs[i + 1]) and qs[i + 2 + cur] == 0
                            and all(_isptr(x) for x in qs[i + 1:i + 2 + cur])):
                        d = p.read(qs[i + 1], 8)
                        if d and d[2:6] == b"None" and struct.unpack_from("<H", d)[0] >> 6 == 4 and not d[0] & 1:
                            self.pool = p.base + va + i * 8  # address of CurrentBlock
                            self.info["FNamePool.CurrentBlock"] = "exe+0x%X" % (va + i * 8)
                # --- FUObjectArray: [Objects**] (opt. PreAllocated) + 4 ints (Num/Max/NumChunks/MaxChunks)
                if self.use_object_table and not self.gobj and _isptr(q) and not p.base <= q < p.base + p.size:
                    for skip in (1, 2):
                        a, b, c, d4 = ds[2 * (i + skip):2 * (i + skip) + 4]
                        for num, mx, nc, mxc in ((a, b, c, d4), (b, a, d4, c)):
                            if (1000 < num <= mx and 0 < nc <= mxc <= 4096 and mx == mxc * 65536
                                    and nc == (num + 65535) // 65536):
                                lay = self._check_objarray(q, nc)
                                if lay:
                                    self.gobj = (p.base + va + i * 8, 8 * skip, (a, b, c, d4) == (num, mx, nc, mxc))
                                    self.item_stride, self.item_obj = lay
                                    self.info["GUObjectArray.Objects"] = "exe+0x%X" % (va + i * 8)
                                    self.info["FUObjectItem"] = "stride %d, Object@+%d" % lay
                if self.pool and self.gobj:
                    return
        if not self.pool:
            raise _Stale("FNamePool not found")

    def _check_objarray(self, table, nchunks):
        p = self.p
        t = p.read(table, 8 * nchunks)
        if not t:
            return None
        chunks = struct.unpack("<%dQ" % nchunks, t)
        if not all(_isptr(c) for c in chunks):
            return None
        d = p.read(chunks[0], 0x140)
        if not d:
            return None
        for stride in (24, 16, 32, 40):
            for ooff in (8, 0, 16):
                good = 0
                for k in range(1, 6):  # index 0 can be special; 1..5 are engine objects that never die
                    o, = struct.unpack_from("<Q", d, k * stride + ooff)
                    h = p.read(o, 0x10) if _isptr(o) else None
                    if not h or struct.unpack_from("<I", h, 0xC)[0] != k:
                        break
                    good += 1
                if good == 5:
                    return stride, ooff
        return None

    # ---------------------------------------------------------------- names
    def _pool_blocks(self):
        d = self.p.read(self.pool, 8)
        if not d:
            raise _Stale("name pool unreadable")
        cur, cursor = struct.unpack("<II", d)
        t = self.p.read(self.pool + 8, 8 * (cur + 1))
        if not t or cur >= 8192:
            raise _Stale("name pool unreadable")
        return struct.unpack("<%dQ" % (cur + 1), t)

    def name(self, nid, number=0):
        s = self.names.get(nid)
        if s is None:
            blk, off = nid >> 16, (nid & 0xFFFF) * 2
            if blk >= len(self.blocks):
                self.blocks = self._pool_blocks()
            s = "?"
            if blk < len(self.blocks):
                d = self.p.read(self.blocks[blk] + off, 2)
                if d:
                    h, = struct.unpack("<H", d)
                    ln, wide = h >> 6, h & 1
                    raw = self.p.read(self.blocks[blk] + off + 2, ln * (2 if wide else 1)) if ln else b""
                    if raw is not None:
                        s = raw.decode("utf-16-le", "replace") if wide else raw.decode("latin-1")
            self.names[nid] = s
        return s if not number else "%s_%d" % (s, number - 1)

    def _name_ids(self, text):
        """All FNameEntryIds whose entry is exactly `text` (ASCII)."""
        raw, ids = text.encode("ascii"), set()
        for b, ptr in enumerate(self.blocks):
            d = self.p.read(ptr, 0x20000)
            if not d:  # last block may be only partly committed
                d = b"".join(self.p.read(ptr + o, 0x1000) or b"\0" * 0x1000 for o in range(0, 0x20000, 0x1000))
            i = d.find(raw)
            while i >= 0:
                if i >= 2 and not i & 1:
                    h, = struct.unpack_from("<H", d, i - 2)
                    if h >> 6 == len(raw) and not h & 1:
                        ids.add((b << 16) | ((i - 2) >> 1))
                i = d.find(raw, i + 1)
        return ids

    # ---------------------------------------------------------------- objects
    def _objarray(self):
        addr, cnt_off, num_first = self.gobj
        d = self.p.read(addr, cnt_off + 16)
        if not d:
            raise _Stale("object array unreadable")
        table, = struct.unpack_from("<Q", d)
        a, b, c, d4 = struct.unpack_from("<4I", d, cnt_off)
        num, nc = (a, c) if num_first else (b, d4)
        if not _isptr(table) or not 0 < nc <= 4096 or nc != (num + 65535) // 65536:
            raise _Stale("object array header changed")
        return table, num, nc

    def _item_object(self, index):
        table, num, nc = self._objarray()
        if not 0 <= index < num:
            return 0
        chunk = self.p.u64(table + 8 * (index >> 16))
        return self.p.u64(chunk + (index & 0xFFFF) * self.item_stride + self.item_obj) if chunk else 0

    def _all_objects(self):
        """[(addr, flags, index, class, name_id, name_number, outer)] for every live UObject."""
        p = self.p
        table, num, nc = self._objarray()
        t = p.read(table, 8 * nc)
        if not t:
            raise _Stale("chunk table unreadable")
        addrs = []
        for ci, chunk in enumerate(struct.unpack("<%dQ" % nc, t)):
            cnt = min(65536, num - ci * 65536)
            d = p.read(chunk, cnt * self.item_stride)
            if not d:
                continue
            addrs += [q for q, in struct.iter_unpack("<Q", d[self.item_obj:] + b"\0" * self.item_obj)][::self.item_stride // 8]
        out = []
        unpack = struct.Struct("<QIIQIIQ").unpack
        for o in addrs:
            if o:
                h = p.read(o, 0x28)
                if h:
                    out.append((o,) + unpack(h)[1:])
        return out

    def _header(self, o):
        h = self.p.read(o, 0x28) if _isptr(o) else None
        return struct.unpack("<QIIQIIQ", h) if h else None  # vtable, flags, index, class, name, number, outer

    def obj_name(self, o):
        h = self._header(o)
        return self.name(h[4], h[5]) if h else ""

    def obj_path(self, o):
        """'/Game/Pkg/Asset.Asset' style path (outermost first; ':' not used, like the save file)."""
        parts = []
        while o and len(parts) < 16:
            h = self._header(o)
            if not h:
                break
            parts.append(self.name(h[4], h[5]))
            o = h[6]
        return ".".join(reversed(parts))

    # ---------------------------------------------------------------- reflection
    def _calibrate(self, cls, known_names):
        """Find UStruct::ChildProperties and FField::Next / FField::NamePrivate offsets by walking
        candidate chains until one contains all `known_names` (name ids)."""
        p = self.p
        body = p.read(cls, 0x100)
        if not body:
            raise _Stale("class unreadable")
        for cp in [0x50] + list(range(0x30, 0xC0, 8)):
            first, = struct.unpack_from("<Q", body, cp)
            if not _isptr(first):
                continue
            for nxt in (0x18, 0x20, 0x10, 0x28, 0x30):
                for nam in (0x20, 0x28, 0x18, 0x30, 0x38):
                    if nam == nxt:
                        continue
                    seen, f, steps = set(), first, 0
                    while _isptr(f) and steps < 4000:
                        d = p.read(f, 0x40)
                        if not d:
                            break
                        seen.add(struct.unpack_from("<I", d, nam)[0])
                        f, = struct.unpack_from("<Q", d, nxt)
                        steps += 1
                    if steps > 1 and all(seen & ids for ids in known_names):
                        return cp, nxt, nam
        raise _Stale("reflection layout not recognised")

    def _fields(self, struct_addr):
        """[(name, raw 0x90 bytes of the FProperty, its address)] of one UStruct (own properties only)."""
        out, f = [], self.p.u64(struct_addr + self.o_child)
        while _isptr(f) and len(out) < 4000:
            d = self.p.read(f, 0x90)
            if not d:
                break
            nid, num = struct.unpack_from("<II", d, self.o_fname)
            out.append((self.name(nid, num), d, f))
            f, = struct.unpack_from("<Q", d, self.o_fnext)
        return out

    def _calibrate_property(self, fields, struct_size):
        """Find FProperty::ElementSize and ::Offset_Internal: the only pair of int32 slots for which
        the properties tile the struct in declaration order."""
        best = None
        for es in (0x34, 0x30, 0x38, 0x3C, 0x40):
            for of in (0x44, 0x4C, 0x40, 0x48, 0x50, 0x54, 0x3C):
                if es == of:
                    continue
                prev_end, ok = None, True
                for _, d, _a in fields:
                    size, = struct.unpack_from("<i", d, es)
                    off, = struct.unpack_from("<i", d, of)
                    if not (0 < size <= 0x10000 and 0 <= off and off + size <= struct_size + 8):
                        ok = False
                        break
                    if prev_end is not None and not prev_end <= off <= prev_end + 16:
                        ok = False
                        break
                    prev_end = off + size
                if ok and len(fields) >= 2:
                    best = (es, of)
                    break
            if best:
                break
        if not best:
            raise _Stale("FProperty layout not recognised")
        return best

    def _linked(self, d, test):
        """First pointer inside an FProperty blob (after the common header) for which test(ptr) is truthy."""
        for off in range(0x60, 0x90, 8):
            q, = struct.unpack_from("<Q", d, off)
            if _isptr(q):
                r = test(q)
                if r:
                    return q
        return 0

    def _struct_layout(self, ustruct):
        """{clean field name: (offset, size, raw, address)} with the Blueprint '_12_GUID' suffix stripped."""
        out = {}
        for name, d, addr in self._fields(ustruct):
            clean = re.sub(r"_\d+_[0-9A-F]{32}$", "", name)
            out[clean] = (struct.unpack_from("<i", d, self.o_poff)[0], struct.unpack_from("<i", d, self.o_psize)[0], d, addr)
        return out

    def _is_ustruct(self, q):
        """True if q is a UObject whose own class is a struct-ish class (UserDefinedStruct/ScriptStruct)."""
        h = self._header(q)
        if not h or not _isptr(h[3]):
            return False
        return "Struct" in self.obj_name(h[3])

    def _array_inner_struct(self, prop_blob, prop_addr):
        """ArrayProperty -> (inner element size, UScriptStruct* of the element).
        The Inner property is the FField linked from the array property whose Owner is that property."""
        def owned(q):
            d = self.p.read(q, 0x28)
            return bool(d) and any(v & ~1 == prop_addr for v in struct.unpack_from("<4Q", d, 8))
        inner = self._linked(prop_blob, owned)
        d = self.p.read(inner, 0x90) if inner else None
        if not d:
            raise _Stale("array inner property not found")
        st = self._linked(d, self._is_ustruct)
        if not st:
            raise _Stale("array element struct not found")
        return struct.unpack_from("<i", d, self.o_psize)[0], st

    # ---------------------------------------------------------------- fallback: UWorld walk
    def _strict(self, o):
        """Object header, but only if the vtable lies inside the game image (for untrusted pointers)."""
        h = self._header(o)
        if h and self.p.base <= h[0] < self.p.base + self.p.size and _isptr(h[3]):
            return h
        return None

    def _boards_via_world(self):
        """[(addr, header)] of BP_OrderBoard_C actors found through GWorld-like pointers in .data."""
        p, seen, out = self.p, set(), []
        for va, vsize in self.sections:
            data = self._read_section(va, vsize)
            for q in set(struct.unpack_from("<%dQ" % (len(data) // 8), data)):
                if not _isptr(q) or p.base <= q < p.base + p.size:
                    continue
                h = self._strict(q)
                if not h or self.obj_name(h[3]) != "World":
                    continue
                level = 0
                for name, d, _a in self._fields(h[3]):
                    if name == "PersistentLevel":
                        level = p.u64(q + struct.unpack_from("<i", d, self.o_poff)[0])
                if not level or not self._strict(level) or level in seen:
                    continue
                seen.add(level)
                for a in self._level_actors(level):
                    ah = self._strict(a)
                    if ah and not ah[1] & 0x10 and self.obj_name(ah[3]) == BOARD_CLASS:
                        out.append((a, ah))
        return out

    def _level_actors(self, level):
        """ULevel::Actors is not reflected: the largest TArray inside the level object whose
        (sampled) elements are UObjects with Outer == level."""
        p = self.p
        raw = p.read(level, 0x400) or p.read(level, 0x200)
        if not raw:
            return []
        best = []
        for o in range(0x28, len(raw) - 15, 8):
            ptr, num, mx = struct.unpack_from("<Qii", raw, o)
            if not (16 <= num <= mx <= 2000000 and _isptr(ptr)) or num <= len(best):
                continue
            arr = p.read(ptr, num * 8)
            if not arr:
                continue
            ptrs = struct.unpack("<%dQ" % num, arr)
            ok = tested = 0
            for a in ptrs[::max(1, num // 24)]:
                if a:
                    tested += 1
                    h = self._strict(a)
                    ok += bool(h and h[6] == level)
            if tested >= 4 and ok * 10 >= tested * 9:
                best = [a for a in ptrs if a]
        return best

    def _fixed_layout(self):
        self.off_accepted = _FIXED_ACCEPTED
        self.order_size, self.ing_size = _FIXED_ORDER[0], _FIXED_ING[0]
        self.order = {k: (v, 0, None, 0) for k, v in _FIXED_ORDER[1].items()}
        self.ing = {k: (v, 0, None, 0) for k, v in _FIXED_ING[1].items()}

    # ---------------------------------------------------------------- locate
    def _locate(self):
        t0 = time.time()
        if not self.p or not self.p.alive():
            self._reset()
            self._say("게임 프로세스 여는 중")
            self._open()
        self.names, self.info = {}, {}
        self.o_child, self.o_fnext, self.o_fname, self.o_psize, self.o_poff = 0x50, 0x18, 0x20, 0x34, 0x44
        self._say("엔진 전역 테이블 찾는 중")
        self._find_globals()
        self.blocks = self._pool_blocks()
        ids = {n: self._name_ids(n) for n in (BOARD_CLASS, ACCEPTED_PROP, "AvailableOrders")}
        if not ids[BOARD_CLASS]:
            raise OrderBoardNotFound("the order board class is not loaded yet (main menu?)")
        t1 = time.time()
        self._say("주문 게시판 찾는 중")
        if self.gobj:
            objs = self._all_objects()
            classes = [o for o in objs if o[4] in ids[BOARD_CLASS] and o[5] == 0
                       and "Class" in self.obj_name(o[3])]
            if not classes:
                raise OrderBoardNotFound("class %s is not loaded (main menu?)" % BOARD_CLASS)
            self.cls = classes[0][0]
            # live instance: object of that class, not the class default object (RF_ClassDefaultObject = 0x10)
            inst = [o for o in objs if o[3] == self.cls and not o[1] & 0x10]
            if not inst:
                raise OrderBoardNotFound("no %s instance in the world (main menu / loading)" % BOARD_CLASS)
            if len(inst) > 1:  # prefer the one placed in a level
                inst.sort(key=lambda o: (self.obj_name(o[6]) != "PersistentLevel", -o[2]))
            self.board, self.board_index, self.board_name = inst[0][0], inst[0][2], (inst[0][4], inst[0][5])
            how = "object table (%d objects)" % len(objs)
            self._names_reset()
            self._collect_string_tables(objs)
        else:
            boards = self._boards_via_world()
            if not boards:
                raise OrderBoardNotFound("no %s actor in the loaded world (main menu / loading)" % BOARD_CLASS)
            boards.sort(key=lambda b: self.obj_name(b[1][6]) != "PersistentLevel")
            self.board, h = boards[0]
            self.cls, self.board_index, self.board_name = h[3], h[2], (h[4], h[5])
            how = "UWorld walk"
            self._names_reset()
        self.board_outer = self._header(self.board)[6]
        t2 = time.time()

        # reflection: member offsets of UStruct/FField/FProperty, then the data layout itself
        self._say("데이터 구조 확인 중")
        try:
            if not self.use_reflection:
                raise _Stale("reflection disabled")
            self._reflect(ids)
            layout = "reflection"
        except (_Stale, struct.error, KeyError, IndexError, TypeError) as e:
            self._log("reflection failed (%s) -> fixed layout" % e)
            self._fixed_layout()
            layout = "fixed fallback (%s)" % e
        self.ready = True
        self.info.update({
            "pid": self.p.pid, "found via": how, "layout": layout,
            "board": "%s @ 0x%X (index %d)" % (self.obj_path(self.board), self.board, self.board_index),
            "UStruct.ChildProperties": hex(self.o_child), "FField.Next": hex(self.o_fnext),
            "FField.NamePrivate": hex(self.o_fname), "FProperty.ElementSize": hex(self.o_psize),
            "FProperty.Offset_Internal": hex(self.o_poff),
            "%s.%s" % (BOARD_CLASS, ACCEPTED_PROP): hex(self.off_accepted),
            "order struct": "size 0x%X %s" % (self.order_size, {k: hex(v[0]) for k, v in self.order.items()}),
            "ingredient struct": "size 0x%X %s" % (self.ing_size, {k: hex(v[0]) for k, v in self.ing.items()}),
            "locate_seconds": {"globals+names": round(t1 - t0, 3), "find board": round(t2 - t1, 3),
                               "layout": round(time.time() - t2, 3)},
        })
        self._log(json.dumps(self.info, indent=1))

    # ---------------------------------------------------------------- display names (game's own text)
    # Layouts of this UE 5.8 build (found empirically 2026-12-26). Every step is validated and gives
    # None - never a guess - when it does not fit:
    #   FText               {TextData*, uint32 flags}; TextData: +0 vtable, +8 refcount, +0x10 revision
    #     string-table text +0x18 RefData*: +8 FName TableId, +0x10 uint32 Key,
    #                       +0x18 FStringTableEntry* and +0x28 display-string* (both null until shown once)
    #     plain text        +0x18 FTextId {uint32 namespace, uint32 key}, +0x20 FString source,
    #                       +0x30 display-string*
    #   display string      +8 FString (UTF-16)
    #   UStringTable        +0x28 FStringTable*;  FStringTable: +0x14 namespace, +0x18 TSparseArray of
    #                       0x20-byte {+0 Key, +8 FStringTableEntry*, +0x10 refcount block}
    #   FStringTableEntry   +0x10 FString source, +0x20 FTextId
    #   live display map    TMap<FTextId, {display-string*, ...}> in the exe's data: TSparseArray header
    #                       {Data, Num, Max}, alloc bits @+0x20 (NumBits == Num @+0x28), hash @+0x40
    #                       (size 2^n @+0x48); 0x20-byte elements {+0 ns, +4 key, +8 display-string*}
    def _names_reset(self):
        self._nm = {}             # (kind, object address, check) -> display name or None
        self._nm_time = 0.0
        self._nm_props = {}       # (class, property, type) -> (offset, size) or None
        self._nm_tables = {}      # TableId -> FStringTable address
        self._nm_keys = {}        # FStringTable address -> (namespace, {key: entry address})
        self._nm_disp = None      # {(namespace, key): display-string address}; None = not loaded
        self._nm_disp_hdr = 0     # address of the map's TSparseArray header (kept between reloads)
        self._nm_super = None     # UStruct::SuperStruct offset; 0 = could not be calibrated
        self._nm_stats = {"table": 0, "cached": 0, "source": 0, "agree": 0, "differ": 0, "none": 0}

    def _collect_string_tables(self, objs):
        cls_is = {}
        for o in objs:
            c = o[3]
            if c not in cls_is:
                cls_is[c] = self.obj_name(c) == "StringTable"
            if cls_is[c] and not o[1] & 0x10:
                tbl = self.p.u64(o[0] + 0x28)
                if _isptr(tbl):
                    self._nm_tables[self.obj_path(o[0])] = tbl
        self.info["string tables"] = len(self._nm_tables)

    def _fstring(self, d, off=0):
        """FString {TCHAR*, int32 Num, int32 Max} inside blob d -> str, or None if it is not one."""
        if not d or len(d) < off + 16:
            return None
        ptr, num, mx = struct.unpack_from("<Qii", d, off)
        if num == 0 and mx >= 0 and (ptr == 0 or _isptr(ptr)):
            return ""
        if not (0 < num <= mx and num <= 8192 and _isptr(ptr & ~1) and not ptr & 1):
            return None
        raw = self.p.read(ptr, num * 2)
        if not raw or raw[-2:] != b"\0\0":
            return None
        try:
            s = raw[:-2].decode("utf-16-le")
        except UnicodeDecodeError:
            return None
        return None if "\0" in s else s

    def _display_string(self, addr):
        return self._fstring(self.p.read(addr + 8, 16)) if _isptr(addr) else None

    def _super_offset(self):
        """UStruct::SuperStruct offset: the one that leads from the order board class to Actor and Object."""
        if self._nm_super is None:
            self._nm_super = 0
            for off in [0x40] + [x for x in range(0x28, 0x70, 8) if x not in (0x40, self.o_child)]:
                c, seen = self.cls, []
                while len(seen) < 32:
                    c = self.p.u64(c + off)
                    if not _isptr(c):
                        break
                    seen.append(self.obj_name(c))
                    if seen[-1] == "Object":
                        break
                if seen and seen[-1] == "Object" and "Actor" in seen:
                    self._nm_super = off
                    break
            self.info["UStruct.SuperStruct"] = hex(self._nm_super) if self._nm_super else "not found"
        return self._nm_super

    def _prop(self, cls, name, type_name):
        """(offset, size) of property `name` (FFieldClass `type_name`) of class `cls` or a super class."""
        key = (cls, name, type_name)
        if key not in self._nm_props:
            found, sup, c, depth = None, self._super_offset(), cls, 0
            while sup and _isptr(c) and depth < 32 and not found:
                for n, d, _a in self._fields(c):
                    if n == name or (n.startswith(name + "_") and re.match(r"_\d+_[0-9A-F]{32}$", n[len(name):])):
                        fc, = struct.unpack_from("<Q", d, 8)  # FField::ClassPrivate -> FFieldClass (FName @+8)
                        t = self.p.read(fc + 8, 4) if _isptr(fc) else None
                        if t and self.name(struct.unpack("<I", t)[0]) == type_name:
                            found = (struct.unpack_from("<i", d, self.o_poff)[0],
                                     struct.unpack_from("<i", d, self.o_psize)[0])
                            break
                c, depth = self.p.u64(c + sup), depth + 1
            self._nm_props[key] = found
        return self._nm_props[key]

    def _display_header(self, d):
        """TSparseArray/TSet header of a display-string map candidate -> (data, num, hash size) or None."""
        q = struct.unpack_from("<10Q", d)
        num, mx, hs = q[1] & 0xFFFFFFFF, q[1] >> 32, q[9] & 0xFFFFFFFF
        if (_isptr(q[0]) and 2000 <= num <= mx <= 5000000 and (q[5] & 0xFFFFFFFF) == num and _isptr(q[4])
                and _isptr(q[8]) and hs >= 16 and not hs & (hs - 1)):
            return q[0], num, hs
        return None

    def _display_map(self):
        """{(namespace, key): display-string address} - what the game renders from right now."""
        if self._nm_disp is not None:
            return self._nm_disp
        p, t0, best = self.p, time.time(), None
        d = p.read(self._nm_disp_hdr, 0x50) if self._nm_disp_hdr else None
        hdr = self._display_header(d) if d else None
        if hdr:
            best = hdr
        else:  # structural scan: the biggest such map whose first elements point at real strings
            self._nm_disp_hdr = 0
            for va, vsize in self.sections:
                data = self._read_section(va, vsize)
                n = len(data) // 8
                qs = struct.unpack_from("<%dQ" % n, data)
                lo, hi = p.base, p.base + p.size
                for i in range(n - 10):
                    q = qs[i]
                    if q < 0x10000 or q & 7 or lo <= q < hi or q >= 0x7FFFFFFF0000:
                        continue
                    num = qs[i + 1] & 0xFFFFFFFF
                    if num < 2000 or (qs[i + 5] & 0xFFFFFFFF) != num or (best and num <= best[1]):
                        continue
                    hdr = self._display_header(data[i * 8:i * 8 + 0x50])
                    head = p.read(hdr[0], 0x20 * 24) if hdr else None
                    if not head:
                        continue
                    ok = sum(1 for _ns, _k, ds, _r, _h, _nx, hidx in struct.iter_unpack("<IIQIIiI", head)
                             if hidx < hdr[2] and self._display_string(ds))
                    if ok >= 22:
                        best, self._nm_disp_hdr = hdr, p.base + va + i * 8
        table = {}
        if best:
            raw = p.read(best[0], best[1] * 0x20) or b""
            for ns, key, ds, _r, _h, _nx, _hi in struct.iter_unpack("<IIQIIiI", raw):
                if ds and not ds & 7:
                    table[(ns, key)] = ds
        self.info["display-string map"] = ("exe+0x%X, %d entries, %.3fs" % (
            self._nm_disp_hdr - p.base, len(table), time.time() - t0)) if table else "not found"
        self._nm_disp = table
        return table

    def _table_keys(self, tbl):
        if tbl not in self._nm_keys:
            ns, keys = None, {}
            d = self.p.read(tbl + 0x10, 0x18)
            if d:
                ns, = struct.unpack_from("<I", d, 4)
                data, num, mx = struct.unpack_from("<Qii", d, 8)
                if 0 < num <= mx <= 1000000 and _isptr(data):
                    for key, _pad, ent, ctrl, _nx, _hi in struct.iter_unpack("<IIQQiI", self.p.read(data, num * 0x20) or b""):
                        if _isptr(ent) and _isptr(ctrl):
                            keys[key] = ent
            self._nm_keys[tbl] = (ns, keys)
        return self._nm_keys[tbl]

    def _table_entry(self, ent):
        """FStringTableEntry -> (source string, FTextId) or (None, None)."""
        d = self.p.read(ent, 0x28) if _isptr(ent) else None
        if not d:
            return None, None
        src = self._fstring(d, 0x10)
        return (src, struct.unpack_from("<II", d, 0x20)) if src is not None else (None, None)

    def _ftext(self, addr):
        """The string the game displays for the FText at addr (current language), or None."""
        td = self.p.u64(addr)
        d = self.p.read(td, 0x38) if _isptr(td) else None
        if not d:
            return None
        src = textid = cached = None
        q, = struct.unpack_from("<Q", d, 0x18)
        rd = self.p.read(q, 0x30) if _isptr(q) else None
        kind = None
        if rd:  # string-table text?
            nid, num, key = struct.unpack_from("<III", rd, 8)
            tid = self.name(nid, num) if (nid >> 16) < len(self.blocks) else ""
            if tid in self._nm_tables or tid.startswith("/"):
                kind = "table"
                ent_cached, ds_cached = struct.unpack_from("<Q", rd, 0x18)[0], struct.unpack_from("<Q", rd, 0x28)[0]
                cached = self._display_string(ds_cached)
                tbl = self._nm_tables.get(tid)
                if tbl:
                    keys = self._table_keys(tbl)[1]
                    if key in keys:
                        src, textid = self._table_entry(keys[key])
                if src is None:
                    src, textid = self._table_entry(ent_cached)
        if kind is None:  # plain text
            src = self._fstring(d, 0x20)
            if src is None:
                return None
            textid = struct.unpack_from("<II", d, 0x18)
            cached = self._display_string(struct.unpack_from("<Q", d, 0x30)[0])
        disp, st = self._display_map(), self._nm_stats
        live = self._display_string(disp.get(textid, 0)) if textid else None
        if live is not None:
            st["table"] += 1
            if cached is not None:
                st["agree" if cached == live else "differ"] += 1
            return live
        if cached is not None:  # the string the game rendered last for this very text
            st["cached"] += 1
            return cached
        if src is not None and disp and textid:  # no translation entry: the engine shows the source text
            st["source"] += 1
            return src
        return None

    def _display_name(self, kind, obj, check):
        """Display name of an order item ("item"), requester actor ("npc") or delivery point ("place"),
        cached per object; None when it cannot be read. Never raises."""
        now = time.time()
        if now - self._nm_time > NAMES_TTL:  # re-read everything now and then: the language can change
            self._nm, self._nm_disp, self._nm_time = {}, None, now
        key = (kind, obj, check)
        if key in self._nm:
            return self._nm[key]
        name = None
        try:
            h = self._header(obj)
            if h and kind == "npc":  # actor.npcData -> BP_NPCData_C asset (DA_Eddie ...) .Name
                pr = self._prop(h[3], "npcData", "ObjectProperty")
                obj = self.p.u64(obj + pr[0]) if pr and pr[1] == 8 else 0
                h = self._header(obj)
            if h:
                pr = self._prop(h[3], "DefaultName" if kind == "place" else "Name", "TextProperty")
                if pr and pr[1] == 16:
                    name = self._ftext(obj + pr[0])
        except (struct.error, TypeError, IndexError, KeyError, ValueError, UnicodeError):
            name = None
        if not name or not name.strip():
            name = None
            self._nm_stats["none"] += 1
        self._nm[key] = name
        return name

    def _reflect(self, ids):
        self.o_child, self.o_fnext, self.o_fname = self._calibrate(
            self.cls, [ids[ACCEPTED_PROP], ids["AvailableOrders"]])
        fields = self._fields(self.cls)
        self.o_psize, self.o_poff = self._calibrate_property(fields, 0x100000)
        cls_layout = self._struct_layout(self.cls)
        if ACCEPTED_PROP not in cls_layout:
            raise _Stale("property %s missing" % ACCEPTED_PROP)
        off_accepted, arr_size, blob, paddr = cls_layout[ACCEPTED_PROP]
        if arr_size != 16:
            raise _Stale("%s is not a TArray" % ACCEPTED_PROP)
        order_size, order_struct = self._array_inner_struct(blob, paddr)
        order = self._struct_layout(order_struct)
        need = ("OrderGuid", "IngredientData", "OrderCollecter", "RemainingHours", "Money", "MinQuality")
        if any(k not in order for k in need):
            raise _Stale("order struct fields missing: %s" % sorted(order))
        ing_size, ing_struct = self._array_inner_struct(*order["IngredientData"][2:4])
        ing = self._struct_layout(ing_struct)
        if "Item" not in ing or "Quantity" not in ing:
            raise _Stale("ingredient struct fields missing: %s" % sorted(ing))
        if not (0x30 <= order_size <= 0x400 and 0xC <= ing_size <= 0x100):
            raise _Stale("implausible element sizes")
        self.off_accepted, self.order_size, self.order, self.ing_size, self.ing = (
            off_accepted, order_size, order, ing_size, ing)

    # ---------------------------------------------------------------- read
    def _tarray(self, addr, elem_size, limit):
        d = self.p.read(addr, 16)
        if not d:
            raise _Stale("array header unreadable")
        ptr, num, cap = struct.unpack("<Qii", d)
        if num == 0:
            return b""
        if not (0 < num <= cap <= limit and _isptr(ptr)):
            raise _Stale("array header implausible (%x, %d, %d)" % (ptr, num, cap))
        data = self.p.read(ptr, num * elem_size)
        if data is None:
            raise _Stale("array data unreadable")
        return data

    def _read_once(self):
        p = self.p
        # still the same board object? (object slot, class and name must all still match)
        h = self._header(self.board)
        if (not h or h[3] != self.cls or (h[4], h[5]) != self.board_name or h[2] != self.board_index
                or h[6] != self.board_outer or h[1] & 0x10):
            raise _Stale("order board object is gone")
        if self.gobj:
            if self._item_object(self.board_index) != self.board:
                raise _Stale("order board object is gone")
        else:  # no object table: the owning level must still be a live Level object
            lh = self._strict(h[6])
            if not lh or self.obj_name(lh[3]) != "Level":
                raise _Stale("order board's level is gone")
        o = self.order
        orders = []
        data = self._tarray(self.board + self.off_accepted, self.order_size, 4096)
        for i in range(0, len(data), self.order_size):
            rec = data[i:i + self.order_size]
            i32 = lambda key: struct.unpack_from("<i", rec, o[key][0])[0]
            ptr = lambda key: struct.unpack_from("<Q", rec, o[key][0])[0]
            items = []
            ing = self._tarray_inline(rec, o["IngredientData"][0], self.ing_size, 256)
            for j in range(0, len(ing), self.ing_size):
                item, = struct.unpack_from("<Q", ing, j + self.ing["Item"][0])
                qty, = struct.unpack_from("<i", ing, j + self.ing["Quantity"][0])
                path = self.obj_path(item) if item else ""
                if not item or not path.startswith("/") or "." not in path:
                    raise _Stale("ingredient item is not an asset")
                if not 0 <= qty <= 1000000:
                    raise _Stale("implausible quantity %d" % qty)
                items.append({"en": pretty_item(path), "name": self._display_name("item", item, path),
                              "qty": qty, "path": path})
            hours, minq = i32("RemainingHours"), i32("MinQuality")
            if not (-1 <= hours <= 1000000 and 0 <= minq <= 100000):
                raise _Stale("implausible order values")
            npc_obj = ptr("OrderCollecter")
            hh = self._header(npc_obj) if npc_obj else None
            npc_class = self.obj_name(hh[3]) if hh else None
            # class name first: some instances are named after the base class (NPC_QuestBase_C_3 is a
            # NPC_QuestWendellsPlace_C), so the instance name would give "Base"
            npc = pretty_npc(npc_class)
            if npc == "?" and npc_obj:
                npc = pretty_npc(self.obj_name(npc_obj))
            place_obj = ptr("DeliveryPoint") if "DeliveryPoint" in o else 0
            orders.append({
                "guid": rec[o["OrderGuid"][0]:o["OrderGuid"][0] + 16].hex(),
                "npc": npc,
                "npc_name": self._display_name("npc", npc_obj, npc_class) if hh else None,
                "npc_class": npc_class,
                "place_name": self._display_name("place", place_obj, None) if place_obj else None,
                "hours": hours,
                "money": i32("Money"),
                "min_quality": minq,
                "items": items,
            })
        return orders

    def _tarray_inline(self, rec, off, elem_size, limit):
        ptr, num, cap = struct.unpack_from("<Qii", rec, off)
        if num == 0:
            return b""
        if not (0 < num <= cap <= limit and _isptr(ptr)):
            raise _Stale("inner array implausible")
        data = self.p.read(ptr, num * elem_size)
        if data is None:
            raise _Stale("inner array unreadable")
        return data

    def read_orders(self):
        last = None
        for attempt in range(4):
            try:
                if not self.ready or not self.p or not self.p.alive():
                    self.ready = False
                    self._locate()
                # two identical consecutive reads = not torn by the game thread mutating the array
                a = self._read_once()
                b = self._read_once()
                if a == b:
                    return a
                last = _Stale("data changed while reading")
            except _Stale as e:
                last = e
                self._log("stale:", e)
                self.ready = False
                if self.p and not self.p.alive():
                    self._reset()
                elif attempt:
                    time.sleep(0.2)
        if _find_pid(EXE) is None:
            raise ProcessLookupError(EXE + " is not running")
        raise OrderBoardNotFound("could not read the order board: %s" % last)


_reader = None
_no_board = (0.0, None)  # (time, exception) of the last "no order board" result


def read_orders(progress=None):
    """Accepted orders of the running game (see module docstring). Located addresses are kept
    between calls, so only the first call (and a call after the world changed) is slow (~1 s)."""
    global _reader, _no_board
    if _reader is None:
        _reader = LiveReader()
    if _no_board[1] is not None and time.time() - _no_board[0] < RETRY_SECONDS:
        if _find_pid(EXE) is None:
            raise ProcessLookupError(EXE + " is not running")
        raise _no_board[1]
    _reader.progress = progress
    try:
        out = _reader.read_orders()
        _no_board = (0.0, None)
        return out
    except OrderBoardNotFound as e:
        _no_board = (time.time(), e)
        raise
    finally:
        _reader.progress = None


def close():
    """Release the (read-only) process handle."""
    global _reader
    if _reader is not None:
        _reader._reset()
    _reader = None


def main():
    global _reader
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    _reader = LiveReader(debug="--debug" in sys.argv, use_object_table="--world" not in sys.argv,
                         use_reflection="--fixed" not in sys.argv)
    try:
        if "--watch" in sys.argv:
            prev = None
            while True:
                try:
                    cur = read_orders()
                except OrderBoardNotFound as e:
                    cur = {"error": str(e)}
                if cur != prev:
                    print(json.dumps(cur, ensure_ascii=False), flush=True)
                    prev = cur
                time.sleep(1)
        t = time.time()
        orders = read_orders()
        first = time.time() - t
        if "--debug" in sys.argv:
            ts = []
            for _ in range(50):
                t = time.time()
                read_orders()
                ts.append(time.time() - t)
            print("[live_reader] first call %.3fs, refresh avg %.4fs max %.4fs (50 calls)"
                  % (first, sum(ts) / len(ts), max(ts)), file=sys.stderr)
        print(json.dumps(orders, ensure_ascii=False, indent=2))
    except ProcessLookupError as e:
        print(json.dumps({"error": "not_running", "detail": str(e)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(2)
    except OrderBoardNotFound as e:
        print(json.dumps({"error": "no_order_board", "detail": str(e)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(3)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
