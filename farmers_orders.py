# -*- coding: utf-8 -*-
"""Farmer's Diary - 수락한 주문의 납품 물건 합계 보기.

세이브 파일을 읽기만 하고 절대 수정하지 않습니다.
사용법:
    python farmers_orders.py            한 번 읽어서 콘솔에 출력
    python farmers_orders.py --watch    orders.html 을 열고, 게임이 저장할 때마다 갱신
"""
import ctypes
import glob
import html
import os
import re
import struct
import sys
import time
import webbrowser
from collections import OrderedDict

SAVE_ROOT = os.path.join(os.environ.get("LOCALAPPDATA", ""), "FarmersDiary", "Saved", "SaveGames")
HERE = os.path.dirname(os.path.abspath(__file__))
HTML_OUT = os.path.join(HERE, "orders.html")

# 게임 내부 이름 -> 한글 (게임 안 표기와 조금 다를 수 있음). 없는 건 영어 이름 그대로 표시.
KO = {
    "Carrot": "당근", "Tomato": "토마토", "Cucumber": "오이", "Potato": "감자", "Corn": "옥수수",
    "Wheat": "밀", "Onion": "양파", "Cabbage": "양배추", "Lettuce": "상추", "Pumpkin": "호박",
    "Strawberry": "딸기", "Pepper": "고추", "Garlic": "마늘", "Eggplant": "가지", "Radish": "무",
    "Sugar Beet": "사탕무", "Beet": "비트", "Bean": "콩", "Pea": "완두콩", "Sunflower": "해바라기",
    "Apple": "사과", "Grape": "포도", "Melon": "멜론", "Watermelon": "수박", "Egg": "달걀", "Milk": "우유",
    "Flour": "밀가루", "Cornmeal": "옥수수가루", "Farmhouse Bread": "농가 빵", "Sweet Cookies": "달콤한 쿠키",
    "Carrot Juice": "당근 주스", "Sugar Beet Syrup": "사탕무 시럽", "Salted Popcorn": "소금 팝콘", "Spiced Popcorn": "양념 팝콘",
    "Package": "상자",
}


# ---------------------------------------------------------------- Oodle 압축 해제
def _find_oodle():
    roots = []
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
            steam = winreg.QueryValueEx(k, "SteamPath")[0]
        roots.append(steam)
        vdf = os.path.join(steam, "steamapps", "libraryfolders.vdf")
        if os.path.exists(vdf):
            with open(vdf, encoding="utf-8", errors="replace") as f:
                roots += [p.replace("\\\\", "\\") for p in re.findall(r'"path"\s+"([^"]+)"', f.read())]
    except OSError:
        pass
    for root in dict.fromkeys(roots):
        common = os.path.join(root, "steamapps", "common")
        for pat in ("oo2core*win64.dll", "oo2ext*win64.dll"):
            hits = glob.glob(os.path.join(common, "**", pat), recursive=True)
            if hits:
                return hits[0]
    return None


_oodle_fn = None


def _oodle(buf, size):
    global _oodle_fn
    if _oodle_fn is None:
        path = _find_oodle()
        if not path:
            raise SystemExit("Oodle DLL(oo2core/oo2ext)을 Steam 게임 폴더에서 찾지 못했습니다.")
        fn = ctypes.WinDLL(path).OodleLZ_Decompress
        fn.restype = ctypes.c_int64
        fn.argtypes = ([ctypes.c_char_p, ctypes.c_int64, ctypes.c_char_p, ctypes.c_int64]
                       + [ctypes.c_int] * 3 + [ctypes.c_void_p] * 6 + [ctypes.c_int])
        _oodle_fn = fn
    out = ctypes.create_string_buffer(size + 64)
    got = _oodle_fn(buf, len(buf), out, size, 1, 1, 0, None, None, None, None, None, 0, 3)
    if got != size:
        raise ValueError("압축 해제 실패 (%d / %d)" % (got, size))
    return out.raw[:size]


def decompress(data):
    if data[:4] == b"GVAS":
        return data
    pos, parts = 0, []
    while pos < len(data):
        tag, block = struct.unpack_from("<QQ", data, pos)
        pos += 16
        if tag & 0xFFFFFFFF != 0x9E2A83C1:
            raise ValueError("알 수 없는 세이브 형식")
        if tag >> 32 == 0x22222222:
            pos += 1  # 압축 방식 바이트
        _, total = struct.unpack_from("<QQ", data, pos)
        pos += 16
        chunks, got = [], 0
        while got < total:
            c, u = struct.unpack_from("<QQ", data, pos)
            pos += 16
            chunks.append((c, u))
            got += u
        for c, u in chunks:
            parts.append(_oodle(data[pos:pos + c], u))
            pos += c
    return b"".join(parts)


# ---------------------------------------------------------------- UE5 프로퍼티 읽기
class Reader:
    def __init__(self, data, pos=0):
        self.d, self.p = data, pos

    def i32(self):
        v, = struct.unpack_from("<i", self.d, self.p)
        self.p += 4
        return v

    def fstr(self):
        n = self.i32()
        if n == 0:
            return ""
        if n < 0:
            raw = self.d[self.p:self.p - 2 * n]
            self.p -= 2 * n
            return raw.decode("utf-16-le").rstrip("\0")
        raw = self.d[self.p:self.p + n]
        self.p += n
        return raw.decode("utf-8", "replace").rstrip("\0")

    def type_name(self):
        name = self.fstr()
        return [name] + [self.type_name() for _ in range(self.i32())]

    def props(self):
        """'None' 이 나올 때까지 프로퍼티 목록을 읽는다."""
        out = OrderedDict()
        while True:
            name = self.fstr()
            if name == "None":
                return out
            typ = self.type_name()
            size = self.i32()
            flags = self.d[self.p]
            self.p += 1
            if flags & 0x01:
                self.p += 4
            if flags & 0x02:
                self.p += 16
            end = self.p + size
            out[re.sub(r"_\d+_[0-9A-F]{32}$", "", name)] = self.value(typ, flags, end)
            self.p = end

    def value(self, typ, flags, end):
        t = typ[0]
        if t == "IntProperty":
            return self.i32()
        if t == "DoubleProperty":
            return struct.unpack_from("<d", self.d, self.p)[0]
        if t == "BoolProperty":
            return bool(flags & 0x10)
        if t in ("ObjectProperty", "StrProperty", "NameProperty"):
            return self.fstr()
        if t == "SoftObjectProperty":
            self.fstr()
            self.fstr()
            n = self.i32()
            return self.d[self.p:self.p + n].decode("utf-8", "replace").rstrip("\0")
        if t == "StructProperty":
            if typ[1][0] == "Guid":
                return self.d[self.p:self.p + 16].hex()
            return self.props() if not flags & 0x08 else None
        if t == "ArrayProperty" and typ[1][0] == "StructProperty" and typ[1][1][0] != "Guid":
            return [self.props() for _ in range(self.i32())]
        return None


def read_array(data, name):
    key = struct.pack("<i", len(name) + 1) + name.encode() + b"\0"
    at = data.find(key)
    if at < 0:
        return []
    return Reader(data, at).props_one()


def _props_one(self):
    self.fstr()
    typ = self.type_name()
    size = self.i32()
    flags = self.d[self.p]
    self.p += 1
    if flags & 0x01:
        self.p += 4
    if flags & 0x02:
        self.p += 16
    return self.value(typ, flags, self.p + size) or []


Reader.props_one = _props_one


# ---------------------------------------------------------------- 주문 해석
def pretty_item(path):
    name = path.rsplit(".", 1)[-1]
    name = re.sub(r"^DA_(Vendor)?", "", name)
    en = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name)
    package = en.endswith(" Package")
    base = en[:-8] if package else en
    if base in KO:
        return KO[base] + (" " + KO["Package"] if package else ""), en
    return en, en


def pretty_npc(sub):
    m = re.search(r"NPC_Quest([A-Za-z]+)_C", sub or "")
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", m.group(1)) if m else "?"


def latest_save():
    files = glob.glob(os.path.join(SAVE_ROOT, "*", "Level.sav"))
    if not files:
        raise SystemExit("세이브 파일을 찾지 못했습니다: " + SAVE_ROOT)
    return max(files, key=os.path.getmtime)


def load(path):
    with open(path, "rb") as f:
        data = decompress(f.read())
    orders = []
    for o in read_array(data, "AcceptedOrdersSave"):
        items = []
        for ing in o.get("IngredientData") or []:
            ko, en = pretty_item(ing.get("Item") or "?")
            items.append({"name": ko, "en": en, "qty": ing.get("Quantity") or 0})
        orders.append({
            "npc": pretty_npc(o.get("OrderCollecter")),
            "items": items,
            "hours": o.get("RemainingHours"),
            "money": o.get("Money"),
            "min_quality": o.get("MinQuality"),
        })
    totals = OrderedDict()
    for o in orders:
        for it in o["items"]:
            t = totals.setdefault(it["en"], {"name": it["name"], "en": it["en"], "qty": 0, "orders": 0})
            t["qty"] += it["qty"]
            t["orders"] += 1
    return orders, sorted(totals.values(), key=lambda t: -t["qty"])


# ---------------------------------------------------------------- 출력
def hours_text(h):
    return "기한 없음" if h is None or h < 0 else "%d시간 남음" % h


def to_text(path, orders, totals):
    lines = ["세이브: %s  (%s 저장)" % (os.path.basename(os.path.dirname(path)),
                                    time.strftime("%m-%d %H:%M", time.localtime(os.path.getmtime(path)))),
             "", "== 필요한 물건 합계 (수락한 주문 %d건) ==" % len(orders)]
    for t in totals:
        lines.append("  %4d  %s  [%s] - 주문 %d건" % (t["qty"], t["name"], t["en"], t["orders"]))
    lines += ["", "== 주문별 =="]
    for o in orders:
        lines.append("  %s (%s, 최소 품질 %s, 보상 %s)" % (o["npc"], hours_text(o["hours"]), o["min_quality"], o["money"]))
        for it in o["items"]:
            lines.append("      %4d  %s" % (it["qty"], it["name"]))
    return "\n".join(lines)


def to_html(path, orders, totals):
    e = html.escape
    rows = "".join("<tr><td class=q>%d</td><td>%s<span>%s</span></td><td class=n>%d건</td></tr>"
                   % (t["qty"], e(t["name"]), e(t["en"]), t["orders"]) for t in totals)
    cards = ""
    for o in orders:
        li = "".join("<li><b>%d</b> %s</li>" % (it["qty"], e(it["name"])) for it in o["items"])
        cards += ("<div class=card><h3>%s</h3><p>%s · 최소 품질 %s · 보상 %s</p><ul>%s</ul></div>"
                  % (e(o["npc"]), hours_text(o["hours"]), o["min_quality"], o["money"], li))
    saved = time.strftime("%m-%d %H:%M:%S", time.localtime(os.path.getmtime(path)))
    return """<!doctype html><html lang=ko><meta charset=utf-8><meta http-equiv=refresh content=5>
<title>납품 합계</title><style>
body{font:16px/1.5 'Malgun Gothic',sans-serif;background:#f6f3ea;color:#2b2a26;max-width:720px;margin:24px auto;padding:0 16px}
h1{font-size:22px;margin:0}small{color:#77705f}
table{width:100%%;border-collapse:collapse;margin:16px 0 28px;background:#fff;border-radius:10px;overflow:hidden}
td{padding:10px 14px;border-bottom:1px solid #eee7d6}td.q{font-size:24px;font-weight:700;width:70px;text-align:right;color:#3f7a35}
td.n{color:#77705f;text-align:right;width:60px}td span{color:#a59c86;font-size:12px;margin-left:8px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(210px,1fr));gap:12px}
.card{background:#fff;border-radius:10px;padding:12px 14px}.card h3{margin:0;font-size:16px}
.card p{margin:2px 0 6px;color:#77705f;font-size:12px}.card ul{margin:0;padding:0;list-style:none}.card b{display:inline-block;min-width:28px;color:#3f7a35}
</style><h1>필요한 물건 합계</h1><small>수락한 주문 %d건 · 세이브 「%s」 %s 저장 기준 · 게임이 저장되면 자동 갱신</small>
<table>%s</table><h2 style="font-size:17px">주문별</h2><div class=grid>%s</div></html>""" % (
        len(orders), e(os.path.basename(os.path.dirname(path))), saved,
        rows or "<tr><td>수락한 주문이 없습니다.</td></tr>", cards)


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    if "--watch" not in sys.argv:
        path = latest_save()
        print(to_text(path, *load(path)))
        return
    seen, opened = None, False
    print("게임이 저장될 때마다 orders.html 을 갱신합니다. 끝내려면 이 창을 닫으세요.")
    while True:
        try:
            path = latest_save()
            stamp = (path, os.path.getmtime(path))
            if stamp != seen:
                time.sleep(0.5)  # 게임이 파일을 다 쓸 때까지 잠깐 대기
                orders, totals = load(path)
                with open(HTML_OUT, "w", encoding="utf-8") as f:
                    f.write(to_html(path, orders, totals))
                seen = stamp
                print(time.strftime("[%H:%M:%S]"), "갱신: 주문 %d건, 물건 %d종" % (len(orders), len(totals)))
                if not opened:
                    webbrowser.open("file:///" + HTML_OUT.replace("\\", "/"))
                    opened = True
        except (OSError, ValueError, struct.error) as err:
            print("읽기 실패, 다시 시도합니다:", err)
        time.sleep(3)


if __name__ == "__main__":
    main()
