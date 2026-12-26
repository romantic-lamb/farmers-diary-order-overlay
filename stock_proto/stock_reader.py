# -*- coding: utf-8 -*-
"""Farmer's Diary - prototype stock reader: how many of each (order) item the players HAVE.

READ-ONLY. Works on top of live_reader.LiveReader (same handle: PROCESS_QUERY_INFORMATION |
PROCESS_VM_READ, ReadProcessMemory only). Nothing is written, no window is opened.

    read_stock(reader=None, max_age=1.0)   -> {asset_path: {...}}      every item that exists
    need_vs_have(reader=None, max_age=1.0) -> [ {...} ]                items of the accepted orders
    game_numbers(reader=None)              -> the game's OWN numbers (delivery preview Need/Have
                                              while that dialog is open, fridge info panels)
    info(reader=None)                      -> diagnostics of the last pass
    python stock_reader.py [--stock] [--game] [--time] [--watch SECONDS]     UTF-8 JSON

What is counted (all of it verified against the live game on a co-op CLIENT, 2026-12-26)
  * every live actor derived from BP_Item_C:  ItemInfo {CoreInfo, Quantity, Quality, days}
  * the slots of every live BP_Crate_C: ArrayCollectedItemInfo + Bool_SlotsAsRelevant (crate
    contents are NOT actors). The slot arrays win over the crate's Quantity field: the game's own
    fridge panel showed 7 donuts for 4 loose + a crate with Quantity 4 / 3 flagged slots.
  The game has no inventory arrays for fridges / shelves / benches / pockets: their contents are
  these same actors attached to the container, so there is nothing to double count.
  Order items are vendor assets (DA_VendorFlour); each points (ItemInfo.CoreInfo) at the core
  asset the world items carry (DA_Flour), 1:1. Results are keyed by the vendor asset path = the
  "path" of read_orders() items; things no order can ask for are keyed by the core asset path.

Unit = the order's unit: ONE actor / ONE crate slot = one pack, pastry, bottle, bag, jar.
  A bag of flour with 9 of 12 uses left is still 1 (reported in "partial").

have categories
  pockets_local       carried by the local player (pocket slots, hands, contents of a carried crate)
  storage             attached to a fridge, a storage shelf or a bench slot (also crates there)
  loose_on_farm       lying free within FARM_RADIUS of the order board (also crates there)
  on_delivery_points  lying inside the box of a delivery point (farm drop-off or town pallet)
  other               carried by another player, attached to a vehicle or anything else, or lying
                      free somewhere else near the local player
Never in "have"
  * shop stock (vendor pointer / OnTheShelf / map-placed next to a vendor)   -> "shop"
  * dead actors (RF_BeginDestroyed/FinishDestroyed/MirroredGarbage, bActorIsBeingDestroyed),
    class default objects, actors with an empty ItemInfo (609 map placeholders) or Quantity <= 0
  * units farther than NET_CULL (150 m) from the local player: a client is not sent updates for
    them, its copy is "as last seen"                                          -> "far_last_seen"
"""
import json
import math
import os
import re
import struct
import sys
import time

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import live_reader as lr  # noqa: E402

_isptr = lr._isptr

RF_SKIP = 0x10 | 0x20                         # class default object / archetype
RF_WAS_LOADED = 0x80000
RF_DEAD = 0x8000 | 0x10000 | 0x40000000       # BeginDestroyed | FinishDestroyed | MirroredGarbage
NET_CULL_CM = 15000.0      # NetCullDistance of the item / crate classes (class defaults, read live)
FARM_RADIUS_CM = 15000.0   # all player stock was < 50 m from the order board; shops are > 400 m away
SHOP_RADIUS_CM = 4000.0    # map-placed free items this close to a vendor actor are shop stock
DELIVERY_MARGIN_CM = 30.0
FULL_RESYNC_SECONDS = 300.0  # a complete object-table pass (about 1.3 s); in between only changed slots
CATEGORIES = ("pockets_local", "storage", "loose_on_farm", "on_delivery_points", "other")
NOT_COUNTED = [
    "shop stock (reported as 'shop')",
    "units more than 150 m from the local player: not replicated to a client, last-seen values only "
    "(reported as 'far_last_seen'); this includes town delivery pallets while the player is on the farm "
    "and the whole farm while the player is in town",
    "raw produce inside machines (wash/package bench CrateItemInfoArray, olive press BoxStorage) and "
    "goods still in production",
    "stock inside a level that is not loaded on this client",
]
# native (not reflected) members; verified on this build, validated structurally before use
_PREVIEW_OFF = 0xA48       # FDOrderDeliverConfirmWidget -> FDOrderDeliveryPreview
_PV = {"OrderGuid": 0x0, "Money": 0x28, "MinQuality": 0x2C, "bCanDeliver": 0x30, "DeliveredQuality": 0x34,
       "AverageExtraQuality": 0x38, "Pay": 0x3C, "Lines": 0x58, "LeftoverSpoiled": 0x68}
_LINE = 0x20               # FDOrderDeliveryLine {Item 0, Need 8, Have 0xC, Spoiled 0x10, AverageQuality 0x14, Earnings 0x18}
_FRIDGE_ENTRY = 0x48       # FDFridgeContentsEntry {Item 0, Name 8, Icon 0x18, Count 0x40}

_KINDS = (("BP_Item_C", "item"), ("BP_Crate_C", "crate"), ("BP_VendorItemDataAsset_C", "vasset"),
          ("BP_OrderPointItemContainer_C", "box"), ("BP_PhysicalVendor_C", "vendor"),
          ("PlayerController", "pc"), ("FDOrderDeliverConfirmWidget", "confirm"),
          ("FDFridgeContentsWidget", "fridgew"), ("FDFridge", "fridge"))


class StockError(RuntimeError):
    pass


class StockReader:
    def __init__(self, reader):
        self.r = reader
        self.key = None
        self.diag = {}
        self.cache = None          # (time, stock dict)
        self.full_time = 0.0

    # ------------------------------------------------------------ reflection helpers
    def _supers(self, c):
        s = self._sup.get(c)
        if s is None:
            s, k, off = [], c, self.r._super_offset()
            while _isptr(k) and len(s) < 48:
                s.append(k)
                k = self.r.p.u64(k + off) if off else 0
            self._sup[c] = s
        return s

    def _cname(self, c):
        s = self._cn.get(c)
        if s is None:
            s = self._cn[c] = self.r.obj_name(c)
        return s

    def _names(self, c):
        return [self._cname(k) for k in self._supers(c)]

    def _find(self, cls, name):
        """(offset, size, FProperty blob) of property `name` of class/struct `cls` or a super, or None."""
        key = (cls, name)
        if key not in self._props:
            found = None
            pat = re.compile(re.escape(name) + r"(_\d+_[0-9A-F]{32})?$")
            for c in self._supers(cls):
                for n, d, _a in self.r._fields(c):
                    if pat.match(n.strip()):
                        found = (struct.unpack_from("<i", d, self.r.o_poff)[0],
                                 struct.unpack_from("<i", d, self.r.o_psize)[0], d)
                        break
                if found:
                    break
            self._props[key] = found
        return self._props[key]

    def _off(self, cls, name):
        f = self._find(cls, name)
        if f is None:
            raise StockError("property %s.%s not found" % (self._cname(cls), name))
        return f[0]

    def _bit(self, cls, name):
        """(byte offset, mask) of a bool property (FBoolProperty: FieldSize, ByteOffset, ByteMask, FieldMask @0x70)."""
        f = self._find(cls, name)
        if f is None:
            raise StockError("property %s.%s not found" % (self._cname(cls), name))
        return f[0] + f[2][0x71], f[2][0x72] or 1

    def _struct_fields(self, cls, name, want):
        f = self._find(cls, name)
        st = self.r._linked(f[2], self.r._is_ustruct) if f else 0
        if not st:
            raise StockError("struct property %s.%s not found" % (self._cname(cls), name))
        lay = self.r._struct_layout(st)
        if any(k not in lay for k in want):
            raise StockError("struct of %s lacks %s" % (name, want))
        return f[0], f[1], tuple(lay[k][0] for k in want)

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

    # ------------------------------------------------------------ object table
    def _slots(self):
        r, p = self.r, self.r.p
        table, num, nc = r._objarray()
        t = p.read(table, 8 * nc)
        if not t:
            raise lr._Stale("chunk table unreadable")
        out, step = [], r.item_stride // 8
        for ci, chunk in enumerate(struct.unpack("<%dQ" % nc, t)):
            cnt = min(65536, num - ci * 65536)
            d = p.read(chunk, cnt * r.item_stride)
            if not d:
                out.append(())
                continue
            d = d[r.item_obj:] + b"\0" * r.item_obj
            out.append(struct.unpack("<%dQ" % (len(d) // 8), d)[::step])
        return out

    def _track(self, addr, index):
        d = self.r.p.read(addr, 0x18) if _isptr(addr) else None
        if not d:
            return
        _vt, flags, idx, cls = struct.unpack("<QIIQ", d)
        if idx != index or flags & RF_SKIP or not _isptr(cls):
            return
        k = self._kind(cls)
        if k:
            self.tracked[addr] = (index, cls, k)
            if k not in ("item", "crate"):
                self.static_dirty = True

    def _full_sync(self):
        """Every object of the table (about 160,000 header reads)."""
        self.tracked, self.static_dirty = {}, True
        self.slots = self._slots()
        for ci, chunk in enumerate(self.slots):
            base = ci << 16
            for i, a in enumerate(chunk):
                if a:
                    self._track(a, base + i)
        self.full_time = time.time()

    def _diff_sync(self):
        """Only the slots whose object pointer changed since the last pass."""
        new, old, tracked = self._slots(), self.slots, self.tracked
        for ci, chunk in enumerate(new):
            prev = old[ci] if ci < len(old) else ()
            if chunk == prev:
                continue
            base, n = ci << 16, len(prev)
            for i, a in enumerate(chunk):
                b = prev[i] if i < n else 0
                if a != b:
                    t = tracked.get(b) if b else None
                    if t and t[0] == base + i:
                        del tracked[b]
                        if t[2] not in ("item", "crate"):
                            self.static_dirty = True
                    if a:
                        self._track(a, base + i)
            for i in range(len(chunk), n):
                t = tracked.get(prev[i])
                if t and t[0] == base + i:
                    del tracked[prev[i]]
        self.slots = new

    def _alive(self, addr, t):
        """Header of a tracked object if it is still that object and not dead, else None."""
        d = self.r.p.read(addr, 0x28)
        if not d:
            return None
        h = struct.unpack("<QIIQIIQ", d)
        if h[2] != t[0] or h[3] != t[1] or h[1] & RF_DEAD:
            return None
        return h

    # ------------------------------------------------------------ setup
    def _setup(self):
        t0 = time.time()
        self._sup, self._cn, self._props, self._kinds, self._attach_cat = {}, {}, {}, {}, {}
        self.o = None
        self.core, self.core_vendor, self.vendor_qty, self.meta = {}, {}, {}, {}
        self.boxes, self.vendor_locs, self.pcs, self.static_time = [], [], [], 0.0
        self._full_sync()
        self.diag["setup_seconds"] = round(time.time() - t0, 3)
        self.diag["tracked"] = len(self.tracked)

    def _offsets(self):
        """Actor / component / item / crate layouts through reflection (once per world)."""
        r, p = self.r, self.r.p
        c_item = c_crate = 0
        for a, (_i, cls, k) in self.tracked.items():
            if k == "item" and not c_item:
                c_item = next(c for c in self._supers(cls) if self._cname(c) == "BP_Item_C")
            elif k == "crate" and not c_crate:
                c_crate = next(c for c in self._supers(cls) if self._cname(c) == "BP_Crate_C")
            if c_item and c_crate:
                break
        if not c_item:
            raise StockError("no item actors in the world")
        o = {}
        o["root"] = self._off(c_item, "RootComponent")
        o["destroying"] = self._bit(c_item, "bActorIsBeingDestroyed")
        o["hidden"] = self._bit(c_item, "bHidden")
        o["rvendor"] = self._off(c_item, "ReplicatedOwningVendor")
        o["vendor"] = self._off(c_item, "OwningVendor")
        o["onshelf"] = self._off(c_item, "OnTheShelf")
        o["ii"], ii_size, o["ii_f"] = self._struct_fields(
            c_item, "ItemInfo", ("CoreInfo", "Quantity", "Quality", "RottenLevelAsRemainingDay"))
        o["item_size"] = max(o["ii"] + ii_size, o["rvendor"] + 8, o["root"] + 8, o["onshelf"] + 1)
        if c_crate:
            o["ca"], ca_size, o["ca_f"] = self._struct_fields(
                c_crate, "ArrayCollectedItemInfo",
                ("CoreInfo", "Quantity", "UnitQuantities", "Quality", "RottenLevelAsRemainingDay"))
            o["ca_rel"] = self._off(c_crate, "Bool_SlotsAsRelevant")
            o["crate_size"] = max(o["ca"] + ca_size, o["ca_rel"] + 16,
                                  o["rvendor"] + 8, o["onshelf"] + 1)
        # SceneComponent: class of some root component
        scene = 0
        for a, (_i, _cls, k) in self.tracked.items():
            if k in ("item", "crate"):
                rc = p.u64(a + o["root"])
                h = r._header(rc) if _isptr(rc) else None
                if h:
                    scene = next((c for c in self._supers(h[3]) if self._cname(c) == "SceneComponent"), 0)
                    if scene:
                        break
        if not scene:
            raise StockError("SceneComponent class not found")
        o["attach"] = self._off(scene, "AttachParent")
        o["relloc"] = self._off(scene, "RelativeLocation")
        o["scene_size"] = struct.unpack("<i", p.read(scene + 0x58, 4))[0]
        # ComponentToWorld is not reflected: it is the FTransform whose translation equals
        # RelativeLocation on root components without an attach parent (calibrated by vote)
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
        if not best or votes[best] * 10 < n * 8:
            raise StockError("ComponentToWorld not calibrated (%s of %d)" % (votes.get(best), n))
        o["c2w_t"], o["c2w"] = best, best - 0x20   # FTransform {quat (4 doubles), Translation, Scale3D}
        self.o = o
        self.diag["offsets"] = {k: (hex(v) if isinstance(v, int) else str(v)) for k, v in o.items()}
        self.diag["c2w_votes"] = "%d/%d" % (votes[best], n)

    def _actor_loc(self, actor):
        rc = self.r.p.u64(actor + self.o["root"])
        d = self.r.p.read(rc + self.o["c2w_t"], 24) if _isptr(rc) else None
        return struct.unpack("<3d", d) if d else None

    def _static(self):
        """Vendor assets, vendors, delivery boxes, player controllers (re-read when their set changes)."""
        r, p, o = self.r, self.r.p, self.o
        self.core_vendor, self.vendor_qty = {}, {}
        vendors, boxes, pcs = [], [], []
        for a, t in list(self.tracked.items()):
            k = t[2]
            if k in ("item", "crate", "confirm", "fridgew", "fridge"):
                continue
            if not self._alive(a, t):
                continue
            if k == "vasset":
                f = self._find(t[1], "ItemInfo")
                d = p.read(a + f[0], 0x18) if f else None
                if d:
                    core = struct.unpack_from("<Q", d, o["ii_f"][0])[0]
                    if _isptr(core) and core not in self.core_vendor:
                        self.core_vendor[core] = a
                        self.vendor_qty[core] = max(struct.unpack_from("<i", d, o["ii_f"][1])[0], 1)
            elif k == "vendor":
                vendors.append(a)
            elif k == "box":
                boxes.append((a, t[1]))
            elif k == "pc":
                pcs.append((a, t[1]))
        self.vendor_locs = [l for l in (self._actor_loc(a) for a in vendors) if l]
        self.boxes = []
        for a, cls in boxes:
            f = self._find(cls, "Box")
            comp = p.u64(a + f[0]) if f else 0
            h = r._header(comp) if _isptr(comp) else None
            fe = self._find(h[3], "BoxExtent") if h else None
            d = p.read(comp + o["c2w"], 0x60) if fe else None
            e = p.read(comp + fe[0], 24) if d else None
            if not e:
                continue
            q, t, s, ext = (struct.unpack_from("<4d", d, 0), struct.unpack_from("<3d", d, 0x20),
                            struct.unpack_from("<3d", d, 0x40), struct.unpack("<3d", e))
            self.boxes.append((r.obj_name(a), q, t, tuple(abs(ext[i] * s[i]) + DELIVERY_MARGIN_CM for i in range(3))))
        self.pcs = pcs
        self.board_loc = self._actor_loc(r.board)
        self.static_dirty, self.static_time = False, time.time()
        self.diag.update(vendor_item_assets=len(self.core_vendor), vendors=len(self.vendor_locs),
                         delivery_boxes=len(self.boxes), player_controllers=len(pcs))

    def _local(self):
        """(local character, its world location). A client has exactly one PlayerController; on a host
        the local one is the controller that has a Player (ULocalPlayer)."""
        p = self.r.p
        best = 0
        for pc, cls in self.pcs:
            f = self._find(cls, "FDCharacter")           # the variable is literally named " FDCharacter"
            ch = p.u64(pc + f[0]) if f else 0
            if not _isptr(ch):
                continue
            fp = self._find(cls, "Player")
            if len(self.pcs) == 1 or (fp and p.u64(pc + fp[0])):
                best = ch
                break
        return best, (self._actor_loc(best) if best else None)

    # ------------------------------------------------------------ per item helpers
    def _core_info(self, core):
        """(name, path, rots, vendor unit quantity, vendor asset or 0) of a core data asset (cached)."""
        ci = self.core.get(core)
        if ci is None:
            r, p = self.r, self.r.p
            h = r._header(core)
            if not h:
                return None
            rots = False
            f = self._find(h[3], "MaxLifeTimeAsDay")
            b = p.read(core + f[0], 1) if f else None
            life = b[0] if b else 255
            # INFERRED rule (the game's FDCrateSlotLibrary::ItemRots is native): an item rots when its
            # MaxLifeTimeAsDay is 1..254; a pack rots like the produce inside it (ItemType)
            rots = 0 < life < 255
            ft = self._find(h[3], "ItemType")
            if not rots and ft and "BP_ItemPackDataAsset_C" in self._names(h[3]):
                inner = p.u64(core + ft[0])
                b = p.read(inner + f[0], 1) if _isptr(inner) and f else None
                rots = bool(b) and 0 < b[0] < 255
            va = self.core_vendor.get(core, 0)
            ci = self.core[core] = (r.name(h[4], h[5]), r.obj_path(va or core), rots, self.vendor_qty.get(core, 1), va)
        return ci

    def _tarr(self, blob, off, fmt, limit=4096):
        ptr, num, mx = struct.unpack_from("<Qii", blob, off)
        if not (0 < num <= mx <= limit and _isptr(ptr)):
            return ()
        raw = self.r.p.read(ptr, num * struct.calcsize(fmt))
        return struct.unpack("<%d%s" % (num, fmt[-1]), raw) if raw else ()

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

    def _where(self, d, flags, me_char):
        """(category, detail, world location, container actor) of an item / crate actor."""
        r, p, o = self.r, self.r.p, self.o
        rc, = struct.unpack_from("<Q", d, o["root"])
        sd = p.read(rc, o["c2w_t"] + 24) if _isptr(rc) else None
        if not sd:
            return None, "no_root", None, 0
        loc = struct.unpack_from("<3d", sd, o["c2w_t"])
        if (struct.unpack_from("<Q", d, o["rvendor"])[0] or struct.unpack_from("<Q", d, o["vendor"])[0]
                or d[o["onshelf"]]):
            return "shop", "shop", loc, 0
        chain, comp, depth = [], struct.unpack_from("<Q", sd, o["attach"])[0], 0
        while _isptr(comp) and depth < 8:
            hit = self._comp_cache.get(comp)
            if hit is None:
                h = r._header(comp)
                owner = h[6] if h else 0
                oh = r._header(owner) if owner else None
                if not oh:
                    hit = (None, 0, 0)
                else:
                    orc = p.u64(owner + o["root"])
                    hit = (self._owner_category(oh[3]), owner, p.u64(orc + o["attach"]) if _isptr(orc) else 0)
                self._comp_cache[comp] = hit
            if hit[0] is None:
                break
            chain.append(hit)
            comp, depth = hit[2], depth + 1
        for c, owner, _n in chain:
            if c == "character":
                if me_char and owner == me_char:
                    return "pockets_local", "pockets_local", loc, owner
                return "other", "other_player", loc, owner
        for c, owner, _n in chain:
            if c == "vehicle":
                return "other", "vehicle", loc, owner
        if chain:
            c, owner = chain[0][0], chain[0][1]
            return ("storage" if c in ("fridge", "shelf", "bench") else "other"), c, loc, owner
        for name, q, t, ext in self.boxes:                      # free: inside a delivery box?
            v = (loc[0] - t[0], loc[1] - t[1], loc[2] - t[2])
            if abs(v[0]) + abs(v[1]) + abs(v[2]) > 3 * max(ext) + 1:
                continue
            x, y, z, w = -q[0], -q[1], -q[2], q[3]
            tx, ty, tz = 2 * (y * v[2] - z * v[1]), 2 * (z * v[0] - x * v[2]), 2 * (x * v[1] - y * v[0])
            lx = v[0] + w * tx + (y * tz - z * ty)
            ly = v[1] + w * ty + (z * tx - x * tz)
            lz = v[2] + w * tz + (x * ty - y * tx)
            if abs(lx) <= ext[0] and abs(ly) <= ext[1] and abs(lz) <= ext[2]:
                return "on_delivery_points", "delivery:" + name, loc, 0
        if flags & RF_WAS_LOADED:        # placed in the map next to a vendor = shop / world stock
            for vl in self.vendor_locs:
                if abs(loc[0] - vl[0]) < SHOP_RADIUS_CM and abs(loc[1] - vl[1]) < SHOP_RADIUS_CM \
                        and math.dist(loc, vl) < SHOP_RADIUS_CM:
                    return "shop", "shop_area", loc, 0
        if self.board_loc and math.dist(loc, self.board_loc) <= FARM_RADIUS_CM:
            return "loose_on_farm", "loose_on_farm", loc, 0
        return "other", "loose_elsewhere", loc, 0

    # ------------------------------------------------------------ one pass
    def units(self):
        """[(core, quality, days, fill, category, detail, far, container actor, in_crate)] one per unit."""
        r, p = self.r, self.r.p
        t0 = time.time()
        key = (p.pid, r.board, r.cls)
        if self.key != key:
            self._setup()
            self.key = key
        elif time.time() - self.full_time > FULL_RESYNC_SECONDS:
            self._full_sync()
        else:
            self._diff_sync()
        if self.o is None:
            self._offsets()
        t1 = time.time()
        if self.static_dirty or time.time() - self.static_time > 30.0:
            self.core = {}
            self._static()
        o = self.o
        self._comp_cache = {}
        me_char, me_loc = self._local()
        self.me_char, self.me_loc = me_char, me_loc
        f_core, f_qty, f_ql, f_rot = o["ii_f"]
        db, dm = o["destroying"]
        out = []
        st = {"item_actors": 0, "crates": 0, "crates_with_items": 0, "dead_skipped": 0, "empty_iteminfo": 0,
              "empty_units": 0, "crate_quantity_mismatch": 0, "stack_actors": 0}
        for a, (idx, cls, kind) in list(self.tracked.items()):
            if kind == "item":
                d = p.read(a, o["item_size"])
            elif kind == "crate":
                d = p.read(a, o["crate_size"])
            else:
                continue
            if not d:
                self.tracked.pop(a, None)
                continue
            _vt, flags, index, cls2 = struct.unpack_from("<QIIQ", d, 0)
            if index != idx or cls2 != cls:
                self.tracked.pop(a, None)
                continue
            if flags & RF_DEAD or d[db] & dm:
                st["dead_skipped"] += 1
                continue
            if kind == "item":
                core, = struct.unpack_from("<Q", d, o["ii"] + f_core)
                qty, = struct.unpack_from("<i", d, o["ii"] + f_qty)
                if not _isptr(core):
                    st["empty_iteminfo"] += 1
                    continue
                if qty <= 0:
                    st["empty_units"] += 1
                    continue
                ci = self._core_info(core)
                if not ci:
                    continue
                st["item_actors"] += 1
                ql, = struct.unpack_from("<i", d, o["ii"] + f_ql)
                rot = d[o["ii"] + f_rot]
                cat, det, loc, owner = self._where(d, flags, me_char)
                if cat is None:
                    continue
                far = bool(me_loc and loc and math.dist(loc, me_loc) > NET_CULL_CM)
                unit = ci[3]
                n = 1 if qty <= unit else -(-qty // unit)   # a stack actor stands for several units
                if n > 1:
                    st["stack_actors"] += 1
                    out += [(core, ql, rot, unit, cat, det, far, owner, False)] * min(n, 100000)
                else:
                    out.append((core, ql, rot, qty, cat, det, far, owner, False))
            else:
                st["crates"] += 1
                core, = struct.unpack_from("<Q", d, o["ca"] + o["ca_f"][0])
                n, = struct.unpack_from("<i", d, o["ca"] + o["ca_f"][1])
                if not _isptr(core) or n <= 0:
                    continue
                ci = self._core_info(core)
                if not ci:
                    continue
                uq = self._tarr(d, o["ca"] + o["ca_f"][2], "<i")
                qls = self._tarr(d, o["ca"] + o["ca_f"][3], "<i")
                rots = self._tarr(d, o["ca"] + o["ca_f"][4], "<B")
                rel = self._tarr(d, o["ca_rel"], "<B")
                if rel:
                    slots = [i for i, v in enumerate(rel) if v and (i >= len(uq) or uq[i] > 0)]
                elif uq:
                    slots = [i for i, v in enumerate(uq) if v > 0]
                else:
                    slots = []          # arrays unreadable right now: do not invent units
                if len(slots) != n:
                    st["crate_quantity_mismatch"] += 1
                st["crates_with_items"] += 1
                cat, det, loc, owner = self._where(d, flags, me_char)
                if cat is None:
                    continue
                far = bool(me_loc and loc and math.dist(loc, me_loc) > NET_CULL_CM)
                for i in slots:
                    out.append((core, qls[i] if i < len(qls) else 0, rots[i] if i < len(rots) else 0,
                                uq[i] if i < len(uq) else 1, cat, det, far, owner, True))
        st["sync_seconds"] = round(t1 - t0, 4)
        st["count_seconds"] = round(time.time() - t1, 4)
        st["tracked"] = len(self.tracked)
        st["local_character_found"] = bool(me_char)
        self.diag["last"] = st
        return out

    def stock(self):
        r = self.r
        res, by_owner = {}, {}
        for core, ql, rot, fill, cat, det, far, owner, in_crate in self.units():
            name, path, rots, unit, va = self._core_info(core)
            e = res.get(core)
            if e is None:
                e = res[core] = {
                    "name": None, "en": lr.pretty_item(path), "core": name, "orderable": bool(va),
                    "have": dict.fromkeys(CATEGORIES, 0), "have_total": 0, "where": {},
                    "units_note": "", "min_quality_seen": None, "qualities": [], "spoiled_suspect": 0,
                    "partial": 0, "in_crates": 0, "far_last_seen": {}, "shop": 0,
                    "not_counted": NOT_COUNTED, "_path": path, "_va": va, "_unit": unit, "_u": []}
            if cat == "shop":
                e["shop"] += 1
                continue
            if far:
                e["far_last_seen"][cat] = e["far_last_seen"].get(cat, 0) + 1
                continue
            spoiled = bool(rots and rot == 0)
            e["have"][cat] += 1
            e["have_total"] += 1
            e["where"][det] = e["where"].get(det, 0) + 1
            e["_u"].append((ql, rot, spoiled, cat))
            e["spoiled_suspect"] += spoiled
            e["partial"] += fill < unit
            e["in_crates"] += in_crate
            if det == "fridge":
                by_owner.setdefault(owner, {})
                by_owner[owner][core] = by_owner[owner].get(core, 0) + 1
        self.by_owner = by_owner
        local_known = bool(self.me_loc)
        out = {}
        for core, e in res.items():
            va, unit, u = e.pop("_va"), e.pop("_unit"), e.pop("_u")
            path = e.pop("_path")
            e["name"] = r._display_name("item", va or core, path)
            u.sort(reverse=True)
            e["qualities"] = [q for q, _d, _s, _c in u]
            e["units"] = [{"q": q, "days": d, "spoiled_suspect": s, "cat": c} for q, d, s, c in u]
            e["min_quality_seen"] = min(e["qualities"]) if u else None
            note = "1 unit = 1 item actor or 1 crate slot (one pack / piece / container)"
            if unit > 1:
                note += "; a full container holds %d uses and still counts as 1" % unit
                if e["partial"]:
                    note += "; %d of them partly used" % e["partial"]
            if not local_known:
                note += "; local player position unknown, far units could not be separated"
            e["units_note"] = note
            out[path if path not in out else path + "|" + e["core"]] = e
        return dict(sorted(out.items()))

    # ------------------------------------------------------------ the game's own numbers
    def game_numbers(self):
        """Numbers the game itself computed, for cross-checking (cheap: uses the tracked widgets)."""
        r, p = self.r, self.r.p
        if self.cache is None:
            self.stock()
        vassets = {a for a, t in self.tracked.items() if t[2] == "vasset"}
        out = {"delivery_preview": [], "fridge_panels": []}
        for w, t in list(self.tracked.items()):
            if t[2] == "confirm" and self._alive(w, t) and r.obj_path(w).startswith("/Engine/Transient"):
                size = struct.unpack("<i", p.read(t[1] + 0x58, 4))[0]
                for off in [_PREVIEW_OFF] + list(range(0x328, max(0x328, min(size, 0x2000) - 0x70), 8)):
                    pv = self._preview(w + off, vassets)
                    if pv:
                        pv["offset"] = hex(off)
                        out["delivery_preview"].append(pv)
                        break
        fridge_of = {}
        for f, t in self.tracked.items():
            if t[2] == "fridge" and self._alive(f, t):
                fc = self._find(t[1], "ContentsInfo")
                comp = p.u64(f + fc[0]) if fc else 0
                h = r._header(comp) if _isptr(comp) else None
                fw = self._find(h[3], "Widget") if h else None
                if fw:
                    fridge_of[p.u64(comp + fw[0])] = f
        for w, t in list(self.tracked.items()):
            if t[2] != "fridgew" or not self._alive(w, t) or not r.obj_path(w).startswith("/Engine/Transient"):
                continue
            fv = self._find(t[1], "VB_Resources")
            d = p.read(w + fv[0] + 8, 16) if fv else None
            if not d:
                continue
            ptr, num, cap = struct.unpack("<Qii", d)
            raw = p.read(ptr, num * _FRIDGE_ENTRY) if 0 < num <= cap <= 512 and _isptr(ptr) else b""
            fridge = fridge_of.get(w, 0)
            mine = getattr(self, "by_owner", {}).get(fridge, {})
            rows, shown, ok = [], set(), True
            for k in range(0, len(raw or b""), _FRIDGE_ENTRY):
                core, = struct.unpack_from("<Q", raw, k)
                cnt, = struct.unpack_from("<i", raw, k + 0x40)
                ci = self._core_info(core) if _isptr(core) else None
                if not ci or not 0 <= cnt <= 100000:
                    ok = False
                    break
                shown.add(core)
                rows.append({"path": ci[1], "core": ci[0], "game_count": cnt, "reader_count": mine.get(core, 0)})
            if not ok:
                continue
            for core, n in mine.items():
                if core not in shown:
                    ci = self._core_info(core)
                    rows.append({"path": ci[1], "core": ci[0], "game_count": 0, "reader_count": n})
            out["fridge_panels"].append({
                "fridge": r.obj_name(fridge) if fridge else None, "rows": rows,
                "agree": all(x["game_count"] == x["reader_count"] for x in rows),
                "note": "the panel is only refreshed by the game while it is shown; a mismatch on a hidden panel is expected"})
        return out

    def _preview(self, addr, vassets):
        p = self.r.p
        d = p.read(addr, 0x70)
        if not d or not any(d[:16]):
            return None
        ptr, num, cap = struct.unpack_from("<Qii", d, _PV["Lines"])
        if not (0 < num <= cap <= 32 and _isptr(ptr)):
            return None
        i32 = lambda k: struct.unpack_from("<i", d, _PV[k])[0]
        if not (0 <= i32("MinQuality") <= 1000 and 0 <= i32("Money") <= 100000000):
            return None
        raw = p.read(ptr, num * _LINE)
        if not raw:
            return None
        lines = []
        for k in range(0, len(raw), _LINE):
            item, need, have, spoiled, avgq, earn = struct.unpack_from("<Q5i", raw, k)
            if item not in vassets or not (0 < need <= 1000000 and 0 <= have <= 1000000 and 0 <= spoiled <= 1000000):
                return None
            lines.append({"path": self.r.obj_path(item), "need": need, "have": have, "spoiled": spoiled,
                          "average_quality": avgq, "earnings": earn})
        return {"order_guid": d[:16].hex(), "money": i32("Money"), "min_quality": i32("MinQuality"),
                "can_deliver": d[_PV["bCanDeliver"]] != 0, "delivered_quality": i32("DeliveredQuality"),
                "average_extra_quality": i32("AverageExtraQuality"), "pay": i32("Pay"),
                "leftover_spoiled": i32("LeftoverSpoiled"), "lines": lines}


# ---------------------------------------------------------------------------------- public API
_own_reader = None


def _counter(reader):
    global _own_reader
    if reader is None:
        if _own_reader is None:
            _own_reader = lr.LiveReader()
        reader = _own_reader
    if not reader.ready or not reader.p or not reader.p.alive():
        reader.read_orders()              # (re)locates the process, name pool, object table, board
    if not reader.gobj:
        raise StockError("object table not found - stock cannot be counted")
    sc = getattr(reader, "_stock_proto", None)
    if sc is None or sc.r is not reader:
        sc = reader._stock_proto = StockReader(reader)
    return reader, sc


def _run(reader, fn):
    last = None
    for _attempt in range(3):
        try:
            reader, sc = _counter(reader)
            return fn(sc)
        except (lr._Stale, struct.error, TypeError, IndexError, StopIteration) as e:
            last = e
            if reader is not None or _own_reader is not None:
                rd = reader or _own_reader
                rd.ready = False
                if getattr(rd, "_stock_proto", None):
                    rd._stock_proto.key = None
                    rd._stock_proto.cache = None
            time.sleep(0.1)
    raise StockError("could not read the item stock: %r" % (last,))


def read_stock(reader=None, max_age=1.0):
    """{asset_path: {"name", "en", "have": {pockets_local, storage, loose_on_farm, on_delivery_points,
    other}, "have_total", "units_note", "min_quality_seen", + "where" (finer breakdown), "qualities"
    (best first), "units" ([{q, days, spoiled_suspect, cat}]), "spoiled_suspect", "partial", "in_crates",
    "far_last_seen" ({category: n}, NOT in have), "shop" (NOT in have), "not_counted", "core", "orderable"}}

    Refresh strategy: the first call scans the whole object table (about 1.5 s). A later call re-reads the
    object-pointer table, looks only at changed slots and re-reads every tracked item / crate actor
    (about 0.06 s). A result younger than `max_age` seconds is returned as is (no memory access);
    every FULL_RESYNC_SECONDS one call does a complete rescan again."""
    def go(sc):
        if sc.cache and sc.key == (sc.r.p.pid, sc.r.board, sc.r.cls) and time.time() - sc.cache[0] < max_age:
            return sc.cache[1]
        s = sc.stock()
        sc.cache = (time.time(), s)
        return s
    return _run(reader, go)


def need_vs_have(reader=None, max_age=1.0):
    """One row per item of the accepted orders:
    {path, name, en, need, have_total, have_by_category, have_fresh, spoiled_suspect, far_last_seen, shop,
     partial, units_note, min_quality_seen, not_counted,
     eligible_for_each_order: [{guid, min_quality, need, eligible_have, fresh_have, avg_quality_of_best,
                                meets_min_on_average}]}
    eligible_have = units not suspected spoiled whose own quality >= the order's MinQuality (strict
    reading). The two delivery previews captured from the game show it judges an order by ONE average
    quality (DeliveredQuality - MinQuality == AverageExtraQuality), so avg_quality_of_best (the average
    of the best `need` fresh units) / meets_min_on_average is given too. Stock is NOT allocated between
    orders: every order is compared with the whole stock."""
    global _own_reader
    if reader is None:
        if _own_reader is None:
            _own_reader = lr.LiveReader()
        reader = _own_reader
    orders = reader.read_orders()
    stock = read_stock(reader, max_age)
    rows, order_of = {}, []
    for od in orders:
        for it in od["items"]:
            row = rows.get(it["path"])
            if row is None:
                e = stock.get(it["path"])
                row = rows[it["path"]] = {
                    "path": it["path"], "name": it["name"] or (e and e["name"]), "en": it["en"], "need": 0,
                    "have_total": e["have_total"] if e else 0,
                    "have_by_category": dict(e["have"]) if e else dict.fromkeys(CATEGORIES, 0),
                    "have_fresh": (e["have_total"] - e["spoiled_suspect"]) if e else 0,
                    "spoiled_suspect": e["spoiled_suspect"] if e else 0,
                    "far_last_seen": dict(e["far_last_seen"]) if e else {},
                    "shop": e["shop"] if e else 0, "partial": e["partial"] if e else 0,
                    "units_note": e["units_note"] if e else "none found",
                    "min_quality_seen": e["min_quality_seen"] if e else None,
                    "not_counted": NOT_COUNTED, "eligible_for_each_order": []}
            row["need"] += it["qty"]
            fresh = sorted((u["q"] for u in (stock[it["path"]]["units"] if it["path"] in stock else ())
                            if not u["spoiled_suspect"]), reverse=True)
            best = fresh[:it["qty"]]
            avg = round(sum(best) / len(best), 1) if best else None
            row["eligible_for_each_order"].append({
                "guid": od["guid"], "min_quality": od["min_quality"], "need": it["qty"],
                "eligible_have": sum(1 for q in fresh if q >= od["min_quality"]),
                "fresh_have": len(fresh), "avg_quality_of_best": avg,
                "meets_min_on_average": (avg >= od["min_quality"]) if avg is not None else None})
    return list(rows.values())


def game_numbers(reader=None):
    """The game's own numbers for cross-checking: delivery preview lines (Need / Have / Spoiled per item,
    only while the local player's delivery confirmation is open) and fridge info panels (per fridge
    'item xN', compared with this reader's count for that fridge)."""
    return _run(reader, lambda sc: sc.game_numbers())


def info(reader=None):
    """Diagnostics of the last pass (offsets, timings, skipped actors, local player found ...)."""
    return _run(reader, lambda sc: dict(sc.diag))


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    reader = lr.LiveReader()
    try:
        if "--watch" in sys.argv:
            secs = float(sys.argv[sys.argv.index("--watch") + 1])
            t_end, prev, prev_g = time.time() + secs, None, None
            while time.time() < t_end:
                t = time.time()
                rows = need_vs_have(reader, max_age=0)
                cur = {x["name"] or x["en"]: (x["need"], x["have_total"],
                                              {k: v for k, v in x["have_by_category"].items() if v},
                                              x["far_last_seen"]) for x in rows}
                dt = time.time() - t
                g = game_numbers(reader)
                gk = json.dumps(g, ensure_ascii=False, sort_keys=True)
                if cur != prev:
                    ch = {k: v for k, v in cur.items() if not prev or prev.get(k) != v}
                    print(time.strftime("%H:%M:%S"), "%.3fs" % dt, json.dumps(ch, ensure_ascii=False), flush=True)
                    prev = cur
                if gk != prev_g:
                    print(time.strftime("%H:%M:%S"), "GAME", gk, flush=True)
                    prev_g = gk
                time.sleep(1.0)
            return
        t0 = time.time()
        reader.read_orders()
        t1 = time.time()
        out = read_stock(reader, 0) if "--stock" in sys.argv else need_vs_have(reader, 0)
        t2 = time.time()
        if "--game" in sys.argv:
            out = game_numbers(reader)
        if "--time" in sys.argv:
            ts = []
            for _ in range(20):
                t = time.time()
                need_vs_have(reader, 0)
                ts.append(time.time() - t)
            t = time.time()
            for _ in range(100):
                need_vs_have(reader, 5.0)
            tc = (time.time() - t) / 100
            d = info(reader)
            d["timing"] = {"reader_locate_s": round(t1 - t0, 3), "cold_call_s": round(t2 - t1, 3),
                           "refresh_avg_s": round(sum(ts) / len(ts), 4), "refresh_max_s": round(max(ts), 4),
                           "cached_call_incl_read_orders_s": round(tc, 5)}
            print(json.dumps(d, ensure_ascii=False, indent=1), file=sys.stderr)
        print(json.dumps(out, ensure_ascii=False, indent=1))
    except ProcessLookupError as e:
        print(json.dumps({"error": "not_running", "detail": str(e)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(2)
    except (lr.OrderBoardNotFound, StockError) as e:
        print(json.dumps({"error": "no_stock", "detail": str(e)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(3)


if __name__ == "__main__":
    main()
