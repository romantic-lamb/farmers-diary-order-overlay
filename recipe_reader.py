# -*- coding: utf-8 -*-
"""Farmer's Diary - recipes: what a processed item is made of, and how much of that is on the farm.

READ-ONLY. Works on top of live_reader.LiveReader (one shared process handle,
PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, ReadProcessMemory only) and stock_reader. Nothing is
written to the game, no window is opened, nothing is installed. Python standard library only.

    read_recipes(reader=None, refresh=False) -> {product item asset name: recipe}
        All recipes of every production bench, read from the game's own loaded data (they are in
        memory on a co-op client too; no bench or recipe window has to be open). Read once per
        (game process, world) - two reads that must agree, about 2.5 s, worker thread only - then
        served from memory.
    read_farm_state(reader=None) -> {"ranch_level": int|None, "unlocked_blueprints": [names]}
        Read now (one small read).
    plan(orders, stock, cores, recipes, farm=None, hold=None) -> {"items": {order item path: block}}
        Pure arithmetic, no memory access: for every ordered item that is made of crops, the CROP
        lines an overlay shows under it - produce packs (and raw wheat for the mill), also the
        ones behind an intermediate that still has to be made (see plan()).
    ingredients_for_orders(reader=None, orders=None, stock=None, cores=None)
        The same, reading whatever is not passed in.
    RecipeError: no recipes can be read right now.

recipe = {"name", "core_path", "vendor_path" (== read_orders() item "path"), "output" (units made by
          one batch), "bench" (blueprint name), "bench_name" (the game's name of the bench),
          "unlock_level", "level_inferred", "batch": {"min", "max", "step", "default"},
          "unconfirmed" (True: bench never seen working, amounts are the data as read),
          "ingredients": [ingredient]}
ingredient = {"name"   the item's own in-game name when the slot accepts one item, the game's slot
                       label ("아무 기름") when it accepts several,
              "amount" per ONE batch in "unit"s; with "per_run" True: per run of the bench,
              "unit"   "uses"   uses of a container (flour, oil ...; F_ItemInfo.Quantity counts them;
                                the game prints them as g / kg / ml / L),
                       "pieces" whole items,
                       "water"  water pitcher units (not an item; oven: 1 unit = 20 ml),
              "role"   "ingredient" | "packaging" | "fuel" | "water",
              "optional" True: the data says "consumed only if used" (fry station seasonings),
              "accepts": [{"key", "name", "core_path", "vendor_path", "per_container",
                           "pack" (True: a produce pack)}] every item the slot takes, ...}

Where the recipes live (found by class / property NAME through the engine's reflection data):
  oven        UDataTable DT_OvenRecipes (FDOvenRecipeRow) + FDOvenConfig (pack item, firewood)
              an input with bTray takes the PACK of the listed produce (lemon / carrot cake)
  fry station FDFryRecipeData assets; FDFryStationConfig.Tuning (MinBatch / BatchStep)
  grain mill  FDGrainMillRecipeData.Recipes
  jam & juice FDJamJuiceRecipeData.Recipes (amounts in tenths per batch)
  popcorn     FDPopcornRecipeData.Recipes
  olive press BP_OliveOilPressBench_C class default object . RecipeInfo
  tomato      BP_TomatoWorksBench_C class default object . RecipeMap
  wash & pack every BP_ItemPackDataAsset_C: ItemType x Quantity, + 1 tray + 1 use of wrap per pack
Facts that are NOT in the data and were observed in the running game instead: oven firewood is
1 log per run (not per unit) for every oven recipe; a pack takes 1 tray and 1 use of wrap, a roll
of wrap has 40 uses; one oven water unit is 20 ml.

A wrong recipe is worse than none, so reading is strict: a failed memory read, an unreadable name
or a property this reader relies on that is not found fails the recipe SOURCE it belongs to (its
products then simply have no recipe, and the read is repeated later) - nothing is ever filled in
with a default. On top of that a recipe is only published when two complete reads gave exactly
the same result for it (a third read decides when they differ).

CLI:  python recipe_reader.py [--recipes]      UTF-8 JSON on stdout
"""
import json
import math
import os
import re
import struct
import sys
import time

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import live_reader as lr      # noqa: E402
import stock_reader as sr     # noqa: E402

_isptr = lr._isptr

RF_SKIP = 0x10 | 0x20          # class default object / archetype
WATER_ML_PER_UNIT = 20.0       # observed: oven apple pie x2 = 60 units, the game prints "1.2 L"
WRAP_ACTOR_CLASS = "BP_WashingBenchPlasticWrap_C"
WRAP_USES_PER_ROLL = 40        # observed (RemainingUses of a new roll); read from the game when possible
RETRY_SECONDS = 60.0           # recipes that could only partly be read are read again this much later
RETRY_STEPS = (60.0, 120.0, 300.0, 600.0)   # ... and less and less often while the same thing keeps failing
O_SUPER, O_PROPSIZE = 0x40, 0x58   # UStruct::SuperStruct / PropertiesSize (calibrated by live_reader)
O_PX = 0x70                    # first type-specific slot of an FProperty (struct / key prop / enum)
PROP_SIZES = (0x90, 0x88, 0x80, 0x78, 0x70)   # an FProperty can end right at the end of a readable page
EPS = 1e-6
UNCONFIRMED_BENCHES = ("BP_TomatoWorksBench",)   # never seen built: output per batch / firewood unresolved
PACK_CLASS = "BP_ItemPackDataAsset_C"          # a produce pack ("사과 팩"): what the benches take crops as
WASH_BENCH = "BP_WashAndPackageBench"          # makes the packs out of raw produce
MILL_BENCH = "BP_GrainMillBench"               # the one bench that takes a raw crop (wheat) as loose pieces
CROP_DEPTH = 4                                 # intermediates followed below a product (jam -> pack ...)
NO_CROPS = "지금 필요한 작물 없음"

_SUFFIX = re.compile(r"_\d+_[0-9A-F]{32}$")
_READ_ERRORS = (lr._Stale, struct.error, TypeError, KeyError, IndexError, ValueError, AttributeError,
                OverflowError, UnicodeError)


class RecipeError(RuntimeError):
    """No recipes can be read right now (game in the main menu, layout not recognised ...)."""


def _req(d, *keys):
    """`d` is a decoded struct that must hold every one of these properties. A property this reader
    relies on that is not there means the struct was not read as it is: never treated as empty."""
    if not isinstance(d, dict):
        raise RecipeError("struct expected, got %s" % type(d).__name__)
    for k in keys:
        if k not in d:
            raise RecipeError("property %s not found" % k)
    return d


def _number(v, what, lo=0.0, hi=1e6):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not lo <= v <= hi:
        raise RecipeError("%s is not a usable number: %r" % (what, v))
    return v


class _R:
    """Reflection helpers on top of a located LiveReader. Everything here either returns what is
    really in the game's memory or raises RecipeError (live_reader's own helpers answer a failed
    read with 0 / "?" / a list cut short, which would look like "not there")."""

    def __init__(self, reader):
        self.r = reader
        self.p = reader.p
        self.fields_cache = {}
        self.enum_cache = {}
        self.type_cache = {}
        self.sup = reader._super_offset() or O_SUPER
        self._calibrate_slots()

    # ---- strict primitives
    def read(self, addr, n):
        d = self.p.read(addr, n)
        if d is None:
            raise RecipeError("memory unreadable")
        return d

    def u64(self, addr):
        return struct.unpack("<Q", self.read(addr, 8))[0]

    def name(self, nid, num=0):
        """FName text. live_reader.name() answers "?" for a failed read AND remembers it: forget
        that and fail instead (a poisoned class or property name would be believed for good)."""
        r = self.r
        s = r.name(nid)
        if s == "?":
            r.names.pop(nid, None)
            s = r.name(nid)
            if s == "?":
                r.names.pop(nid, None)
                raise RecipeError("name unreadable")
        return s if not num else "%s_%d" % (s, num - 1)

    def header(self, o):
        h = self.r._header(o)
        if not h:
            raise RecipeError("object unreadable")
        return h

    def oname(self, o):
        h = self.header(o)
        return self.name(h[4], h[5])

    def opath(self, o):
        parts = []
        while o:
            if len(parts) >= 16:
                raise RecipeError("object path too deep")
            h = self.header(o)
            parts.append(self.name(h[4], h[5]))
            o = h[6]
        return ".".join(reversed(parts))

    # ---- property meta
    def prop(self, a):
        """Raw FProperty at a - as much of it as can be read (it may end at the end of a readable
        page). A slot beyond what was read is never made up: using it raises struct.error."""
        for size in PROP_SIZES:
            d = self.p.read(a, size)
            if d:
                return d
        raise RecipeError("property unreadable")

    def ftype(self, d):
        fc, = struct.unpack_from("<Q", d, 8)
        t = self.type_cache.get(fc)
        if t is None:
            b = self.read(fc, 16)
            for off in (8, 0):          # FFieldClass::Name (behind / at the start, by engine version)
                t = self.name(struct.unpack_from("<I", b, off)[0])
                if t.endswith("Property"):
                    break
            else:
                raise RecipeError("property type not recognised")
            self.type_cache[fc] = t
        return t

    def plist(self, ustruct):
        """[(name, raw FProperty, its address)] - the own properties of one UStruct, all of them."""
        r = self.r
        out, f = [], self.u64(ustruct + r.o_child)
        while f:
            if len(out) >= 4000:
                raise RecipeError("property list does not end")
            d = self.prop(f)
            nid, num = struct.unpack_from("<II", d, r.o_fname)
            out.append((self.name(nid, num), d, f))
            f, = struct.unpack_from("<Q", d, r.o_fnext)
        return out

    def chain(self, c):
        """c and its super structs (c first)."""
        out = []
        while c:
            if not _isptr(c) or len(out) >= 48:
                raise RecipeError("struct chain unreadable")
            out.append(c)
            c = self.u64(c + self.sup)
        return out

    def fields(self, ustruct):
        """[(clean name, type, offset, size, raw FProperty)] incl. super structs (base first)."""
        got = self.fields_cache.get(ustruct)
        if got is None:
            got = []
            for c in reversed(self.chain(ustruct)):
                for n, d, _a in self.plist(c):
                    got.append((_SUFFIX.sub("", n), self.ftype(d),
                                struct.unpack_from("<i", d, self.r.o_poff)[0],
                                struct.unpack_from("<i", d, self.r.o_psize)[0], d))
            self.fields_cache[ustruct] = got
        return got

    def _calibrate_slots(self):
        """Check where StructProperty::Struct / ArrayProperty::Inner live, on the order board class
        (AcceptedOrders is a TArray of structs)."""
        self.px = O_PX
        for n, d, a in self.plist(self.r.cls):
            if _SUFFIX.sub("", n) == lr.ACCEPTED_PROP:
                for off in (0x78, 0x70, 0x80, 0x68):
                    q, = struct.unpack_from("<Q", d, off)
                    dd = self.p.read(q, 0x30) if _isptr(q) else None
                    if dd and any(v & ~1 == a for v in struct.unpack_from("<4Q", dd, 8)):
                        self.px = off - 8       # Inner sits one slot after the first specific slot
                        return
        # not found: keep the observed default

    def propinfo(self, a):
        d = self.prop(a)
        return (self.ftype(d), struct.unpack_from("<i", d, self.r.o_poff)[0],
                struct.unpack_from("<i", d, self.r.o_psize)[0], d)

    def struct_size(self, ustruct):
        n = struct.unpack("<i", self.read(ustruct + O_PROPSIZE, 4))[0]
        if not 0 < n <= 0x100000:
            raise RecipeError("struct size implausible")
        return n

    # ---- values
    def fname(self, blob, off):
        nid, num = struct.unpack_from("<II", blob, off)
        return self.name(nid, num)

    def enum_names(self, e):
        """{value: name} of a UEnum; {} when its name table is not laid out the way this reader
        knows (the value then stays a number, and whoever needs the name fails on that)."""
        out = self.enum_cache.get(e)
        if out is None:
            out = {}
            d = self.read(e, 0x60)
            a, b, n = struct.unpack_from("<QQI", d, 0x40)
            if 0 < n < 2000 and _isptr(a & ~7) and _isptr(b & ~7):
                na, va = self.read(a & ~7, n * 8), self.read(b & ~7, n * 8)
                for i in range(n):
                    out[struct.unpack_from("<q", va, i * 8)[0]] = self.fname(na, i * 8).split("::")[-1]
            self.enum_cache[e] = out
        return out

    def text(self, addr):
        """Display string of the FText at addr: localized, else a generated (number) text.
        None: an empty text."""
        td = self.u64(addr)
        if not td:
            return None
        if not _isptr(td):
            raise RecipeError("text unreadable")
        d = self.p.read(td, 0x40) or self.read(td, 0x38)
        s = self.r._ftext(addr)
        if s is not None:
            return s
        for off in (0x18, 0x20, 0x28):
            s = self.r._fstring(d, off)
            if s:
                return s
        return None

    def val(self, t, size, d, blob, off, base, want, depth=0):
        if t == "IntProperty":
            return struct.unpack_from("<i", blob, off)[0]
        if t == "FloatProperty":
            return struct.unpack_from("<f", blob, off)[0]
        if t == "DoubleProperty":
            return struct.unpack_from("<d", blob, off)[0]
        if t == "BoolProperty":
            _fs, bo, bm, _fm = struct.unpack_from("<4B", d, self.px)
            return bool(blob[off + bo] & bm) if bm else bool(blob[off])
        if t == "ByteProperty":
            return blob[off]
        if t == "EnumProperty":
            v = int.from_bytes(blob[off:off + size], "little")
            e, = struct.unpack_from("<Q", d, self.px + 8)
            return self.enum_names(e).get(v, v) if _isptr(e) else v
        if t == "NameProperty":
            return self.fname(blob, off)
        if t == "TextProperty":
            return self.text(base + off) if base else None
        if t in ("ObjectProperty", "ClassProperty"):
            q, = struct.unpack_from("<Q", blob, off)
            if not q:
                return 0
            self.header(q)              # a pointer that leads nowhere is a torn read, not "empty"
            return q
        if t == "StructProperty":
            st, = struct.unpack_from("<Q", d, self.px)
            if not _isptr(st):
                raise RecipeError("struct property without struct")
            return self.sval(st, blob, off, base, want, depth + 1)
        if t == "ArrayProperty":
            inner, = struct.unpack_from("<Q", d, self.px + 8)
            it, _io, isz, idd = self.propinfo(inner)
            ptr, num, cap = struct.unpack_from("<Qii", blob, off)
            if num == 0 and 0 <= cap <= 4096:
                return []
            if not (0 < num <= cap <= 4096 and _isptr(ptr) and 0 < isz <= 0x10000):
                raise RecipeError("array header implausible")
            data = self.read(ptr, num * isz)
            return [self.val(it, isz, idd, data, i * isz, ptr, want, depth + 1) for i in range(num)]
        if t == "MapProperty":
            kp, vp = struct.unpack_from("<QQ", d, self.px)
            kt, _ko, ks, kd = self.propinfo(kp)
            vt, vo, vs, vd = self.propinfo(vp)
            ptr, num, cap = struct.unpack_from("<Qii", blob, off)
            if num == 0 and 0 <= cap <= 4096:
                return []
            if not (0 < num <= cap <= 4096 and _isptr(ptr) and 0 < ks <= 0x10000 and 0 < vs <= 0x10000):
                raise RecipeError("map header implausible")
            al = 8 if max(ks, vs) >= 8 else 4
            stride = (vo + vs + 8 + al - 1) // al * al      # pair + HashNextId + HashIndex
            data = self.read(ptr, num * stride)
            return [(self.val(kt, ks, kd, data, i * stride, ptr, want, depth + 1),
                     self.val(vt, vs, vd, data, i * stride + vo, ptr, want, depth + 1))
                    for i in range(num)]
        return None

    def sval(self, ustruct, blob, off, base, want, depth=0):
        """{name: value} of the wanted properties (want=None: all) of a struct instance."""
        if depth > 6:
            return {}
        out = {}
        for n, t, o, s, d in self.fields(ustruct):
            if want is None or n in want:
                out[n] = self.val(t, s, d, blob, off + o, base, want, depth)
        return out

    def obj(self, o, want):
        h = self.header(o)
        blob = self.read(o, self.struct_size(h[3]))
        return self.sval(h[3], blob, 0, o, want)

    def derives(self, c, base):
        n = 0
        while c:
            if c == base:
                return True
            n += 1
            if not _isptr(c) or n > 48:
                raise RecipeError("class chain unreadable")
            c = self.u64(c + self.sup)
        return False


# --------------------------------------------------------------------------------- formatting
def _num(x):
    x = round(float(x), 2)
    return str(int(x)) if x == int(x) else ("%.2f" % x).rstrip("0").rstrip(".")


def _display(amount, unit_name, full, per):
    """The amount the way the game prints it: a share of a full container in g/kg or ml/L."""
    if amount is None or not full or not per or unit_name not in ("Gram", "Ml"):
        return None
    v = float(amount) / per * full
    small, big = ("g", "kg") if unit_name == "Gram" else ("ml", "L")
    if v >= 1000:
        return "%s %s" % (_num(v / 1000.0), big)
    return "%s %s" % (_num(round(v)), small)


def _water_display(units, ml_per_unit=WATER_ML_PER_UNIT):
    v = units * ml_per_unit
    return "%s L" % _num(v / 1000.0) if v >= 1000 else "%s ml" % _num(v)


def _clean(x):
    """Floats that are whole numbers -> int (JSON friendliness); float32 noise rounded."""
    if isinstance(x, float):
        x = round(x, 4)
        return int(x) if x == int(x) else x
    return x


# --------------------------------------------------------------------------------- the reader
_W_ITEM = {"Name", "PackQuantity", "DisplayUnit", "DisplayFullAmount", "ItemType", "Quantity",
           "ReputationLevel"}


class _Recipes:
    def __init__(self, reader):
        self.reader = reader
        self.diag = {}

    # ---- catalogue
    def _collect(self):
        r, R = self.reader, self.R
        objs = r._all_objects()
        r._collect_string_tables(objs)      # FText -> string-table lookups need the tables
        cname, by_class, structs = {}, {}, {}
        want_cls = {"FDFryRecipeData", "FDGrainMillRecipeData", "FDJamJuiceRecipeData",
                    "FDPopcornRecipeData", "FDOvenConfig", "DataTable", "BP_OliveOilPressBench_C",
                    "BP_TomatoWorksBench_C", "BP_FDGameState_C", "WBP_DiaryRecipesPage_C",
                    "FDFryStationConfig", "FDTomatoWorksStockConfig", WRAP_ACTOR_CLASS}
        meta = {"Class", "BlueprintGeneratedClass", "ScriptStruct", "UserDefinedStruct"}
        odd = 0
        for o in objs:
            c = o[3]
            cn = cname.get(c)
            if cn is None:
                try:
                    cn = cname[c] = R.oname(c)
                except RecipeError:
                    # an object that is going away while the table is walked (its class pointer is
                    # stale). Not remembered; a wanted object lost this way shows up as a
                    # difference between the two reads.
                    odd += 1
                    continue
            if cn in meta:
                structs.setdefault(R.name(o[4], o[5]), o[0])
            elif cn in want_cls:
                by_class.setdefault(cn, []).append(o)
        self.by_class, self.structs = by_class, structs
        item_base = structs.get("BP_ItemDataAsset_C")
        vend_base = structs.get("BP_VendorItemDataAsset_C")
        if not item_base or not vend_base:
            raise RecipeError("item data asset classes not loaded (main menu?)")
        kind = {item_base: 1, vend_base: 2}     # class -> 1 item asset / 2 vendor asset / 0 neither
        self.items, vendors = {}, []
        for o in objs:
            c = o[3]
            if c not in cname:
                continue
            k = kind.get(c)
            if k is None:
                k = 0
                for x in R.chain(c):            # the nearest ancestor that is already known decides
                    if x in kind:
                        k = kind[x]
                        break
                kind[c] = k
            if not k or o[1] & RF_SKIP:
                continue
            if k == 1:
                self.items[o[0]] = None         # decoded lazily
            else:
                vendors.append(o[0])
        self.item_class = {a: cname[R.header(a)[3]] for a in self.items}
        self.item_path = {a: R.opath(a) for a in self.items}
        self.by_core = {}
        for a, path in self.item_path.items():
            if not path.startswith("/") or "." not in path:
                raise RecipeError("item asset path unreadable")
            self.by_core.setdefault(path.rsplit(".", 1)[-1], a)
        self.vendors_of, self.vendor_qty = {}, {}
        for v in vendors:
            ii = R.obj(v, {"ItemInfo", "CoreInfo", "Quantity"}).get("ItemInfo")
            if ii is None:
                continue                # a vendor asset of another kind: its class has no ItemInfo
            core = _req(ii, "CoreInfo", "Quantity")["CoreInfo"]
            if core:
                path = R.opath(v)
                if not path.startswith("/"):
                    raise RecipeError("vendor asset path unreadable")
                self.vendors_of.setdefault(core, []).append(path)
                q = ii["Quantity"]
                if isinstance(q, int) and q > 0:
                    self.vendor_qty.setdefault(core, q)
        self._pack_for = None
        self.diag["item_assets"] = len(self.items)
        self.diag["vendor_assets"] = len(vendors)
        self.diag["odd_objects"] = odd

    def item(self, addr):
        """Static facts of one item data asset (cached)."""
        it = self.items.get(addr)
        if it is None:
            d = _req(self.R.obj(addr, _W_ITEM), "Name", "PackQuantity", "DisplayUnit", "DisplayFullAmount")
            path = self.item_path[addr]
            vend = sorted(self.vendors_of.get(addr, ()))
            pq = d["PackQuantity"]
            if isinstance(pq, bool) or not isinstance(pq, int) or not 0 <= pq <= 100000:
                raise RecipeError("PackQuantity of %s unreadable" % path)
            pq = pq or 1
            full = d["DisplayFullAmount"]
            full = _number(full, "DisplayFullAmount", 0.0, 1e9) if full is not None else 0.0
            level = d.get("ReputationLevel")
            it = self.items[addr] = {
                "addr": addr, "core": path.rsplit(".", 1)[-1], "core_path": path,
                "name": d["Name"], "pack_quantity": pq,
                "per_container": self.vendor_qty.get(addr) or pq,
                "display_unit": d["DisplayUnit"], "display_full": full,
                "vendor_paths": vend, "stock_paths": vend or [path],
                "pack_of": d.get("ItemType") or 0, "pack_count": d.get("Quantity") or 0,
                "is_pack": bool(self.item_class.get(addr) == PACK_CLASS and d.get("ItemType")
                                and (d.get("Quantity") or 0) > 0),
                "level": level if isinstance(level, int) and not isinstance(level, bool) else None,
            }
        return it

    def usable(self, addr, what):
        """item() of a pointer found in a recipe; it has to be an item this reader knows, with a
        name, and - for a container - with the unit the game prints its uses in."""
        if addr not in self.items:
            raise RecipeError("%s is not a known item asset" % what)
        it = self.item(addr)
        if not isinstance(it["name"], str) or not it["name"].strip() or it["name"] == "?":
            raise RecipeError("name of %s unreadable" % it["core"])
        if it["pack_quantity"] > 1 and not isinstance(it["display_unit"], str):
            raise RecipeError("display unit of %s unreadable" % it["core"])
        return it

    def item_by_name(self, text):
        if not text:
            return None
        for a in list(self.items):
            if self.item(a)["name"] == text:
                return self.item(a)
        return None

    def item_by_asset(self, asset):
        a = self.by_core.get(asset)
        return self.item(a) if a else None

    def pack_for(self, raw):
        """The pack (tray of N pieces) made of raw produce `raw`."""
        if self._pack_for is None:
            m = {}
            for a in list(self.items):
                if self.item_class.get(a) == PACK_CLASS:
                    it = self.item(a)
                    if it["pack_of"] and it["pack_count"] > 0:
                        m.setdefault(it["pack_of"], a)
            self._pack_for = m
        a = self._pack_for.get(raw)
        if not a:
            raise RecipeError("no pack asset for a tray input")
        return a

    # ---- building blocks
    def _ing(self, accepted, amount, label=None, role="ingredient", note=None, optional=False):
        """One ingredient line; accepted = item asset addresses the slot takes (first = primary)."""
        its = [self.usable(a, "an accepted item") for a in accepted if a]
        if not its:
            raise RecipeError("ingredient slot without items")
        amount = _clean(_number(amount, "ingredient amount", 0.0, 100000.0))
        if amount <= 0:
            raise RecipeError("ingredient amount is zero")
        if label is not None and not isinstance(label, str):
            raise RecipeError("slot label unreadable")
        m = its[0]
        unit = "uses" if m["pack_quantity"] > 1 else "pieces"
        # the item's own name when the slot takes exactly one item (the bench's slot label can name
        # something else: "사과" for the apple PACK); the slot label only for "any oil" style slots
        e = {"core": m["core"], "core_path": m["core_path"],
             "name": m["name"] if len(its) == 1 else (label or None), "slot_label": label or None,
             "item_name": m["name"], "amount": amount, "unit": unit, "per_run": False,
             "per_container": m["per_container"], "pack_quantity": m["pack_quantity"],
             "pack": m["is_pack"],
             "display": _display(amount, m["display_unit"], m["display_full"], m["pack_quantity"]),
             "role": role, "stock_path": m["stock_paths"][0], "stock_paths": list(m["stock_paths"]),
             "craftable": False, "optional": bool(optional),
             "disp": (m["display_unit"], m["display_full"], m["pack_quantity"]),
             "alternatives": [{"core": x["core"], "core_path": x["core_path"], "item_name": x["name"],
                               "stock_path": x["stock_paths"][0], "stock_paths": list(x["stock_paths"]),
                               "per_container": x["per_container"], "pack_quantity": x["pack_quantity"],
                               "pack": x["is_pack"], "craftable": False} for x in its[1:]]}
        if note:
            e["note"] = note
        return e

    def _water(self, amount, label=None):
        amount = _clean(_number(amount, "water amount", 0.0, 100000.0))
        if label is not None and not isinstance(label, str):
            raise RecipeError("slot label unreadable")
        return {"core": None, "core_path": None, "name": label or "Water", "item_name": label or "Water",
                "slot_label": label or None, "per_run": False, "water_ml": None, "optional": False,
                "amount": amount, "unit": "water", "per_container": None, "pack_quantity": None,
                "display": _water_display(amount), "role": "water", "stock_path": None,
                "stock_paths": [], "craftable": False, "alternatives": []}

    def _is_water(self, objs):
        return any("WaterPitcher" in self.R.oname(a) for a in objs if a)

    def _product(self, ptr):
        """The item a recipe makes; None for a row without output."""
        return self.usable(ptr, "an output item") if ptr else None

    def _add(self, out, product, bench, rid, output, ings, unlock=None, batch=None, source="",
             verified=False, notes=()):
        key = product["core"]
        if not key:
            raise RecipeError("product without asset name")
        output = _number(output, "output per batch", 1, 1000)
        if unlock is not None:
            _number(unlock, "unlock level", 0, 100000)
        merged = []                          # one line per slot: dough water + glaze water -> one
        for i in ings:
            same = next((m for m in merged if m["core"] == i["core"] and m["role"] == i["role"]
                         and m["unit"] == i["unit"] and m["optional"] == i["optional"]
                         and [a["core"] for a in m["alternatives"]] == [a["core"] for a in i["alternatives"]]),
                        None)
            if same is None:
                merged.append(i)
                continue
            same["amount"] = _clean(same["amount"] + i["amount"])
            if same["unit"] == "water":
                same["display"] = _water_display(same["amount"])
            else:
                it = self.item_by_asset(same["core"])
                same["display"] = it and _display(same["amount"], it["display_unit"], it["display_full"],
                                                  it["pack_quantity"])
        ings = merged
        if not ings:
            raise RecipeError("recipe without ingredients")
        level_inferred = False
        if unlock is None and product.get("level"):
            # no unlock level in the recipe data (olive press, tomato works, packs): the item's own
            # ReputationLevel. Which of the two the game enforces was not established.
            unlock, level_inferred = product["level"], True
        rec = {"name": product["name"], "core_path": product["core_path"], "level_inferred": level_inferred,
               "vendor_path": product["vendor_paths"][0] if product["vendor_paths"] else None,
               "vendor_paths": list(product["vendor_paths"]), "stock_path": product["stock_paths"][0],
               "output": output, "pack_quantity": product["pack_quantity"],
               "bench": bench, "bench_name": None, "recipe_id": rid, "unlock_level": unlock,
               "batch": batch, "source": source, "verified": verified, "notes": list(notes),
               "unconfirmed": bench in UNCONFIRMED_BENCHES, "ingredients": ings}
        if key in out:                       # a second way to make the same product
            out[key].setdefault("variants", []).append(rec)
        else:
            out[key] = rec

    def _table_rows(self, table, row_struct_name):
        """[(row name, row address, row struct)] of a UDataTable whose RowStruct has that name
        ([] for a table of other rows)."""
        R = self.R
        d = R.read(table, 0x90)
        for off in range(0x28, 0x48, 8):        # RowStruct, directly followed by RowMap
            rs, = struct.unpack_from("<Q", d, off)
            if not _isptr(rs) or not self.reader._header(rs):
                continue
            try:                                # any pointer may sit here in a table of another kind
                found = R.oname(rs) == row_struct_name
            except RecipeError:
                continue
            if found:
                ptr, num, cap = struct.unpack_from("<Qii", d, off + 8)
                if num == 0 and 0 <= cap <= 4096:
                    return []
                if not (0 < num <= cap <= 4096 and _isptr(ptr)):
                    raise RecipeError("data table header implausible")
                data = R.read(ptr, num * 0x18)   # TPair<FName, uint8*> + hash links
                rows = []
                for i in range(num):
                    row, = struct.unpack_from("<Q", data, i * 0x18 + 8)
                    if not _isptr(row):
                        raise RecipeError("data table row unreadable")
                    rows.append((R.fname(data, i * 0x18), row, rs))
                return rows
        return []

    # ---- sources
    def _oven(self, out):
        R = self.R
        cfg = None
        for o in self.by_class.get("FDOvenConfig", ()):
            if not o[1] & RF_SKIP:
                cfg = _req(R.obj(o[0], {"PackageGroups", "Item", "FirewoodItem"}), "PackageGroups", "FirewoodItem")
                break
        if cfg is None:
            raise RecipeError("oven config not found")
        groups = cfg["PackageGroups"]
        if not cfg["FirewoodItem"]:
            raise RecipeError("oven firewood item not set")
        want = {"OutputItem", "Inputs", "AcceptedItems", "PerUnit", "bWater", "bTray", "DisplayName",
                "PackageGroup", "DefaultBatch", "MaxBatch", "UnlockLevel", "bInRecipeList",
                "bOvenNeedsFire", "BakeSeconds"}
        n = 0
        for t in self.by_class.get("DataTable", ()):
            for rid, row, rs in self._table_rows(t[0], "FDOvenRecipeRow"):
                d = _req(R.sval(rs, R.read(row, R.struct_size(rs)), 0, row, want),
                         "OutputItem", "Inputs", "PackageGroup", "MaxBatch", "DefaultBatch", "UnlockLevel")
                prod = self._product(d["OutputItem"])
                if prod is None:
                    continue
                ings = []
                for i in d["Inputs"]:
                    _req(i, "AcceptedItems", "PerUnit", "bWater", "bTray", "DisplayName")
                    if i["bWater"]:
                        ings.append(self._water(i["PerUnit"], i["DisplayName"]))
                        ings[-1]["water_ml"] = WATER_ML_PER_UNIT    # seen: 60 units shown as "1.2 L"
                        continue
                    acc = [a for a in i["AcceptedItems"] if a]
                    if i["bTray"]:
                        # a tray slot takes the PACK of the listed produce, PerUnit packs per unit
                        # (seen: the oven's carrot slots hold DA_CarrotPackage item packages, and
                        # three carrot cakes used up three packs and no loose carrot)
                        acc = [self.pack_for(a) for a in acc]
                    ings.append(self._ing(acc, i["PerUnit"], i["DisplayName"]))
                g = d["PackageGroup"]
                if isinstance(g, bool) or not isinstance(g, int) or not 0 <= g < len(groups):
                    raise RecipeError("oven package group unreadable")
                ings.append(self._ing([_req(groups[g], "Item")["Item"]], 1, role="packaging"))
                # Every oven recipe burns wood - bread too (bOvenNeedsFire only says whether the
                # oven must be lit before the dough work). The amount is not in the data:
                # observed 1 log per RUN at batch 2 and 3, not per unit.
                fw = self._ing([cfg["FirewoodItem"]], 1, role="fuel")
                fw["per_run"] = True
                ings.append(fw)
                self._add(out, prod, "BP_OvenBench", rid, 1, ings, d["UnlockLevel"],
                          {"min": 1, "max": _number(d["MaxBatch"], "MaxBatch", 1, 1000),
                           "default": d["DefaultBatch"]},
                          "DT_OvenRecipes", True, ["bake %ss" % _num(d.get("BakeSeconds") or 0)])
                n += 1
        if not n:
            raise RecipeError("oven recipe table not found")
        self.diag["oven"] = n

    def _fry(self, out):
        R = self.R
        want = {"OutputItem", "DefaultBatch", "Inputs", "AcceptedItems", "PerBatch",
                "DisplayNameOverride", "ConsumeRule", "Packing", "ItemsPerPackage", "UnlockLevel"}
        n = 0
        tuning = None
        for o in sorted(self.by_class.get("FDFryStationConfig", ()), key=lambda o: bool(o[1] & RF_SKIP)):
            # the bench only runs MinBatch, MinBatch + BatchStep ... batches
            tuning = _req(_req(R.obj(o[0], {"Tuning", "MinBatch", "BatchStep"}), "Tuning")["Tuning"],
                          "MinBatch", "BatchStep")
            if tuning["MinBatch"]:
                break
        if tuning is None:
            raise RecipeError("fry station config not found")
        lo = int(_number(tuning["MinBatch"], "fry MinBatch", 1, 1000))
        step = int(_number(tuning["BatchStep"], "fry BatchStep", 1, 1000))
        for o in self.by_class.get("FDFryRecipeData", ()):
            if o[1] & RF_SKIP:
                continue
            d = _req(R.obj(o[0], want), "OutputItem", "Inputs", "DefaultBatch", "UnlockLevel", "Packing")
            prod = self._product(d["OutputItem"])
            if prod is None:
                continue
            ings = []
            for i in d["Inputs"]:
                _req(i, "AcceptedItems", "PerBatch", "DisplayNameOverride", "ConsumeRule")
                acc = [a for a in i["AcceptedItems"] if a]
                label = i["DisplayNameOverride"] or None
                if self._is_water(acc):
                    ings.append(self._water(i["PerBatch"], label))
                    continue
                rule = i["ConsumeRule"]
                if not isinstance(rule, str):
                    raise RecipeError("fry ConsumeRule unreadable")
                ings.append(self._ing(acc, i["PerBatch"], label,
                                      "packaging" if rule == "PerPackage" else "ingredient",
                                      "only consumed when used" if rule == "IfUsed" else None,
                                      optional=rule == "IfUsed"))
            per_pack = (d["Packing"] or {}).get("ItemsPerPackage")
            self._add(out, prod, "BP_FryStationBench", R.oname(o[0]), 1, ings,
                      d["UnlockLevel"], {"min": lo, "max": None, "step": step,
                                         "default": d["DefaultBatch"]},
                      "FDFryRecipeData", False,
                      ["output 1 package per batch is inferred (1 package item per batch, "
                       "%s pieces per package)" % per_pack])
            n += 1
        self.diag["fry"] = n

    def _grain(self, out):
        R = self.R
        n = 0
        for o in self.by_class.get("FDGrainMillRecipeData", ()):
            if o[1] & RF_SKIP:
                continue
            d = _req(R.obj(o[0], {"Recipes", "RecipeId", "InputItem", "InputPerBatch", "SackItem",
                                  "SacksPerBatch", "OutputItem", "OutputPerBatch", "UnlockLevel",
                                  "MinBatch", "MaxBatch", "SackLabel"}), "Recipes")
            for rc in d["Recipes"]:
                _req(rc, "RecipeId", "InputItem", "InputPerBatch", "SackItem", "SacksPerBatch",
                     "OutputItem", "OutputPerBatch", "UnlockLevel", "MinBatch", "MaxBatch")
                prod = self._product(rc["OutputItem"])
                if prod is None:
                    continue
                ings = [self._ing([rc["InputItem"]], rc["InputPerBatch"]),
                        self._ing([rc["SackItem"]], rc["SacksPerBatch"], rc.get("SackLabel"),
                                  "packaging")]
                self._add(out, prod, "BP_GrainMillBench", rc["RecipeId"],
                          rc["OutputPerBatch"], ings, rc["UnlockLevel"],
                          {"min": rc["MinBatch"], "max": rc["MaxBatch"], "default": None},
                          "FDGrainMillRecipeData", False)
                n += 1
        self.diag["grain_mill"] = n

    def _jam(self, out):
        R = self.R
        roles = {"Water": "water", "Container": "packaging", "Fuel": "fuel"}
        n = 0
        for o in self.by_class.get("FDJamJuiceRecipeData", ()):
            if o[1] & RF_SKIP:
                continue
            d = _req(R.obj(o[0], {"Recipes", "RecipeId", "OutputItem", "OutputPerBatch", "UnlockLevel",
                                  "MinBatch", "MaxBatch", "Inputs", "Group", "AcceptedItems",
                                  "DisplayName", "TenthsPerBatch", "Path"}), "Recipes")
            for rc in d["Recipes"]:
                _req(rc, "RecipeId", "OutputItem", "OutputPerBatch", "UnlockLevel", "MinBatch",
                     "MaxBatch", "Inputs")
                prod = self._product(rc["OutputItem"])
                if prod is None:
                    continue
                ings = []
                for i in rc["Inputs"]:
                    _req(i, "Group", "AcceptedItems", "DisplayName", "TenthsPerBatch")
                    if not isinstance(i["Group"], str):
                        raise RecipeError("jam input group unreadable")
                    amt = _number(i["TenthsPerBatch"], "TenthsPerBatch", 0, 1000000) / 10.0
                    role = roles.get(i["Group"], "ingredient")
                    acc = [a for a in i["AcceptedItems"] if a]
                    if role == "water" or not acc:
                        ings.append(self._water(amt, i["DisplayName"]))
                        ings[-1]["note"] = "pitcher units are not confirmed for this bench"
                    else:
                        ings.append(self._ing(acc, amt, i["DisplayName"], role))
                self._add(out, prod, "BP_JamAndJuiceBench", rc["RecipeId"],
                          rc["OutputPerBatch"], ings, rc["UnlockLevel"],
                          {"min": rc["MinBatch"], "max": rc["MaxBatch"], "default": None},
                          "FDJamJuiceRecipeData", False, ["path: %s" % rc.get("Path")])
                n += 1
        self.diag["jam_juice"] = n

    def _popcorn(self, out):
        R = self.R
        n = 0
        for o in self.by_class.get("FDPopcornRecipeData", ()):
            if o[1] & RF_SKIP:
                continue
            d = _req(R.obj(o[0], {"Recipes", "RecipeId", "UnlockLevel", "MinBatch", "MaxBatch", "Cobs",
                                  "Oil", "AcceptedItems", "PerBatch", "SeasonPasses", "Ingredient",
                                  "CartonItem", "CartonsPerBatch", "OutputItem"}), "Recipes")
            for rc in d["Recipes"]:
                _req(rc, "RecipeId", "UnlockLevel", "MinBatch", "MaxBatch", "Cobs", "Oil",
                     "SeasonPasses", "CartonItem", "CartonsPerBatch", "OutputItem")
                prod = self._product(rc["OutputItem"])
                if prod is None:
                    continue
                cobs, oil = _req(rc["Cobs"], "AcceptedItems", "PerBatch"), _req(rc["Oil"], "AcceptedItems", "PerBatch")
                ings = [self._ing(cobs["AcceptedItems"], cobs["PerBatch"]),
                        self._ing(oil["AcceptedItems"], oil["PerBatch"])]
                for sp in rc["SeasonPasses"]:
                    g = _req(_req(sp, "Ingredient")["Ingredient"], "AcceptedItems", "PerBatch")
                    ings.append(self._ing(g["AcceptedItems"], g["PerBatch"]))
                cartons = int(_number(rc["CartonsPerBatch"], "CartonsPerBatch", 1, 1000))
                ings.append(self._ing([rc["CartonItem"]], cartons, role="packaging"))
                self._add(out, prod, "BP_PopcornBench", rc["RecipeId"], cartons, ings,
                          rc["UnlockLevel"],
                          {"min": rc["MinBatch"], "max": rc["MaxBatch"], "default": None},
                          "FDPopcornRecipeData", True)
                n += 1
        self.diag["popcorn"] = n

    def _bench_struct(self, out, cls_name, bench, prop):
        """STR_RecipeForBench recipes stored on a bench blueprint's class default object."""
        R = self.R
        cdo = live = None
        for o in self.by_class.get(cls_name, ()):
            if o[1] & 0x10:
                cdo = o[0]
            elif not o[1] & RF_SKIP:
                live = o[0]
        src = cdo or live
        if not src:
            self.diag[bench] = "class not loaded"
            return
        d = _req(R.obj(src, {prop, "FirewoodPerBatch", "CoreInfo", "OutputName", "OutputCount",
                             "Ingredients", "DisplayName", "MinRequiredCount", "MaxCount",
                             "CountPerBatch", "bIsFuel", "BenchSteps", "RecipeWindowDefaultBatch"}), prop)
        v = d[prop]
        recs = v if isinstance(v, list) else [("", v)]
        fire = d.get("FirewoodPerBatch")
        groups = self._stock_groups()
        n = 0
        for rid, rc in recs:
            _req(rc, "CoreInfo", "Ingredients", "OutputCount")
            if not isinstance(rid, str):
                raise RecipeError("recipe key unreadable")
            prod, how = (self.item(rc["CoreInfo"]) if rc["CoreInfo"] in self.items else None), "CoreInfo"
            if not prod and rid.startswith("Recipe"):
                prod, how = self.item_by_asset("DA_" + rid[len("Recipe"):]), "recipe key"
            if not prod:
                prod, how = self.item_by_name(rc.get("OutputName")), "output name"
            if not prod:
                raise RecipeError("product of %s not found" % (rid or prop))
            prod = self.usable(prod["addr"], "an output item")
            ings = []
            for i in rc["Ingredients"]:
                _req(i, "CoreInfo", "CountPerBatch", "DisplayName")
                amt = i["CountPerBatch"]
                core = i["CoreInfo"]
                if core in self.items:
                    acc = [core] + [a for a in groups.get(core, ()) if a != core]
                    ings.append(self._ing(acc, amt, i["DisplayName"],
                                          "packaging" if i.get("bIsFuel") else "ingredient"))
                elif core and not self._is_water([core]):
                    raise RecipeError("bench ingredient is not a known item asset")
                else:
                    ings.append(self._water(amt, i["DisplayName"]))
            notes = ["product matched by %s" % how]
            if fire and "Cook" in (rc.get("BenchSteps") or ()):
                fw = self.item_by_asset("DA_FireWood")
                if not fw:
                    raise RecipeError("firewood item not found")
                ings.append(self._ing([fw["addr"]], fire, role="fuel",
                                      note="FirewoodPerBatch of the bench (recipes with a Cook step)"))
            mn = rc["OutputCount"] or 1
            _number(mn, "OutputCount", 1, 1000)
            if mn > 1:
                notes.append("the bench starts at %d batches (OutputCount / MinRequiredCount)" % mn)
            self._add(out, prod, bench, rid or prop, 1, ings, None,
                      {"min": mn, "max": None, "default": d.get("RecipeWindowDefaultBatch")},
                      "%s.%s" % (cls_name, prop), False, notes)
            n += 1
        self.diag[bench] = n

    def _stock_groups(self):
        """{item: [items of the same mergeable bench stock group]} - "any oil" of the tomato bench."""
        out = {}
        for o in self.by_class.get("FDTomatoWorksStockConfig", ()):
            if o[1] & RF_SKIP:
                continue
            d = self.R.obj(o[0], {"Groups", "MergeableKeys"})
            for g in d.get("Groups") or ():
                keys = [k for k in g.get("MergeableKeys") or () if k in self.items]
                if len(keys) > 1:
                    for k in keys:
                        out[k] = keys
        return out

    def _packs(self, out):
        tray, film = self.item_by_asset("DA_PackageTray"), self.item_by_asset("DA_PackagingFilm")
        if not tray or not film:
            raise RecipeError("tray / wrap item not found")
        uses_per_roll = WRAP_USES_PER_ROLL
        for o in self.by_class.get(WRAP_ACTOR_CLASS, ()):
            if o[1] & 0x10:             # the class default object of the roll actor: a new roll
                v = self.R.obj(o[0], {"RemainingUses"}).get("RemainingUses")
                if isinstance(v, int) and 0 < v <= 10000:
                    uses_per_roll = v
        n = 0
        for a in list(self.items):
            if self.item_class.get(a) != PACK_CLASS:
                continue
            it = self.item(a)
            if not it["pack_of"] and it["pack_count"] <= 0:
                continue                # not a pack of anything
            if it["pack_of"] not in self.items or it["pack_count"] <= 0:
                raise RecipeError("pack %s unreadable" % it["core"])
            it = self.usable(a, "a pack")
            ings = [self._ing([it["pack_of"]], it["pack_count"])]
            # not in any recipe structure; observed on 20 packs: 1 tray and 1 use of wrap per pack
            ings.append(self._ing([tray["addr"]], 1, role="packaging"))
            ings[-1]["counter"] = "#PackageTrayCount"
            e = self._ing([film["addr"]], 1, role="packaging")
            e.update(unit="uses", per_container=uses_per_roll, counter="#PlasticWrapCount",
                     uses_per_unit=uses_per_roll)
            ings.append(e)
            self._add(out, it, "BP_WashAndPackageBench", it["core"], 1, ings, None, None,
                      "BP_ItemPackDataAsset_C.ItemType/Quantity", False,
                      ["pieces per pack are the pack asset's own data; tray and film are inferred"])
            n += 1
        self.diag["packs"] = n

    # ---- extras
    def farm_state(self):
        st = {"ranch_level": None, "unlocked_blueprints": []}
        for o in self.by_class.get("BP_FDGameState_C", ()):
            if o[1] & RF_SKIP:
                continue
            try:
                d = self.R.obj(o[0], {"ReputationLevel", "UnlockedBlueprints"})
            except (RecipeError,) + _READ_ERRORS:
                continue
            lv = d.get("ReputationLevel")
            if isinstance(lv, int) and 0 < lv <= 1000:
                st["ranch_level"] = lv
            st["unlocked_blueprints"] = [x for x in d.get("UnlockedBlueprints") or () if x]
        return st

    def _bench_names(self):
        names = {}
        for o in self.by_class.get("WBP_DiaryRecipesPage_C", ()):
            if o[1] & RF_SKIP:
                continue
            d = self.R.obj(o[0], {"Stations", "BlueprintRow", "Name"})
            for s in d.get("Stations") or ():
                if s.get("BlueprintRow") and s.get("Name"):
                    names[s["BlueprintRow"]] = s["Name"]
        # benches the diary page does not list (wash & package): the build menu's name
        for t in self.by_class.get("DataTable", ()):
            for rid, row, rs in self._table_rows(t[0], "F_BlueprintInfo"):
                if rid in names:
                    continue
                v = self.R.sval(rs, self.R.read(row, self.R.struct_size(rs)), 0, row,
                                {"ShownName"}).get("ShownName")
                if v and isinstance(v, str):
                    names[rid] = v
        return names

    @staticmethod
    def _check(key, rec):
        """Last look at a finished recipe: None, or why it must not be shown."""
        if not key or not isinstance(rec.get("name"), str) or not rec["name"].strip():
            return "no name"
        if not rec["ingredients"]:
            return "no ingredients"
        b = rec.get("batch") or {}
        for k in ("min", "max", "step"):
            v = b.get(k)
            if v is not None and (isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 100000):
                return "batch %s unreadable" % k
        if rec["bench"] == "BP_FryStationBench" and not (b.get("min") and b.get("step")):
            return "fry batch step unknown"
        for i in rec["ingredients"]:
            if not isinstance(i.get("name"), str) or not i["name"].strip() or i["name"] == "?":
                return "ingredient without name"
            if i["unit"] == "water":
                continue
            for a in [i] + i["alternatives"]:
                if not a["core"] or not str(a["core_path"]).startswith("/") or not a["per_container"] \
                        or not isinstance(a["item_name"], str):
                    return "ingredient item unreadable"
            if i["unit"] == "uses" and not i.get("uses_per_unit") and not i["display"]:
                return "container without display unit"
        return None

    # ---- all
    def read(self):
        t0 = time.time()
        r = self.reader
        if not r.ready or not r.p or not r.p.alive():
            r.read_orders()                      # locate (raises ProcessLookupError / OrderBoardNotFound)
        if not r.gobj:
            raise RecipeError("object table not found")
        for nid in [k for k, v in list(r.names.items()) if v == "?"]:
            r.names.pop(nid, None)               # a failed name read is remembered as "?": read it again
        self.diag = {"errors": []}
        self.R = _R(r)
        self._collect()
        out = {}
        for fn, args in ((self._oven, ()), (self._fry, ()), (self._grain, ()), (self._jam, ()),
                         (self._popcorn, ()),
                         (self._bench_struct, ("BP_OliveOilPressBench_C", "BP_OliveOilPressBench", "RecipeInfo")),
                         (self._bench_struct, ("BP_TomatoWorksBench_C", "BP_TomatoWorksBench", "RecipeMap")),
                         (self._packs, ())):
            part = {}
            try:
                fn(part, *args)
            except (RecipeError,) + _READ_ERRORS as e:
                # nothing of a source that could not be read to its end is kept
                self.diag["errors"].append("%s%s: %s: %s" % (fn.__name__, args[1:2] or "", type(e).__name__, e))
                continue
            for key, rec in part.items():
                if key in out:
                    out[key].setdefault("variants", []).extend([rec] + rec.pop("variants", []))
                else:
                    out[key] = rec
        if not out:
            raise RecipeError("no recipes found: %s" % "; ".join(self.diag["errors"]))
        try:
            names = self._bench_names()
        except (RecipeError,) + _READ_ERRORS as e:
            names = {}
            self.diag["errors"].append("_bench_names: %s: %s" % (type(e).__name__, e))
        state = self.farm_state()
        labels = {}                         # accepted item set -> the game's label for such a slot
        for rec in out.values():
            for i in rec["ingredients"]:
                if i["alternatives"] and i.get("slot_label"):
                    labels.setdefault(frozenset([i["core"]] + [a["core"] for a in i["alternatives"]]),
                                      i["slot_label"])
        for rec in list(out.values()):
            for v in [rec] + rec.get("variants", []):
                v["bench_name"] = names.get(v["bench"])
                for i in v["ingredients"]:
                    i["craftable"] = i["core"] in out
                    for a in i["alternatives"]:
                        a["craftable"] = a["core"] in out
                    if i["alternatives"] and not i["name"]:
                        # a several-item slot without a label of its own (popcorn oil): the label
                        # the game uses for the same set elsewhere, else the accepted names
                        i["name"] = labels.get(frozenset([i["core"]] + [a["core"] for a in i["alternatives"]])) \
                            or " / ".join([i["item_name"] or i["core"]] +
                                          [a["item_name"] or a["core"] for a in i["alternatives"]])
                    if not i["name"]:
                        i["name"] = i["item_name"] or i["core"] or "?"
        for key, rec in list(out.items()):
            why = self._check(key, rec)
            if why:
                del out[key]
                self.diag["errors"].append("%s: %s" % (key or "?", why))
        if not out:
            raise RecipeError("no usable recipes: %s" % "; ".join(self.diag["errors"]))
        self.diag["recipes"] = len(out)
        self.diag["farm"] = state
        self.diag["seconds"] = round(time.time() - t0, 3)
        return out


# ---------------------------------------------------------------------------------- public API
_lock = sr._lock              # one lock for everything that reads through the shared reader
_cache = {"key": None, "data": None, "rc": None, "retry": 0.0, "diag": {}}
_retry = {"sig": None, "n": 0}    # the same failure again and again: retry less and less often


def _reader_of(reader):
    if reader is None:
        if lr._reader is None:
            lr.read_orders()            # creates the shared reader (ProcessLookupError / OrderBoardNotFound)
        reader = lr._reader
    if not reader.ready or not reader.p or not reader.p.alive():
        reader.read_orders()            # locate (the order reader normally did this already)
    return reader


def _convert(raw):
    """The reader's rows -> the published recipes (see the module docstring)."""
    out = {}
    for key, r in raw.items():
        ings = []
        for i in r["ingredients"]:
            acc = []
            if i["unit"] != "water":
                for a in [i] + list(i["alternatives"]):
                    acc.append({"key": a["core"], "name": a["item_name"], "core_path": a["core_path"],
                                "vendor_path": a["stock_path"] if a["stock_path"] != a["core_path"] else None,
                                "per_container": a["per_container"] or 1,
                                "pack": bool(a.get("pack"))})
            ings.append({"key": i["core"] or "water", "name": i["name"], "amount": i["amount"],
                         "unit": i["unit"], "role": i["role"], "per_run": bool(i.get("per_run")),
                         "optional": bool(i.get("optional")),
                         "accepts": acc, "per_container": i["per_container"],
                         "disp": i.get("disp"), "water_ml": i.get("water_ml"),
                         "counter": i.get("counter"), "uses_per_unit": i.get("uses_per_unit"),
                         "slot_label": i.get("slot_label"), "note": i.get("note")})
        b = r.get("batch") or {}
        out[key] = {"name": r["name"], "vendor_path": r["vendor_path"], "core_path": r["core_path"],
                    "output": r["output"], "bench": r["bench"], "bench_name": r["bench_name"],
                    "recipe_id": r["recipe_id"], "unlock_level": r["unlock_level"],
                    "level_inferred": bool(r.get("level_inferred")),
                    "unconfirmed": bool(r.get("unconfirmed")),
                    "batch": {"min": b.get("min"), "max": b.get("max"), "step": b.get("step"),
                              "default": b.get("default")},
                    "alternative_recipes": len(r.get("variants", ())), "ingredients": ings}
    return out


def _read_agreed(reader):
    """Read everything twice; a recipe counts when two complete reads gave exactly the same for it
    (a third read decides where the first two differ - a single failed or torn read then costs
    nothing but time). -> (recipes, the last reader object, diagnostics incl. "errors": what is
    still not right and should be read again later). Raises RecipeError when nothing agrees."""
    reads, fails, rc, last = [], [], None, None
    for attempt in range(3):
        one = _Recipes(reader)
        try:
            data = _convert(one.read())
        except (RecipeError,) + _READ_ERRORS as e:
            fails.append("read %d: %s: %s" % (attempt + 1, type(e).__name__, e))
            last = None
            continue
        reads.append(data)
        rc = last = one
        if len(reads) == 2 and reads[0] == reads[1]:
            break
    if not reads:
        raise RecipeError("recipes could not be read: %s" % "; ".join(fails))
    data, unsure = {}, []
    for key in sorted(set().union(*reads)):
        got = [d[key] for d in reads if key in d]
        pick = next((g for i, g in enumerate(got) if g in got[i + 1:]), None)
        if pick is None:
            unsure.append(key)
        else:
            data[key] = pick
    errors = []
    if len(reads) < 2:
        errors += fails
    if last is None:
        errors.append(fails[-1])
    else:
        errors += last.diag["errors"]       # what the latest read still could not read
    if unsure:
        errors.append("reads disagree: %s" % ", ".join(unsure))
    if not data:
        raise RecipeError("recipes could not be read twice the same: %s" % "; ".join(errors or fails))
    diag = dict(rc.diag, errors=errors, reads=len(reads), failed_reads=list(fails), recipes=len(data))
    return data, rc, diag


def _retry_in(errors):
    """Seconds until the next attempt: RETRY_STEPS, one step further each time the SAME thing
    failed again (a lasting failure must not stall the worker thread every minute)."""
    sig = tuple(sorted(str(e).split(":")[0] for e in errors))
    _retry["n"] = _retry["n"] + 1 if _retry["sig"] == sig else 0
    _retry["sig"] = sig
    return RETRY_STEPS[min(_retry["n"], len(RETRY_STEPS) - 1)]


def read_recipes(reader=None, refresh=False):
    """{product item asset name: recipe} - see the module docstring. Read once per (game process,
    world); the first call walks the object table twice (about 2.5 s): worker thread only.
    refresh=True re-reads (the names are in the game's language at the time of reading). The
    returned dict is the cached object: treat it as read-only. Products of a recipe source that
    could not be read are absent (info()["errors"]); that is read again later by itself.
    Raises RecipeError when nothing can be read, ProcessLookupError when the game is not running,
    live_reader.OrderBoardNotFound in the main menu / while loading."""
    with _lock:
        reader = _reader_of(reader)
        key = (reader.p.pid, reader.board)
        now = time.time()
        same = _cache["key"] == key and _cache["data"] is not None
        if refresh or not same or (_cache["retry"] and now >= _cache["retry"]):
            if not same:
                _retry.update(sig=None, n=0)
            try:
                data, rc, diag = _read_agreed(reader)
            except RecipeError as e:
                if same and not refresh:        # keep what was read before, try again later
                    _cache["retry"] = time.time() + _retry_in([str(e)])
                    _cache["diag"] = dict(_cache["diag"], errors=[str(e)])
                    return _cache["data"]
                raise
            if same and not refresh:
                # a retry: what was confirmed before stays unless this read confirmed it anew
                data = dict(_cache["data"], **data)
            if not diag["errors"]:
                _retry.update(sig=None, n=0)
            _cache.update(key=key, data=data, rc=rc, diag=diag,
                          retry=time.time() + _retry_in(diag["errors"]) if diag["errors"] else 0.0)
        return _cache["data"]


def read_farm_state(reader=None):
    """{"ranch_level": int|None, "unlocked_blueprints": [bench blueprint names]} read NOW (one small
    read; needs read_recipes() to have run for this world, which it does itself). ranch_level is
    BP_FDGameState_C.ReputationLevel, the level recipes' unlock_level is compared with."""
    with _lock:
        read_recipes(reader)
        try:
            return _cache["rc"].farm_state()
        except (RecipeError,) + _READ_ERRORS:
            return {"ranch_level": None, "unlocked_blueprints": []}


def info():
    """Diagnostics of the last recipe read (per-source counts, errors, timing). No memory access."""
    with _lock:
        return dict(_cache["diag"])


# ------------------------------------------------------------------------------------- arithmetic
def _show(ing, amount):
    """An amount of an ingredient the way the game prints it: g / kg / ml / L for uses of a
    container, a plain number for pieces (and for uses the game has no unit for)."""
    if ing["unit"] == "uses" and ing.get("disp"):
        s = _display(amount, *ing["disp"])
        if s:
            return s
    return _num(amount)


def _crafts(recipe, missing):
    """(batches to run for `missing` units, runs of the bench) - rounded up to what the bench can
    really run: at least its minimum batch, then in its batch steps (fry station: 2, 4, 6 ...)."""
    b = recipe.get("batch") or {}
    out_n = max(1, int(recipe.get("output") or 1))
    lo = max(1, int(b.get("min") or 1))
    step = max(1, int(b.get("step") or 1))
    n = max(lo, -(-int(missing) // out_n))
    n = lo + -(-(n - lo) // step) * step
    mx = int(b.get("max") or 0)
    return n, (-(-n // mx) if mx > 0 else 1)


def _is_pack(a, recipes):
    """Is this accepted item a produce pack? The reader says so ("pack"); a pack is also known by
    its own recipe at the wash-and-package bench (recipes read without that flag)."""
    if a.get("pack"):
        return True
    r = recipes.get(a.get("key"))
    return bool(r and r.get("bench") == WASH_BENCH)


def _crops(key, recipe, crafts, recipes, on_hand=None, used=None, doubt=None, marks=None):
    """The crops behind `crafts` batches of a product -> [{"accept", "ing", "name", "required",
    "direct", "via": [intermediate names], "marks": set}], one entry per crop, in the order they
    are met.

    A crop is what a single-item ingredient slot takes as a produce pack, or as loose raw pieces at
    the grain mill (wheat). A single-item slot whose item has a recipe of its own (jam, flour,
    syrup ...) is an intermediate: what of it is still lacking - on_hand(accept, ingredient) is
    taken off; on_hand None: nothing counts as being there - is turned into batches of that
    recipe, and the crops of those are added (CROP_DEPTH levels, never in a circle). Slots that
    take several items ("any oil") can be filled with bought goods and are not followed;
    packaging, fuel, water and optional seasonings are no crops.

    used   {core path: what of that intermediate's stock is already given away}: pass the SAME
           dict for every product so that one sack of flour is not counted for two of them.
    doubt  doubt(accept, lacking) -> set of marks for what is derived from that intermediate's
           count ("~" count not certain, "?" stale, "max" count unknown); they are put on the
           crops below it ("marks") and collected in `marks` for the product as a whole."""
    found = {}
    used = {} if used is None else used

    def walk(rec, n, via, depth, seen, flags):
        for i in rec["ingredients"]:
            if i.get("role") != "ingredient" or i.get("unit") == "water" or i.get("amount") is None \
                    or i.get("optional") or i.get("per_run") or len(i.get("accepts") or ()) != 1:
                continue
            a = i["accepts"][0]
            req = n * i["amount"]
            sub = recipes.get(a.get("key"))
            if _is_pack(a, recipes) or (sub is None and rec.get("bench") == MILL_BENCH
                                        and i["unit"] == "pieces"):
                e = found.setdefault(a["core_path"], {"accept": a, "ing": i, "name": a.get("name") or i["name"],
                                                      "required": 0, "direct": False, "via": [],
                                                      "marks": set()})
                e["required"] += int(math.ceil(req - EPS))      # half a pack cannot be loaded
                e["marks"] |= flags
                if via is None:
                    e["direct"] = True
                elif via not in e["via"]:
                    e["via"].append(via)
            elif sub is not None and sub.get("bench") != WASH_BENCH and depth < CROP_DEPTH \
                    and a["key"] not in seen:
                cp = a["core_path"]
                lack = req
                if on_hand is not None:     # the same intermediate is needed at several places
                    take = min(req, max(0.0, on_hand(a, i) - used.get(cp, 0.0)))
                    used[cp] = used.get(cp, 0.0) + take
                    lack = req - take
                below = flags
                if doubt is not None:
                    d = doubt(a, lack > EPS)
                    if d:
                        below = flags | d
                        if marks is not None:
                            marks.update(d)
                if lack <= EPS:
                    continue                # enough of the intermediate is there already
                # one batch of it gives "output" containers of per_container uses (or pieces)
                per = (a.get("per_container") or 1) if i["unit"] == "uses" else 1
                units = int(math.ceil(lack / float(per) - EPS))
                walk(sub, _crafts(sub, units)[0], sub.get("name") or a.get("name") or a["key"],
                     depth + 1, seen | {a["key"]}, below)

    walk(recipe, crafts, None, 0, {key}, frozenset())
    return list(found.values())


def plan(orders, stock, cores, recipes, farm=None, hold=None):
    """What an overlay shows under each ordered item that is made of crops. Pure arithmetic.

    orders   read_orders() result
    stock    read_stock() result of this cycle, or None / anything else when the have numbers are
             not known (then the amounts are for the whole ordered quantity, without "have")
    cores    stock_reader.read_core_stock() result of the same pass, or None (then the lines carry
             the required amounts only)
    recipes  read_recipes() result;  farm: read_farm_state() result or None
    hold     {order item path: ordered quantity to calculate with instead of the orders' own}: for
             items whose order quantity has just changed while `stock` still holds the have from
             before (right after a delivery the order shrinks at once, the debounced have follows
             a few seconds later - old have against new need would show nonsense in between)

    -> {"items": {order item path: {
          "name", "need", "have" (None: unknown), "missing", "crafts", "runs", "bench", "bench_name",
          "mode": "missing" (amounts for the missing units) | "one" (nothing is missing: amounts
                  for one run of the smallest batch, no shortage marks),
          "caption": str,              "N개 더 만들기 (작업대 · M회)" | "1회 제작 기준"
          "notes": [str],              "목장 레벨 N에서 해금" / "작업대 미해금" / "미확인 레시피"
          "empty": None | "지금 필요한 작물 없음"  (units are missing, but every intermediate
                  they are made of is there: no crop is needed now; "lines" is empty then;
                  " (~)" / " (?)" / " (~?)" is added when the counts of those intermediates
                  are not certain: local player unknown / last pass incomplete)
          "lines": [crop line],        ONLY CROPS, counted the way the benches take them: produce
                  packs ("사과 팩"), raw wheat for the grain mill in pieces
          "all_lines": [line]}},       every ingredient of the recipe itself (packaging, fuel,
                  water, bought goods ...) - not shown by the overlay
        "hidden": {order item path: block}}   ordered items with a recipe but without anything to
                  show in packs (the packs themselves: wash-and-package bench): no expand arrow

    line = {"name", "unit", "role", "required": number, "required_text": str,
            "have": number | None, "have_text": str | None  ("~" / "?" markers as in the overlay's
                    main rows; None for water and when cores is None),
            "status": None | "short" (not enough for THIS item) | "shared" (enough for this item,
                    but everything ordered together needs more than there is),
            "suffix": "" | "부족" | "다른 주문과 겹침"   (all_lines also: "(오븐 N번 가동)" ...),
            "enough": True | False | None (None: nothing required / not known)}
    crop line = line + {"via": [names of the intermediates the crop goes into],
                        "note": "" | "(사과잼용)"  set when the crop is needed ONLY for making an
                                intermediate (the product's own recipe does not take it)}
            required_text of a crop needed for an intermediate says how sure that number is:
            "~4" the intermediate was counted without far / unplaced stock or without knowing the
            local player (there may be more of it: fewer crops needed), "4?" its count is from an
            incomplete pass, "최대 4" its count is not known at all (cores None): at most 4.

    Rules: batches = ceil(missing / output), raised to what the bench can run (_crafts).
    Crop lines (_crops): packs for those batches, whole packs rounded up. An intermediate (an
    ingredient that takes exactly one item which has a recipe: jam, flour, syrup ...) counts with
    what is still lacking of it - required minus on hand, on hand being its stock minus what its
    own order still needs - turned into batches of its recipe, whose crops are added; one crop
    reached several ways is one line. Mode "one": the crops of one smallest batch as if no
    intermediate were there. Without `cores` nothing counts as on hand either ("최대").
    The stock of an intermediate is ONE stock for all ordered items with something missing: it is
    given out in the order the overlay lists them (largest order first), each takes what it needs,
    the later ones get crop lines for what is left lacking (each rounded up to whole batches
    of the intermediate on its own, so the lines of several items can add up to a little more
    than making it all in one go would take).
    have = everything read_core_stock() counts for the item, minus - for an item that is itself
    ordered - the units its own order still needs (never below 0). "short": less than this item
    needs. "shared": enough for this item, but the crop lines of all ordered items together need
    more than there is.
    all_lines: required = batches x amount per batch; whole pieces are rounded up; oven firewood
    is 1 per RUN of the oven; "shared" there: each item's stock is given to the single-item slots
    of all items with something missing first, several-item slots ("any oil") get what is left.
    An "optional" ingredient (consumed only if used) is listed without any shortage mark. Water is
    not an item: required only; where the size of the bench's water unit is not known the number
    is marked as bench units."""
    need, order_names = {}, {}
    for od in orders:
        for it in od["items"]:
            path = it.get("path") or it.get("en")
            need[path] = need.get(path, 0) + it["qty"]
            order_names.setdefault(path, (it.get("name") or "").strip())
    sitems = stock.get("items") if isinstance(stock, dict) and "error" not in stock else None
    if not isinstance(sitems, dict):
        sitems = None
    citems = cores.get("items") if isinstance(cores, dict) and sitems is not None else None
    if not isinstance(citems, dict):
        citems = None
    hold = hold if isinstance(hold, dict) and sitems is not None else {}
    local = bool(sitems is not None and stock.get("local_player_known"))
    complete = bool(sitems is not None and stock.get("complete") and (citems is None or cores.get("complete")))
    farm = farm if isinstance(farm, dict) else {}
    lvl = farm.get("ranch_level")
    ubp = set(farm.get("unlocked_blueprints") or ())
    by_vendor = {r["vendor_path"]: k for k, r in recipes.items() if r.get("vendor_path")}

    avail, unsure = {}, {}          # per accepted item (core path): netted stock, "~" needed

    def stock_of(a, ing):
        cp = a["core_path"]
        if cp not in avail:
            c = citems.get(cp) or {}
            amount = float(c.get("amount", 0))
            far = float(c.get("far", 0)) + float(c.get("unplaced", 0))
            upu = ing.get("uses_per_unit")
            if upu:                 # a roll of wrap is one unit; its uses are counted on the actor
                amount = (amount - c.get("uses_units", 0)) * upu + c.get("uses", 0)
                far *= upu
            if ing.get("counter"):  # trays / wrap loaded into a wash-and-package bench
                cc = citems.get(ing["counter"]) or {}
                amount += float(cc.get("amount", 0))
                far += float(cc.get("far", 0))
            vp = a.get("vendor_path") or ""
            owed = hold.get(vp, need.get(vp, 0))
            if owed:                # itself ordered: what its own order still needs is not free
                amount = max(0.0, amount - owed * (a.get("per_container") or 1))
            avail[cp], unsure[cp] = amount, far > 0
        return avail[cp]

    def have_text(ing, accepts, h):
        text = _show(ing, math.floor(h + EPS) if ing["unit"] == "pieces" else h)
        if not local or any(unsure[a["core_path"]] for a in accepts):
            text = "~" + text
        if not complete:
            text += "?"
        return text

    blocks, hidden, pending = {}, {}, []
    demands = []                    # all_lines: (line, accepted core paths, amount)
    crop_demands = []               # crop lines: (line, core path, amount)
    for path, n in need.items():
        key = by_vendor.get(path)
        if key is None:
            continue
        r = recipes[key]
        n = hold.get(path, n)
        have = int((sitems.get(path) or {}).get("have_total", 0)) if sitems is not None else None
        missing = n if have is None else max(0, n - have)
        mode = "missing" if missing > 0 else "one"
        crafts, runs = _crafts(r, missing)
        bench = r.get("bench_name") or re.sub(r"^BP_", "", r.get("bench") or "")
        if mode == "one":
            caption = "%d회 제작 기준" % crafts
        elif have is None:
            caption = "%d개 만들기 (%s · %d회)" % (missing, bench, crafts)
        else:
            caption = "%d개 더 만들기 (%s · %d회)" % (missing, bench, crafts)
        notes = []
        ul = r.get("unlock_level")
        if isinstance(lvl, int) and isinstance(ul, int) and ul > lvl:
            notes.append("목장 레벨 %d에서 해금" % ul)
        if ubp and r.get("bench") and r["bench"] not in ubp:
            notes.append("작업대 미해금")
        if r.get("unconfirmed"):    # bench never seen working: the amounts are the data as read
            notes.append("미확인 레시피")
        lines = []
        for i in r["ingredients"]:
            amt = i.get("amount")
            line = {"name": i["name"], "unit": i["unit"], "role": i["role"], "required": None,
                    "required_text": "", "have": None, "have_text": None, "status": None,
                    "suffix": "", "enough": None}
            if amt is None:
                lines.append(line)
                continue
            if i["unit"] == "water":
                req = _clean(crafts * amt)
                line["required"] = req
                if i.get("water_ml"):
                    line["required_text"] = _water_display(req, i["water_ml"])
                else:               # the size of this bench's water unit is not known
                    line["required_text"], line["suffix"] = _num(req), "(작업대 눈금)"
                lines.append(line)
                continue
            if i.get("per_run"):    # oven firewood: per run of the oven, not per unit baked
                req = demand = _clean(math.ceil(amt * runs - EPS))
                line["suffix"] = "(1회당)" if mode == "one" else "(오븐 %d번 가동)" % runs
            else:
                req = crafts * amt
                if i["unit"] == "pieces":
                    req = math.ceil(req - EPS)      # half a pack cannot be loaded
                req = demand = _clean(req)
            line["required"], line["required_text"] = req, _show(i, req)
            if i.get("optional"):   # consumed only if the player adds it: never a shortage
                line["suffix"] = "(선택)"
            if citems is not None:
                h = sum(stock_of(a, i) for a in i["accepts"])
                line["have"] = _clean(h)
                line["have_text"] = have_text(i, i["accepts"], h)
                if mode == "missing" and req > 0 and not i.get("optional"):
                    line["enough"] = bool(h + EPS >= demand)
                    if not line["enough"]:
                        line["status"] = "short"
                        line["suffix"] = (line["suffix"] + " 부족").strip()
                    demands.append((line, tuple(a["core_path"] for a in i["accepts"]), demand))
            lines.append(line)
        block = {"key": key, "name": order_names.get(path) or r["name"], "need": n,
                 "have": have, "missing": missing, "crafts": crafts, "runs": runs,
                 "output": max(1, int(r.get("output") or 1)), "bench": r.get("bench"),
                 "bench_name": bench, "mode": mode, "caption": caption, "notes": notes,
                 "empty": None, "lines": [], "all_lines": lines}
        # ---- the crops: all the overlay shows
        if r.get("bench") == WASH_BENCH or not _crops(key, r, _crafts(r, 0)[0], recipes):
            hidden[path] = block    # a pack itself / nothing made of crops: nothing to show in packs
            continue
        blocks[path] = block
        pending.append((path, key, r, block))

    def doubt(a, lacking):
        """How sure is what follows from the count of this intermediate?"""
        if citems is None:          # not counted at all: everything below is "at most"
            return {"max"} if lacking else set()
        d = set()
        # far / unplaced stock is not in the count: only matters where the count does not suffice
        if not local or (lacking and unsure.get(a["core_path"])):
            d.add("~")
        if not complete:
            d.add("?")
        return d

    used = {}                       # intermediates: one stock for all items, largest order first
    for path, key, r, block in sorted(pending, key=lambda t: -t[3]["need"]):
        mode, crafts = block["mode"], block["crafts"]
        bmarks = set()
        if mode == "one":
            crops = _crops(key, r, crafts, recipes)
        else:
            crops = _crops(key, r, crafts, recipes, stock_of if citems is not None else None,
                           used, doubt, bmarks)
        for c in crops:
            a, i = c["accept"], c["ing"]
            req = _clean(c["required"])
            text = _num(req)
            if "max" in c["marks"]:
                text = "최대 " + text
            if "~" in c["marks"]:
                text = "~" + text
            if "?" in c["marks"]:
                text += "?"
            line = {"name": c["name"], "unit": "pieces", "role": "crop", "required": req,
                    "required_text": text, "have": None, "have_text": None, "status": None,
                    "suffix": "", "enough": None, "via": list(c["via"]),
                    "note": "" if c["direct"] or not c["via"] else "(%s용)" % "·".join(c["via"])}
            if citems is not None:
                h = stock_of(a, i)
                line["have"] = _clean(h)
                line["have_text"] = have_text(dict(i, unit="pieces"), (a,), h)
                if mode == "missing" and req > 0:
                    line["enough"] = bool(h + EPS >= req)
                    if not line["enough"]:
                        line["status"], line["suffix"] = "short", "부족"
                    crop_demands.append((line, a["core_path"], req))
            block["lines"].append(line)
        if not crops:
            m = ("~" if "~" in bmarks else "") + ("?" if "?" in bmarks else "")
            block["empty"] = NO_CROPS + (" (%s)" % m if m else "")
    # all_lines - everything that is missing, together: single-item slots first, several-item
    # slots from the rest
    single, multi = {}, {}
    for line, cps, demand in demands:
        if len(cps) == 1:
            single[cps[0]] = single.get(cps[0], 0.0) + demand
        else:
            multi[cps] = multi.get(cps, 0.0) + demand
    left = {cp: avail[cp] - single.get(cp, 0.0) for cp in avail}
    over = {(cp,) for cp, d in single.items() if d > avail[cp] + EPS}
    for cps in sorted(multi):
        pool = sum(max(0.0, left[cp]) for cp in cps)
        if multi[cps] > pool + EPS:
            over.add(cps)
        d = multi[cps]
        for cp in cps:                  # take it from the accepted items in the slot's own order
            take = min(d, max(0.0, left[cp]))
            left[cp] -= take
            d -= take
    for line, cps, _demand in demands:
        if line["status"] is None and cps in over:
            line["status"] = "shared"
            line["suffix"] = (line["suffix"] + " 다른 주문과 겹침").strip()
    # crop lines - the same crop under several ordered items: together more than there is?
    total = {}
    for line, cp, demand in crop_demands:
        total[cp] = total.get(cp, 0.0) + demand
    for line, cp, _demand in crop_demands:
        if line["status"] is None and total[cp] > avail[cp] + EPS:
            line["status"], line["suffix"] = "shared", "다른 주문과 겹침"
    return {"items": blocks, "hidden": hidden}


def ingredients_for_orders(reader=None, orders=None, stock=None, cores=None):
    """plan() for the running game: reads the orders, the stock (one read_stock() pass) and the
    recipes unless they are passed in. Worker thread only (the first call takes a few seconds)."""
    with _lock:
        reader = _reader_of(reader)
        if orders is None:
            orders = reader.read_orders()
        recipes = read_recipes(reader)
        farm = read_farm_state(reader)
        if stock is None:
            sr.enable_core_stock()
            try:
                stock = sr.read_stock(reader)
            except sr.StockError:
                stock = None
        if cores is None and stock is not None:
            try:
                cores = sr.read_core_stock(reader)
            except sr.StockError:
                cores = None
        out = plan(orders, stock, cores, recipes, farm)
        out["ranch_level"] = farm.get("ranch_level")
        return out


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    try:
        out = read_recipes() if "--recipes" in sys.argv else ingredients_for_orders()
        print(json.dumps(out, ensure_ascii=False, indent=1))
    except ProcessLookupError as e:
        print(json.dumps({"error": "not_running", "detail": str(e)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(2)
    except (lr.OrderBoardNotFound, sr.StockError, RecipeError) as e:
        print(json.dumps({"error": "not_available", "detail": str(e)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(3)


if __name__ == "__main__":
    main()
