# -*- coding: utf-8 -*-
"""Farmer's Diary - stock reader: how many units of each item physically exist on the farm.

READ-ONLY. Works on top of live_reader.LiveReader and shares its process handle
(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, ReadProcessMemory only). Nothing is written to the
game, no window is opened, nothing is installed. Python standard library only.

    read_stock(reader=None) -> {"complete": bool, "local_player_known": bool,
                                "items": {asset_path: {"have_total", "pockets_local", "storage",
                                          "in_machines", "loose_on_farm", "on_delivery_points",
                                          "other_players", "on_vehicles", "other",
                                          "far_last_seen", "partial", "unplaced",
                                          "settling"}}}
    info(reader=None)       -> diagnostics of the last pass (counters, timings, raw totals)
    StockError              -> no trustworthy result can be produced right now
    ProcessLookupError      -> the game is not running

asset_path is the same string as the "path" of live_reader.read_orders() items (the vendor data
asset an order asks for); things no order can ask for are keyed by their own asset path.

What is counted
  * every live actor derived from BP_Item_C (ItemInfo {CoreInfo, Quantity}) and
  * every occupied slot of every live BP_Crate_C (ArrayCollectedItemInfo + Bool_SlotsAsRelevant;
    crate contents are not actors).
  One actor / one crate slot = one order unit (pack, bottle, jar, pastry ...). A partly used
  container still counts as 1 and is reported in "partial".
  The game has no per-item ownership: the stock is the shared stock of the whole farm.

Where (the parts add up to have_total)
  pockets_local       carried by the local player (pockets, hands, contents of a carried crate)
  storage             in a fridge or on a storage shelf (also crates there)
  in_machines         slotted into a production bench (oven, fry station, press ...): may be used up
  loose_on_farm       lying free within 150 m of the order board (also crates there)
  on_delivery_points  lying inside the box of a delivery point
  other_players       carried by another player
  on_vehicles         loaded on a vehicle / trailer
  other               attached to anything else, or lying free somewhere else
Never in have_total
  * shop stock: ONLY what the game itself marks (OwningVendor / ReplicatedOwningVendor / OnTheShelf)
  * units farther than 150 m from the local player: the game does not send a client updates for
    them, the local copy is "as last seen"                                    -> far_last_seen
  * untouched shop displays the game has not marked (a client only gets the marks of shops it has
    been near): an item ACTOR - never a crate - that the map placed on a shop shelf
    (RF_WasLoaded, ShelfIndex >= 0), lies unattached within 40 m of a vendor, outside every
    delivery box, and has not moved since this reader first saw it. As soon as such an item is
    picked up or moved it counts like everything else.
  * units whose position this client does not know: an unattached actor whose transform is the
    world origin (seen for bench output the client never got a position for). They are neither
    near nor far -> "unplaced"
  * dead actors, class default objects, actors with an empty ItemInfo or Quantity <= 0.

Reliability rules
  * An actor is forgotten only when its object-table slot no longer points at it, never because a
    read failed. Failed / inconsistent reads are counted per pass; a pass with any of them is
    repeated once; if it still fails the last published numbers are returned with
    "complete": False for a few seconds, after that StockError is raised.
  * Published numbers are debounced per item: a changed have_total is published only after it was
    identical on consecutive reads spanning DEBOUNCE_SECONDS (items being moved into / out of a
    crate make the raw count jitter for 1-2 s), at the latest MAX_SETTLE_SECONDS after it started
    to change. While that is pending the item carries "settling": 1.
  * Numbers counted with and without the 150 m filter are never mixed: "local_player_known"
    describes the published numbers, and a change of it replaces all of them at once.
  * A name that could not be read is never cached (it would silently hide a whole class).
  * The memory layout is taken from the game's own reflection data and re-checked on every pass;
    a mismatch raises StockError instead of producing numbers.
  * The first call and one call every FULL_RESYNC_SECONDS walk the whole object table (about 1 s):
    call read_stock() from a worker thread, never from a UI thread.
"""
import array
import json
import math
import os
import re
import struct
import sys
import threading
import time

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import live_reader as lr  # noqa: E402

_isptr = lr._isptr

RF_SKIP = 0x10 | 0x20                         # class default object / archetype
RF_WAS_LOADED = 0x80000                       # placed by the map (not spawned at run time)
RF_DEAD = 0x8000 | 0x10000 | 0x40000000       # BeginDestroyed | FinishDestroyed | MirroredGarbage
NET_CULL_CM = 15000.0       # replication range of item / crate actors
FARM_RADIUS_CM = 15000.0    # "on the farm" = this close to the order board
SHOP_RADIUS_CM = 4000.0     # see "untouched shop displays" in the module docstring
MOVED_CM = 10.0             # a map-placed item farther than this from where it was first seen was touched
DELIVERY_MARGIN_CM = 30.0
FULL_RESYNC_SECONDS = 300.0  # safety net: a complete object-table pass; in between only changed slots
STATIC_SECONDS = 30.0        # vendor assets / delivery boxes / player controllers are re-read this often
DEBOUNCE_SECONDS = 1.5       # a changed record must stay identical this long (and on >= 2 reads)
MAX_SETTLE_SECONDS = 3.5     # ... but an item that keeps changing is published at least this often
ORIGIN_CM = 1.0              # an unattached root this close to the world origin has no known position
HOLD_SECONDS = 8.0           # an incomplete pass may be bridged with the last published numbers this long
PENDING_GIVE_UP_SECONDS = 5.0
PARTS = ("pockets_local", "storage", "in_machines", "loose_on_farm", "on_delivery_points",
         "other_players", "on_vehicles", "other")
KEYS = ("have_total",) + PARTS + ("far_last_seen", "partial", "unplaced")
_ZERO = (0,) * len(KEYS)
_K = {k: i for i, k in enumerate(KEYS)}

_KINDS = (("BP_Item_C", "item"), ("BP_Crate_C", "crate"), ("BP_VendorItemDataAsset_C", "vasset"),
          ("BP_OrderPointItemContainer_C", "box"), ("BP_PhysicalVendor_C", "vendor"),
          ("PlayerController", "pc"))


class StockError(RuntimeError):
    """A trustworthy stock count cannot be produced right now."""


class _ReadFail(Exception):
    """A memory read failed or returned torn data (transient: the pass is repeated)."""


class _Invalid(Exception):
    """The cached layout does not describe the game's memory (any more)."""


def _debounce(pub, cand, raw, now, hold=DEBOUNCE_SECONDS, cap=MAX_SETTLE_SECONDS):
    """Per item: a changed have_total is published only after it was identical on >= 2 consecutive
    reads spanning `hold` seconds, or - when it keeps changing - `cap` seconds after it first
    differed from the published one (then the latest read). The other fields (where the units are,
    far_last_seen ...) follow at once while have_total is unchanged, so they cannot hold it back.
    pub / cand are updated in place; records are tuples in KEYS order;
    cand[path] = (have_total, first read with it, reads with it, first read that differed)."""
    for path in set(raw) | set(pub) | set(cand):
        rec, old = raw.get(path, _ZERO), pub.get(path, _ZERO)
        if rec[0] == old[0]:
            cand.pop(path, None)
            publish = rec != old
        else:
            c = cand.get(path)
            if c is None:
                c = (rec[0], now, 1, now)
            elif c[0] != rec[0]:
                c = (rec[0], now, 1, c[3])
            else:
                c = (c[0], c[1], c[2] + 1, c[3])
            publish = (c[2] >= 2 and now - c[1] >= hold) or now - c[3] >= cap
            if publish:
                cand.pop(path, None)
            else:
                cand[path] = c
        if publish:
            if any(rec):
                pub[path] = rec
            else:
                pub.pop(path, None)


class _Stock:
    def __init__(self, reader):
        self.r = reader
        self.key = None
        self.diag = {}
        self.pub, self.cand, self.started = {}, {}, False
        self.last_complete = 0.0
        self.pub_local, self.local_cand = False, None
        self.first_seen, self._fs_pass = {}, {}

    # ------------------------------------------------------------ names (never cache a failed read)
    def _name(self, nid, num=0):
        """FName text. live_reader.name() answers "?" for a failed read AND remembers it: forget
        that and fail the pass instead (a poisoned class or property name would be believed forever)."""
        r = self.r
        s = r.name(nid)
        if s == "?":
            r.names.pop(nid, None)
            s = r.name(nid)
            if s == "?":
                r.names.pop(nid, None)
                raise _ReadFail("name unreadable")
        return s if not num else "%s_%d" % (s, num - 1)

    def _oname(self, obj):
        h = self.r._header(obj)
        if not h:
            raise _ReadFail("object unreadable")
        return self._name(h[4], h[5])

    def _opath(self, obj):
        """Like live_reader.obj_path, but an unreadable part raises."""
        parts = []
        while obj and len(parts) < 16:
            h = self.r._header(obj)
            if not h:
                raise _ReadFail("object path unreadable")
            parts.append(self._name(h[4], h[5]))
            obj = h[6]
        return ".".join(reversed(parts))

    def _is_ustruct(self, q):
        """q is a UObject whose class is a struct class. q may be any pointer found in a property
        blob, so "not an object" is a normal answer; only a "?" name is never left in the cache."""
        r = self.r
        h = r._header(q)
        if not h or not _isptr(h[3]):
            return False
        hc = r._header(h[3])
        if not hc:
            return False
        s = r.name(hc[4])
        if s == "?":
            r.names.pop(hc[4], None)
            s = r.name(hc[4])
            if s == "?":
                r.names.pop(hc[4], None)
        return "Struct" in s

    # ------------------------------------------------------------ reflection helpers
    def _supers(self, c):
        """Class chain up to Object. Raises _ReadFail when the chain cannot be read completely
        (a half-read chain must never be cached: it would hide a whole class of actors)."""
        s = self._sup.get(c)
        if s is None:
            s, k, off = [], c, self.r._super_offset()
            if not off:
                raise _Invalid("UStruct.SuperStruct offset unknown")
            while _isptr(k) and len(s) < 48:
                s.append(k)
                k = self.r.p.u64(k + off)
            names = [self._oname(k) for k in s]
            if not names or names[-1] != "Object" or "" in names:
                raise _ReadFail("class chain of %x unreadable" % c)
            self._sup[c] = s
            for k, n in zip(s, names):
                self._cn[k] = n
        return s

    def _names(self, c):
        return [self._cn[k] for k in self._supers(c)]

    def _class_named(self, cls, name):
        for c in self._supers(cls):
            if self._cn[c] == name:
                return c
        return 0

    def _fields(self, ustruct):
        """[(name, FProperty blob, FProperty address)] of one UStruct. Unlike live_reader._fields a
        failed read raises (a list cut short would make a property look absent)."""
        r, p = self.r, self.r.p
        out, f = [], self._u64(ustruct + r.o_child)
        while f and len(out) < 4000:
            d = p.read(f, 0x90) if _isptr(f) else None
            if not d:
                raise _ReadFail("property list unreadable")
            nid, num = struct.unpack_from("<II", d, r.o_fname)
            out.append((self._name(nid, num), d, f))
            f, = struct.unpack_from("<Q", d, r.o_fnext)
        return out

    def _find(self, cls, name):
        """(offset, size, FProperty blob, FProperty address) of property `name` of `cls` or a super,
        None when the class has no such property."""
        key = (cls, name)
        if key not in self._props:
            r, found = self.r, None
            pat = re.compile(re.escape(name) + r"(_\d+_[0-9A-F]{32})?$")
            for c in self._supers(cls):
                for n, d, a in self._fields(c):
                    if pat.match(n.strip()):
                        found = (struct.unpack_from("<i", d, r.o_poff)[0],
                                 struct.unpack_from("<i", d, r.o_psize)[0], d, a)
                        break
                if found:
                    break
            self._props[key] = found
        return self._props[key]

    def _kind(self, cls):
        k = self._kinds.get(cls, 0)
        if k == 0:
            names, k = self._names(cls), None
            for base, kind in _KINDS:
                if base in names:
                    k = kind
                    break
            self._kinds[cls] = k
        return k

    # ------------------------------------------------------------ layout (D4)
    def _resolve(self):
        """Find the FProperty of everything that is read (slow, once per world) and calibrate the
        one member that is not reflected (ComponentToWorld). Stores property ADDRESSES; the offsets
        themselves are re-derived from them on every pass (_derive)."""
        r, p = self.r, self.r.p
        self._props = {}
        c_item = c_crate = 0
        for a, (_i, cls, k) in self.tracked.items():
            if k == "item" and not c_item:
                c_item = self._class_named(cls, "BP_Item_C")
            elif k == "crate" and not c_crate:
                c_crate = self._class_named(cls, "BP_Crate_C")
            if c_item and c_crate:
                break
        if not c_item:
            raise StockError("no item actors in this world - the item layout cannot be verified")
        src = {}        # key -> [(FProperty address, name ids, role)]

        def prop(key, cls, name, role="off"):
            f = self._find(cls, name)
            if f is None:
                raise _Invalid("property %s.%s not found" % (self._cn.get(cls), name))
            src.setdefault(key, []).append((f[3], struct.unpack_from("<II", f[2], r.o_fname), role))
            return f

        def inner(key, cls, name, want):
            f = prop(key, cls, name, "struct")
            st = r._linked(f[2], self._is_ustruct)
            if not st:      # unreadable right now (or really gone: then this ends in StockError)
                raise _ReadFail("struct of %s not found" % name)
            lay = {}
            for n, d, a in self._fields(st):
                lay[re.sub(r"_\d+_[0-9A-F]{32}$", "", n)] = (
                    struct.unpack_from("<i", d, r.o_poff)[0], struct.unpack_from("<i", d, r.o_psize)[0], d, a)
            if any(k not in lay for k in want):
                raise _Invalid("struct of %s lacks one of %s" % (name, want))
            for k in want:
                src[key].append((lay[k][3], struct.unpack_from("<II", lay[k][2], r.o_fname), "field"))

        grab = self._class_named(c_item, "BP_GrabbableActor_C")
        if not grab or (c_crate and self._class_named(c_crate, "BP_GrabbableActor_C") != grab):
            raise _Invalid("items and crates do not share BP_GrabbableActor_C")
        prop("root", c_item, "RootComponent")
        prop("destroying", c_item, "bActorIsBeingDestroyed", "bit")
        prop("rvendor", grab, "ReplicatedOwningVendor")
        prop("vendor", grab, "OwningVendor")
        prop("onshelf", grab, "OnTheShelf")
        prop("shelfidx", grab, "ShelfIndex")
        inner("ii", c_item, "ItemInfo", ("CoreInfo", "Quantity"))
        if c_crate:
            inner("ca", c_crate, "ArrayCollectedItemInfo", ("CoreInfo", "Quantity", "UnitQuantities"))
            prop("ca_rel", c_crate, "Bool_SlotsAsRelevant")
        o_root = self._find(c_item, "RootComponent")[0]
        scene = 0
        for a, (_i, _cls, k) in self.tracked.items():
            if k in ("item", "crate"):
                rc = p.u64(a + o_root)
                h = r._header(rc) if _isptr(rc) else None
                if h:
                    scene = self._class_named(h[3], "SceneComponent")
                    if scene:
                        break
        if not scene:
            raise _Invalid("SceneComponent class not found")
        prop("attach", scene, "AttachParent")
        prop("relloc", scene, "RelativeLocation")
        self._src, self._scene, self._has_crate_layout = src, scene, bool(c_crate)
        o = self._derive(0)
        # ComponentToWorld is not reflected: it is the FTransform whose translation equals
        # RelativeLocation on root components without an attach parent (calibrated by vote and
        # re-checked on every pass)
        votes, n = {}, 0
        for a, (_i, _cls, k) in self.tracked.items():
            if k not in ("item", "crate"):
                continue
            rc = p.u64(a + o["root"])
            d = p.read(rc, o["scene_size"]) if _isptr(rc) else None
            if not d or struct.unpack_from("<Q", d, o["attach"])[0]:
                continue
            rl = d[o["relloc"]:o["relloc"] + 24]
            if rl == b"\0" * 24:
                continue
            for off in range(o["relloc"] + 24, o["scene_size"] - 23, 8):
                if d[off:off + 24] == rl:
                    votes[off] = votes.get(off, 0) + 1
            n += 1
            if n >= 200:
                break
        best = max(votes, key=votes.get) if votes else 0
        if not best or best < 0x20 or votes[best] * 10 < n * 8:
            raise _Invalid("ComponentToWorld not calibrated (%s of %d)" % (votes.get(best), n))
        self._c2w_t = best
        self.o = self._derive(best)
        self.diag["offsets"] = {k: (hex(v) if isinstance(v, int) else str(v)) for k, v in self.o.items()}
        self.diag["c2w_votes"] = "%d/%d" % (votes[best], n)

    def _derive(self, c2w_t):
        """Offsets from the game's live reflection data (about 20 small reads). Every FProperty must
        still carry the name it was found under."""
        r, p, o = self.r, self.r.p, {}
        for key, lst in self._src.items():
            fields = []
            for addr, nameids, role in lst:
                d = p.read(addr, 0x90)
                if not d:
                    raise _ReadFail("reflection data unreadable")
                if struct.unpack_from("<II", d, r.o_fname) != nameids:
                    raise _Invalid("reflection data of '%s' changed" % key)
                off, = struct.unpack_from("<i", d, r.o_poff)
                size, = struct.unpack_from("<i", d, r.o_psize)
                if not (0 <= off < 0x4000 and 0 < size <= 0x1000):
                    raise _Invalid("implausible layout of '%s'" % key)
                if role == "bit":       # FBoolProperty: ByteOffset @0x71, ByteMask @0x72
                    o[key] = (off + d[0x71], d[0x72] or 1)
                elif role == "field":
                    fields.append(off)
                else:
                    o[key], o[key + "_size"] = off, size
            if fields:
                o[key + "_f"] = tuple(fields)
        d = p.read(self._scene + 0x58, 4)
        if not d:
            raise _ReadFail("SceneComponent class unreadable")
        o["scene_size"], = struct.unpack("<i", d)
        if not 0x100 <= o["scene_size"] <= 0x2000 or o["rvendor_size"] != 8 or o["vendor_size"] != 8 \
                or o["root_size"] != 8 or o["attach_size"] != 8 or o["relloc_size"] != 24 \
                or o["shelfidx_size"] != 4 or o["ii_size"] < 12:
            raise _Invalid("implausible property sizes")
        o["item_size"] = max(o["ii"] + o["ii_size"], o["rvendor"] + 8, o["vendor"] + 8, o["root"] + 8,
                             o["onshelf"] + 1, o["shelfidx"] + 4, o["destroying"][0] + 1)
        if "ca" in o:
            o["crate_size"] = max(o["ca"] + o["ca_size"], o["ca_rel"] + 16, o["item_size"])
        o["c2w_t"], o["c2w"] = c2w_t, c2w_t - 0x20   # FTransform {quat (4 doubles), Translation, Scale3D}
        return o

    def _verify_layout(self):
        """Cheap per-pass invariant: the cached offsets must equal what the reflection data says now."""
        fresh = self._derive(self._c2w_t)
        if fresh != self.o:
            bad = sorted(k for k in set(fresh) | set(self.o) if fresh.get(k) != self.o.get(k))
            raise _Invalid("cached layout differs from the game's reflection data: %s" % ", ".join(bad))

    # ------------------------------------------------------------ object table (D1)
    def _slots(self, need_all):
        """Object pointer of every slot, per 64K chunk. A chunk that could not be read is None."""
        r, p = self.r, self.r.p
        table, num, nc = r._objarray()
        t = p.read(table, 8 * nc)
        if not t:
            raise _ReadFail("chunk table unreadable")
        if r.item_stride % 8 or array.array("Q").itemsize != 8:
            raise _Invalid("unexpected object table layout")
        out, step = [], r.item_stride // 8
        for ci, chunk in enumerate(struct.unpack("<%dQ" % nc, t)):
            cnt = min(65536, num - ci * 65536)
            d = p.read(chunk, cnt * r.item_stride)
            if not d:
                if need_all:
                    raise _ReadFail("object table chunk %d unreadable" % ci)
                out.append(None)
                continue
            if r.item_obj:
                d = d[r.item_obj:] + b"\0" * r.item_obj
            out.append(array.array("Q", d)[::step])
        return out

    def _track(self, addr, index, now):
        """Classify the object in slot `index`. Anything that cannot be decided right now goes to
        `pending` and is looked at again on the next pass (never silently dropped)."""
        d = self.r.p.read(addr, 0x18) if _isptr(addr) else None
        why = None
        if not d:
            why = "unreadable"
        else:
            _vt, flags, idx, cls = struct.unpack("<QIIQ", d)
            if idx != index or not _isptr(cls):
                why = "mismatch"
            elif flags & RF_SKIP:
                pass
            else:
                try:
                    k = self._kind(cls)
                except _ReadFail:
                    why = "unreadable"
                else:
                    if k:
                        self.tracked[addr] = (index, cls, k)
                        if k not in ("item", "crate"):
                            self.static_dirty = True
                        elif k == "crate" and not self._has_crate_layout:
                            self.o = None       # first crate of this world: its layout is needed now
        if why is None:
            self.pending.pop(addr, None)
        else:
            old = self.pending.get(addr)
            self.pending[addr] = (index, why, old[2] if old and old[0] == index else now)

    def _retrack(self, addr, index, now):
        """The slot still points at `addr` but another object lives there now: classify it afresh."""
        if self._slot_of(index) == addr:
            t = self.tracked.pop(addr, None)
            if t and t[2] not in ("item", "crate"):
                self.static_dirty = True
            self._track(addr, index, now)

    def _slot_of(self, index):
        ci, i = index >> 16, index & 0xFFFF
        chunk = self.slots[ci] if ci < len(self.slots) else None
        return chunk[i] if chunk and i < len(chunk) else 0

    def _retry_pending(self, now):
        for addr, (index, _why, _since) in list(self.pending.items()):
            if self._slot_of(index) != addr:
                del self.pending[addr]          # the slot moved on: nothing to classify any more
            else:
                self._track(addr, index, now)
        for addr, (index, why, since) in list(self.pending.items()):
            # readable, but it is not the object of that slot (being torn down): after a while it is
            # certain that this is not a live item. Unreadable ones stay pending (= incomplete).
            if why == "mismatch" and now - since > PENDING_GIVE_UP_SECONDS and addr not in self.tracked:
                del self.pending[addr]
                self.counters["pending_given_up"] = self.counters.get("pending_given_up", 0) + 1

    def _full_sync(self, now):
        """Every object of the table (about 160,000 header reads, ~1 s)."""
        slots = self._slots(True)
        old = getattr(self, "tracked", None) or {}
        keep = (old, getattr(self, "pending", {}), getattr(self, "slots", []))
        self.tracked, self.pending, self.slots, self.static_dirty = {}, {}, slots, True
        try:
            for ci, chunk in enumerate(slots):
                base = ci << 16
                for i, a in enumerate(chunk):
                    if a:
                        self._track(a, base + i, now)
        except BaseException:       # never leave a half-built set behind: back to the previous one
            self.tracked, self.pending, self.slots = keep
            raise
        for a, (index, _why, _since) in self.pending.items():
            t = old.get(a)      # known before, header unreadable now: keep it (its slot still points at it)
            if t and t[0] == index:
                self.tracked[a] = t
        if old:
            self.diag["resync_added"] = len(set(self.tracked) - set(old))
            self.diag["resync_removed"] = len(set(old) - set(self.tracked))
        self.first_seen = {a: v for a, v in self.first_seen.items()
                           if a in self.tracked and self.tracked[a][0] == v[0]}
        self.full_time = now
        self.diag["full_syncs"] = self.diag.get("full_syncs", 0) + 1

    def _diff_sync(self, now):
        """Only the slots whose object pointer changed since the last pass. An object leaves the
        tracked set here and only here: when its slot no longer points at it."""
        new, old, tracked = self._slots(False), self.slots, self.tracked
        failed = 0
        for ci, chunk in enumerate(new):
            prev = old[ci] if ci < len(old) else array.array("Q")
            if chunk is None:           # unreadable right now: keep what was known about this chunk
                new[ci] = prev
                failed += 1
                continue
            if chunk == prev:
                continue
            base, n = ci << 16, len(prev)
            for lo in range(0, len(chunk), 512):        # compare blockwise (C speed), look into changed blocks
                blk = chunk[lo:lo + 512]
                if blk == prev[lo:lo + 512]:
                    continue
                for i, a in enumerate(blk, lo):
                    b = prev[i] if i < n else 0
                    if a != b:
                        t = tracked.get(b) if b else None
                        if t and t[0] == base + i:
                            del tracked[b]
                            if t[2] not in ("item", "crate"):
                                self.static_dirty = True
                        if a:
                            self._track(a, base + i, now)
            for i in range(len(chunk), n):
                t = tracked.get(prev[i])
                if t and t[0] == base + i:
                    del tracked[prev[i]]
        for ci in range(len(new), len(old)):    # the table lost a whole chunk
            for i, b in enumerate(old[ci]):
                t = tracked.get(b)
                if t and t[0] == (ci << 16) + i:
                    del tracked[b]
        self.slots = new
        self._retry_pending(now)
        return failed

    # ------------------------------------------------------------ world statics
    def _setup(self, now):
        t0 = time.time()
        self._sup, self._cn, self._props, self._kinds, self._attach_cat = {}, {}, {}, {}, {}
        self.o, self._src, self._has_crate_layout = None, {}, True
        self.core, self.core_vendors, self.vendor_qty = {}, {}, {}
        self.boxes, self.vendor_locs, self.pcs, self.static_time = [], [], [], 0.0
        self.board_loc = None
        self.first_seen = {}        # map-placed item actor -> (slot, location when first seen, moved)
        self._fs_pass = {}          # the same, of the running pass: merged only when the pass was clean
        self.pub, self.cand, self.started, self.last_complete = {}, {}, False, 0.0
        self.pub_local, self.local_cand = False, None
        self.counters = {}
        self.tracked = {}
        self._full_sync(now)
        self.diag["setup_seconds"] = round(time.time() - t0, 3)

    def _u64(self, addr):
        d = self.r.p.read(addr, 8)
        if not d:
            raise _ReadFail("pointer unreadable")
        return struct.unpack("<Q", d)[0]

    def _loc(self, actor):
        """World location of an actor; None when it has no root component."""
        rc = self._u64(actor + self.o["root"])
        if not rc:
            return None
        d = self.r.p.read(rc + self.o["c2w_t"], 24) if _isptr(rc) else None
        if not d:
            raise _ReadFail("actor location unreadable")
        loc = struct.unpack("<3d", d)
        if not all(math.isfinite(v) and abs(v) < 1e9 for v in loc):
            raise _Invalid("implausible actor location")
        return loc

    def _static(self, now):
        """Vendor assets, vendors, delivery boxes, player controllers. Any failed read raises
        _ReadFail and leaves the old data in place (static_dirty stays set)."""
        r, p, o = self.r, self.r.p, self.o
        core_vendors, vendor_qty, vendors, boxes, pcs = {}, {}, [], [], []
        f_core, f_qty = o["ii_f"]
        for a, t in sorted(self.tracked.items(), key=lambda kv: kv[1][0]):
            k = t[2]
            if k in ("item", "crate"):
                continue
            d = p.read(a, 0x28)
            if not d:
                raise _ReadFail("static object unreadable")
            h = struct.unpack("<QIIQIIQ", d)
            if h[2] != t[0] or h[3] != t[1]:
                self._retrack(a, t[0], now)
                raise _ReadFail("static object changed")
            if h[1] & RF_DEAD:
                continue
            if k == "vasset":
                f = self._find(t[1], "ItemInfo")
                if f is None:           # a vendor asset that is not an item (no ItemInfo)
                    continue
                d = p.read(a + f[0], max(f_core + 8, f_qty + 4))
                if not d:
                    raise _ReadFail("vendor item asset unreadable")
                core, = struct.unpack_from("<Q", d, f_core)
                if core:
                    if not _isptr(core):
                        raise _Invalid("vendor item asset without a valid item")
                    core_vendors.setdefault(core, []).append(a)
                    vendor_qty.setdefault(core, max(struct.unpack_from("<i", d, f_qty)[0], 1))
            elif k == "vendor":
                loc = self._loc(a)
                if loc:
                    vendors.append(loc)
            elif k == "box":
                f = self._find(t[1], "Box")
                comp = self._u64(a + f[0]) if f else 0
                if not comp:            # a delivery point without a box: nothing can lie "in" it
                    continue
                h2 = r._header(comp) if _isptr(comp) else None
                if not h2:
                    raise _ReadFail("delivery box unreadable")
                fe = self._find(h2[3], "BoxExtent")
                if fe is None:
                    continue
                d = p.read(comp + o["c2w"], 0x60)
                e = p.read(comp + fe[0], 24) if d else None
                if not e:
                    raise _ReadFail("delivery box unreadable")
                q, tr, s, ext = (struct.unpack_from("<4d", d, 0), struct.unpack_from("<3d", d, 0x20),
                                 struct.unpack_from("<3d", d, 0x40), struct.unpack("<3d", e))
                if not all(math.isfinite(v) for v in q + tr + s + ext):
                    raise _Invalid("implausible delivery box")
                boxes.append((q, tr, tuple(abs(ext[i] * s[i]) + DELIVERY_MARGIN_CM for i in range(3))))
            elif k == "pc":
                pcs.append((a, t[1]))
        if not core_vendors:
            raise _Invalid("no vendor item assets found")
        board_loc = self._loc(r.board)
        if not board_loc:
            raise _Invalid("the order board has no location")
        if (core_vendors, vendor_qty) != (self.core_vendors, self.vendor_qty):
            self.core = {}
        self.core_vendors, self.vendor_qty = core_vendors, vendor_qty
        self.vendor_locs, self.boxes, self.pcs, self.board_loc = vendors, boxes, pcs, board_loc
        self.static_dirty, self.static_time = False, now
        self.diag.update(vendor_item_assets=sum(len(v) for v in core_vendors.values()), vendors=len(vendors),
                         delivery_boxes=len(boxes), player_controllers=len(pcs))

    def _local(self):
        """(local character, its location) or (0, None) when it cannot be told. A client has exactly
        one PlayerController; on a host the local one is the controller that has a Player."""
        p = self.r.p
        for pc, cls in self.pcs:
            f = self._find(cls, "FDCharacter")
            if not f or f[1] != 8:
                return 0, None
            if len(self.pcs) > 1:
                fp = self._find(cls, "Player")
                if not fp or fp[1] != 8:
                    return 0, None
                d = p.read(pc + fp[0], 8)
                if not d:
                    raise _ReadFail("player controller unreadable")
                if not struct.unpack("<Q", d)[0]:
                    continue
            d = p.read(pc + f[0], 8)
            if not d:
                raise _ReadFail("player controller unreadable")
            ch, = struct.unpack("<Q", d)
            if not ch:
                return 0, None
            h = self.r._header(ch) if _isptr(ch) else None
            if not h:
                raise _ReadFail("local character unreadable")
            if h[1] & (RF_DEAD | RF_SKIP) or "Character" not in self._names(h[3]):
                return 0, None
            loc = self._loc(ch)
            return (ch, loc) if loc else (0, None)
        return 0, None

    # ------------------------------------------------------------ per item helpers
    def _core_paths(self, core):
        """(asset paths this item is published under, units per full container) - cached."""
        ci = self.core.get(core)
        if ci is None:
            r = self.r
            h = r._header(core)
            if not h:
                raise _ReadFail("item asset unreadable")
            if "DataAsset" not in self._names(h[3]):
                raise _Invalid("ItemInfo.CoreInfo does not point at a data asset")
            paths = tuple(self._opath(a) for a in self.core_vendors.get(core, ())) or (self._opath(core),)
            if any(not s.startswith("/") for s in paths):
                raise _ReadFail("asset path unreadable")
            ci = self.core[core] = (paths, self.vendor_qty.get(core, 1))
        return ci

    def _tarr(self, blob, off, fmt, limit=4096):
        """Elements of a TArray whose header is inside `blob`. () for an empty array; raises
        _ReadFail when the header is torn or the data cannot be read (never "empty" by mistake)."""
        ptr, num, mx = struct.unpack_from("<Qii", blob, off)
        if num == 0 and 0 <= mx <= limit:
            return ()
        if not (0 < num <= mx <= limit and _isptr(ptr)):
            raise _ReadFail("array header torn")
        raw = self.r.p.read(ptr, num * struct.calcsize(fmt))
        if not raw:
            raise _ReadFail("array data unreadable")
        return struct.unpack("<%d%s" % (num, fmt[-1]), raw)

    def _owner_category(self, cls):
        c = self._attach_cat.get(cls)
        if c is None:
            names = " ".join(self._names(cls))
            if "FDCharacter" in names:
                c = "character"
            elif re.search(r"Vehicle|Trailer|Truck", names):
                c = "vehicle"
            elif "Fridge" in names:
                c = "fridge"
            elif "StorageShelf" in names:
                c = "shelf"
            elif re.search(r"Bench|Machine|TableSaw", names):
                c = "bench"
            else:
                c = "attached"
            self._attach_cat[cls] = c
        return c

    def _where(self, a, idx, d, flags, kind, me_char, me_loc, st):
        """(part or "shop" / "shop_display" / "unplaced", far) of the item / crate actor `a` whose
        bytes are `d`."""
        r, p, o = self.r, self.r.p, self.o
        if (struct.unpack_from("<Q", d, o["rvendor"])[0] or struct.unpack_from("<Q", d, o["vendor"])[0]
                or d[o["onshelf"]]):
            return "shop", False        # the game itself says so (D3: nothing else marks shop stock)
        rc, = struct.unpack_from("<Q", d, o["root"])
        sd = p.read(rc, o["c2w_t"] + 24) if _isptr(rc) else None
        if not sd:
            raise _ReadFail("root component unreadable")
        loc = struct.unpack_from("<3d", sd, o["c2w_t"])
        if not all(math.isfinite(v) and abs(v) < 1e9 for v in loc):
            raise _ReadFail("location torn")
        comp, = struct.unpack_from("<Q", sd, o["attach"])
        if not comp:                    # invariant of the calibrated (not reflected) member
            st["c2w_n"] += 1
            st["c2w_ok"] += sd[o["relloc"]:o["relloc"] + 24] == sd[o["c2w_t"]:o["c2w_t"] + 24]
            if abs(loc[0]) < ORIGIN_CM and abs(loc[1]) < ORIGIN_CM and abs(loc[2]) < ORIGIN_CM:
                # Free, and its transform is the world origin: this client was never given a position
                # for it (seen for finished goods on a bench). It is not "where the origin is": it
                # must not be counted or dropped by its distance to the player.
                return "unplaced", False
        far = bool(me_loc and math.dist(loc, me_loc) > NET_CULL_CM)
        untouched = False
        if kind == "item" and flags & RF_WAS_LOADED:
            first = self._fs_pass.get(a) or self.first_seen.get(a)
            if first is None or first[0] != idx:
                first = self._fs_pass[a] = (idx, loc, False)
            if not first[2] and math.dist(loc, first[1]) > MOVED_CM:
                first = self._fs_pass[a] = (idx, first[1], True)    # moved once = touched for good
            untouched = not first[2]
        chain, depth = [], 0
        while comp and depth < 8:
            hit = self._comp_cache.get(comp)
            if hit is None:
                h = r._header(comp)
                oh = r._header(h[6]) if h and h[6] else None
                od = p.read(h[6] + o["root"], 8) if oh else None
                if not od:
                    raise _ReadFail("attach parent unreadable")
                orc, = struct.unpack("<Q", od)
                nd = p.read(orc + o["attach"], 8) if _isptr(orc) else None
                if orc and not nd:
                    raise _ReadFail("attach parent unreadable")
                hit = (self._owner_category(oh[3]), h[6], struct.unpack("<Q", nd)[0] if nd else 0)
                self._comp_cache[comp] = hit
            chain.append(hit)
            comp, depth = hit[2], depth + 1
        for c, owner, _n in chain:
            if c == "character":
                if me_char and owner == me_char:
                    return "pockets_local", False
                return "other_players", far
        for c, _owner, _n in chain:
            if c == "vehicle":
                return "on_vehicles", far
        for c, _owner, _n in chain:
            if c in ("fridge", "shelf"):
                return "storage", far
            if c == "bench":
                return "in_machines", far
        if chain:
            return "other", far
        for q, t, ext in self.boxes:                            # free: inside a delivery box?
            v = (loc[0] - t[0], loc[1] - t[1], loc[2] - t[2])
            if abs(v[0]) + abs(v[1]) + abs(v[2]) > 3 * max(ext) + 1:
                continue
            x, y, z, w = -q[0], -q[1], -q[2], q[3]
            tx, ty, tz = 2 * (y * v[2] - z * v[1]), 2 * (z * v[0] - x * v[2]), 2 * (x * v[1] - y * v[0])
            lx = v[0] + w * tx + (y * tz - z * ty)
            ly = v[1] + w * ty + (z * tx - x * tz)
            lz = v[2] + w * tz + (x * ty - y * tx)
            if abs(lx) <= ext[0] and abs(ly) <= ext[1] and abs(lz) <= ext[2]:
                return "on_delivery_points", far
        # Shop displays of a shop the game has not marked for this client. Only an item actor (never
        # a crate) that the map placed on a shop shelf and that has not moved since it was first seen.
        if untouched and struct.unpack_from("<i", d, o["shelfidx"])[0] >= 0:
            for vl in self.vendor_locs:
                if abs(loc[0] - vl[0]) < SHOP_RADIUS_CM and abs(loc[1] - vl[1]) < SHOP_RADIUS_CM \
                        and math.dist(loc, vl) < SHOP_RADIUS_CM:
                    return "shop_display", far
        if math.dist(loc, self.board_loc) <= FARM_RADIUS_CM:
            return "loose_on_farm", far
        return "other", far

    # ------------------------------------------------------------ one pass
    def scan(self):
        """One pass over the game's memory -> (raw {path: record tuple}, stats).
        stats["failed"] > 0: something could not be read, the raw numbers must not be used.
        Raises _ReadFail / _Invalid / lr._Stale when the pass cannot be done at all."""
        r, p = self.r, self.r.p
        now = t0 = time.time()
        key = (p.pid, r.board, r.cls, r.gobj)
        failed = 0
        h = r._header(r.board)
        if not h or h[3] != r.cls or h[1] & (RF_DEAD | RF_SKIP):
            raise _ReadFail("the order board object is gone (world changed)")
        if self.key != key:
            self.key = None
            self._setup(now)
            self.key = key
        elif now - self.full_time > FULL_RESYNC_SECONDS:
            self._full_sync(now)
        else:
            failed += self._diff_sync(now)
        t1 = time.time()
        if self.o is None:
            self._resolve()
        else:
            self._verify_layout()
        if self.static_dirty or now - self.static_time > STATIC_SECONDS:
            self._static(now)
        o = self.o
        self._comp_cache = {}
        self._fs_pass = {}
        me_char, me_loc = self._local()
        f_core, f_qty = o["ii_f"]
        db, dm = o["destroying"]
        st = {"item_actors": 0, "crates": 0, "crates_with_items": 0, "dead": 0, "empty": 0, "shop": 0,
              "shop_display": 0, "crate_quantity_mismatch": 0, "stack_actors": 0, "failed_actors": 0,
              "violations": 0, "retracked": 0, "c2w_n": 0, "c2w_ok": 0, "unplaced": 0}
        raw = {}
        for a, (idx, cls, kind) in list(self.tracked.items()):
            if kind == "item":
                d = p.read(a, o["item_size"])
            elif kind == "crate":
                d = p.read(a, o["crate_size"])
            else:
                d = p.read(a, 0x18)             # vendor assets, boxes, vendors, controllers: identity only
            if not d:
                st["failed_actors"] += 1        # D1: unknown this pass, but NOT forgotten
                continue
            _vt, flags, index, cls2 = struct.unpack_from("<QIIQ", d, 0)
            if index != idx or cls2 != cls:
                # the slot still points here (the table pass did not drop it) but another object
                # lives at this address now: classify that one afresh
                self._retrack(a, idx, now)
                st["retracked"] += 1
                st["failed_actors"] += 1        # either way this pass did not see a settled state
                continue
            if kind not in ("item", "crate"):
                continue
            if flags & RF_DEAD or d[db] & dm:
                st["dead"] += 1
                continue
            try:
                if kind == "item":
                    core, = struct.unpack_from("<Q", d, o["ii"] + f_core)
                    qty, = struct.unpack_from("<i", d, o["ii"] + f_qty)
                    if core and not _isptr(core) or not -1 <= qty <= 1000000:
                        st["violations"] += 1
                        continue
                    if not core or qty <= 0:
                        st["empty"] += 1
                        continue
                    paths, unit = self._core_paths(core)
                    part, far = self._where(a, idx, d, flags, kind, me_char, me_loc, st)
                    n = 1 if qty <= unit else -(-qty // unit)   # a stack actor stands for several units
                    partial = 1 if qty < unit else 0
                    st["item_actors"] += 1
                    st["stack_actors"] += n > 1
                else:
                    st["crates"] += 1
                    core, = struct.unpack_from("<Q", d, o["ca"] + o["ca_f"][0])
                    qty, = struct.unpack_from("<i", d, o["ca"] + o["ca_f"][1])
                    if core and not _isptr(core) or not -1 <= qty <= 100000:
                        st["violations"] += 1
                        continue
                    if not core or qty <= 0:
                        st["empty"] += 1
                        continue
                    uq = self._tarr(d, o["ca"] + o["ca_f"][2], "<i")
                    rel = self._tarr(d, o["ca_rel"], "<B")
                    if any(v > 1 for v in rel) or any(not -1 <= v <= 1000000 for v in uq):
                        raise _ReadFail("crate slot arrays torn")
                    # the slot arrays win over the Quantity field (verified against the game's fridge panel)
                    if rel:
                        fills = [uq[i] if i < len(uq) else 1 for i, v in enumerate(rel)
                                 if v and (i >= len(uq) or uq[i] > 0)]
                    else:
                        fills = [v for v in uq if v > 0]
                    if len(fills) != qty:
                        st["crate_quantity_mismatch"] += 1
                    if not fills:
                        st["empty"] += 1
                        continue
                    paths, unit = self._core_paths(core)
                    part, far = self._where(a, idx, d, flags, kind, me_char, me_loc, st)
                    n, partial = len(fills), sum(1 for v in fills if v < unit)
                    st["crates_with_items"] += 1
            except _ReadFail:
                st["failed_actors"] += 1
                continue
            if part in ("shop", "shop_display", "unplaced"):
                st[part] += n
                if part != "unplaced":
                    continue
            for path in paths:
                e = raw.get(path)
                if e is None:
                    e = raw[path] = [0] * len(KEYS)
                if part == "unplaced":
                    e[_K["unplaced"]] += n
                elif far:
                    e[_K["far_last_seen"]] += n
                else:
                    e[0] += n
                    e[_K[part]] += n
                    e[_K["partial"]] += partial
        if st["c2w_n"] >= 20 and st["c2w_ok"] * 10 < st["c2w_n"] * 8:
            raise _Invalid("component transform layout no longer matches (%d of %d)" % (st["c2w_ok"], st["c2w_n"]))
        if st["violations"]:
            raise _Invalid("%d actors with impossible item data" % st["violations"])
        if not st["item_actors"] and not st["empty"] and not st["shop"] and not st["failed_actors"]:
            raise _Invalid("no item actors seen")
        st["failed_chunks"] = failed
        st["pending"] = len(self.pending)
        st["failed"] = failed + st["failed_actors"] + len(self.pending)
        st["tracked"] = len(self.tracked)
        st["local_player_known"] = bool(me_char and me_loc)
        st["sync_seconds"] = round(t1 - t0, 4)
        st["count_seconds"] = round(time.time() - t1, 4)
        if not st["failed"]:        # a rejected pass must not leave anything behind
            self.first_seen.update(self._fs_pass)
        self._fs_pass = {}
        return {k: tuple(v) for k, v in raw.items()}, st

    def read(self):
        """Two attempts at a clean pass, then debounce. See read_stock()."""
        r = self.r
        last, st = None, None
        for attempt in range(2):
            if attempt:
                time.sleep(0.03)
            try:
                raw, st = self.scan()
                last = None
            except _Invalid as e:
                last, st = e, None
                if attempt:             # twice in a row: not a torn read
                    self.o = None       # resolve the layout from scratch next time
                    self.diag["last_error"] = str(e)
                    self.diag["invalid_passes"] = self.diag.get("invalid_passes", 0) + 1
                    raise StockError("stock layout check failed: %s" % e)
                continue
            except (_ReadFail, lr._Stale, struct.error, TypeError, IndexError, KeyError) as e:
                last, st = e, None
                if self.key is None or not getattr(self, "slots", None):
                    self.key = None     # the first table pass did not complete: start over
                continue
            if not st["failed"]:
                break
        now = time.time()
        self.diag["passes"] = self.diag.get("passes", 0) + 1
        if last is not None or st["failed"]:
            if r.p is None or not r.p.alive():
                raise ProcessLookupError(lr.EXE + " is not running")
            why = repr(last) if last is not None else "%d reads failed" % st["failed"]
            self.diag["last_error"], self.diag["last_failed"] = why, st
            self.diag["incomplete_passes"] = self.diag.get("incomplete_passes", 0) + 1
            if self.started and now - self.last_complete <= HOLD_SECONDS:
                return self._result(False)
            raise StockError("item stock could not be read completely (%s)" % why)
        local = st["local_player_known"]
        if not self.started or now - self.last_complete > HOLD_SECONDS:
            # first pass, or the published numbers are too old to debounce against: take this pass
            self.pub, self.cand, self.started = dict(raw), {}, True
            self.pub_local, self.local_cand = local, None
        elif local != self.pub_local:
            # this pass was counted with / without the 150 m filter, the published numbers the other
            # way: never mix them. Once the new state has lasted, replace everything at once.
            c = self.local_cand
            c = self.local_cand = (now, 1) if c is None else (c[0], c[1] + 1)
            if c[1] >= 2 and now - c[0] >= DEBOUNCE_SECONDS:
                self.pub, self.cand = dict(raw), {}
                self.pub_local, self.local_cand = local, None
        else:
            self.local_cand = None
            _debounce(self.pub, self.cand, raw, now)
        self.last_complete = now
        self.diag["last"] = st
        self.diag["raw"] = {k: v[0] for k, v in raw.items()}
        self.diag["raw_far"] = {k: v[_K["far_last_seen"]] for k, v in raw.items() if v[_K["far_last_seen"]]}
        self.diag["raw_unplaced"] = {k: v[_K["unplaced"]] for k, v in raw.items() if v[_K["unplaced"]]}
        self.diag["settling"] = {k: c[0] for k, c in self.cand.items()}
        self.diag["raw_local_player_known"] = local
        return self._result(True)

    def _result(self, complete):
        items = {}
        for path in sorted(set(self.pub) | set(self.cand)):
            e = items[path] = dict(zip(KEYS, self.pub.get(path, _ZERO)))
            e["settling"] = 1 if path in self.cand else 0
        return {"complete": complete, "local_player_known": self.pub_local, "items": items}


# ---------------------------------------------------------------------------------- public API
_lock = threading.RLock()


def _state(reader):
    if reader is None:
        if lr._reader is None:
            lr.read_orders()            # creates the shared reader (ProcessLookupError / OrderBoardNotFound)
        reader = lr._reader
    if not reader.ready or not reader.p or not reader.p.alive():
        reader.read_orders()            # locate (the order reader normally did this already)
    if not reader.gobj:
        raise StockError("object table not found - stock cannot be counted")
    sc = getattr(reader, "_stock", None)
    if sc is None or sc.r is not reader:
        sc = reader._stock = _Stock(reader)
    return sc


def read_stock(reader=None):
    """Debounced stock of every item that exists near the local player:

        {"complete": bool,             False: this pass could not read everything; "items" are the
                                       last published numbers (at most HOLD_SECONDS old)
         "local_player_known": bool,   False: these numbers were counted without the 150 m filter
                                       (far_last_seen is 0, have_total may contain stale far units)
         "items": {asset_path: {"have_total": int, "pockets_local": int, "storage": int,
                                "in_machines": int, "loose_on_farm": int, "on_delivery_points": int,
                                "other_players": int, "on_vehicles": int, "other": int,
                                "far_last_seen": int, "partial": int, "unplaced": int,
                                "settling": 0 | 1}}}

    asset_path == the "path" of live_reader.read_orders() items. have_total is the sum of the eight
    place counts; far_last_seen, unplaced (position unknown to this client) and shop stock are not
    in it. settling = 1: the count is changing right now and have_total is still the previous
    value (do not call it "enough" yet). An item that is absent has no entry.
    reader: the LiveReader that reads the orders (default: live_reader's own shared instance), so
    there is one process handle and one locate.
    Raises StockError when no trustworthy result can be produced, ProcessLookupError when the game
    is not running. May take ~1 s (first call, every FULL_RESYNC_SECONDS): worker thread only."""
    with _lock:
        try:
            return _state(reader).read()
        except lr.OrderBoardNotFound as e:
            raise StockError("no order board (main menu / loading): %s" % e)


def info(reader=None):
    """Diagnostics of the last pass (counters, timings, raw undebounced totals). No memory access."""
    with _lock:
        sc = getattr(reader if reader is not None else lr._reader, "_stock", None)
        return dict(sc.diag) if sc else {}


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    try:
        t = time.time()
        orders = lr.read_orders()
        t1 = time.time()
        out = read_stock()
        need = {}
        for od in orders:
            for it in od["items"]:
                need[it["path"]] = need.get(it["path"], 0) + it["qty"]
        out["orders_need"] = need
        out["seconds"] = {"orders": round(t1 - t, 3), "stock_first": round(time.time() - t1, 3)}
        if "--info" in sys.argv:
            out["info"] = info()
        print(json.dumps(out, ensure_ascii=False, indent=1))
    except ProcessLookupError as e:
        print(json.dumps({"error": "not_running", "detail": str(e)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(2)
    except (lr.OrderBoardNotFound, StockError) as e:
        print(json.dumps({"error": "no_stock", "detail": str(e)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(3)


if __name__ == "__main__":
    main()
