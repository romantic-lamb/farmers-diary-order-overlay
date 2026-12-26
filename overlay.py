# -*- coding: utf-8 -*-
"""Farmer's Diary - 납품 합계 오버레이.

게임 화면 위에 항상 떠 있는 작은 창으로, 수락한 주문에 필요한 물건의 합계를 실시간으로 보여 줍니다.
stock_reader.py 가 같은 폴더에 있으면 "보유 / 필요" 로, 농장에 실제로 있는 수량도 함께 보여 줍니다
(없거나 읽지 못하면 필요 수량만 표시). 보유 = 내 주변(150m 안) 농장 공용 재고, 상점 진열품은 제외.
게임 메모리를 "읽기만" 하며(live_reader.py, stock_reader.py), 게임/세이브 파일은 절대 건드리지 않습니다.
물건/의뢰인/납품처 이름은 게임이 화면에 쓰는 글자를 그대로 읽어 온 것입니다(직접 번역한 표 없음).
이름을 읽지 못한 경우에만 영어 내부 이름이 그대로 보입니다.

필요한 것: Windows + Python 3 (추가 설치 없음). 다른 게임의 DLL 이나 세이브 파일은 쓰지 않습니다.
게임이 꺼져 있거나 메인 메뉴/로딩 중이면 "대기 중"만 표시합니다(세이브 파일은 읽지 않습니다: 친구 방에
참가했을 때 내 컴퓨터의 세이브는 다른 농장이라 틀린 목록이 되기 때문).
시작하지 못하면 이유를 overlay_error.log 에 적고 알림 창으로 알려 줍니다.

    창 끌기            : 마우스 왼쪽 버튼으로 아무 곳이나 잡고 이동 (위치는 overlay_pos.json 에 기억)
    [상세] / [간단]    : 주문별 내역 보기 전환 (단축키 Ctrl+Alt+O)
    마우스 휠          : 내용이 화면보다 길 때 스크롤
    [x] 또는 우클릭    : 종료

    python overlay.py             실행
    python overlay.py --selftest  창을 화면에 띄우지 않고 한 번 갱신한 뒤, 표시 내용을 글자로 출력하고 종료
                                  (화면에 표시되지 않는 별도 데스크톱에서 실행: 게임의 포커스를 건드리지 않음)
"""
import ctypes
import json
import os
import queue
import sys
import threading
import time
import traceback
from ctypes import wintypes as wt

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
ERROR_LOG = os.path.join(HERE, "overlay_error.log")
_logged = [0]


def log_error(what):
    """지금 처리 중인 예외를 overlay_error.log 에 덧붙인다 (pythonw 로 실행하면 콘솔이 없어서 안 보이므로)."""
    text = "[%s] %s\n%s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), what, traceback.format_exc())
    _logged[0] += 1
    if _logged[0] <= 20:  # 같은 오류가 반복돼도 파일이 끝없이 커지지 않게
        try:
            with open(ERROR_LOG, "a", encoding="utf-8") as f:
                f.write(text)
        except OSError:
            pass
    try:
        sys.stderr.write(text)
    except Exception:  # pythonw: sys.stderr 가 None
        pass


def _message_box(text):
    # MB_ICONERROR | MB_SETFOREGROUND | MB_TOPMOST
    ctypes.windll.user32.MessageBoxW(None, text, "납품 합계 오버레이", 0x10 | 0x10000 | 0x40000)


def fatal(hint=""):
    """시작 실패: 조용히 사라지지 않고 이유를 로그 파일 + 알림 창으로 알린다. (--selftest / import 시에는 창 없음)"""
    exc = sys.exc_info()[1]
    log_error("시작 실패")
    if __name__ == "__main__" and "--selftest" not in sys.argv:
        try:
            _message_box("납품 합계 오버레이를 시작하지 못했습니다.\n\n%s%s: %s\n\n자세한 내용: %s" % (
                hint + "\n\n" if hint else "", type(exc).__name__, str(exc)[:300], ERROR_LOG))
        except Exception:
            pass


try:
    if sys.version_info < (3, 8):
        raise RuntimeError("Python 3.8 이상이 필요합니다 (지금: %s)" % sys.version.split()[0])
    _hint = "Python 에 tkinter 가 없습니다. python.org 의 설치 파일로 Python 을 다시 설치해 주세요."
    import tkinter as tk  # noqa: E402
    _hint = "live_reader.py 를 불러오지 못했습니다. 압축을 모두 풀고, overlay.py 와 같은 폴더에 있는지 확인해 주세요."
    import live_reader  # noqa: E402  (게임 메모리 읽기 - 이 파일 하나만 있으면 된다)
except Exception:
    fatal(_hint if sys.version_info >= (3, 8) else "")
    if __name__ == "__main__":
        sys.exit(1)
    raise

try:  # 보유 수량 읽기는 선택 사항: 파일이 없거나 불러오지 못해도 "필요 수량만" 으로 그대로 동작한다
    import stock_reader  # noqa: E402
except ImportError:
    stock_reader = None
except Exception:
    stock_reader = None
    log_error("stock_reader.py 를 불러오지 못했습니다 (필요 수량만 표시)")

POS_FILE = os.path.join(HERE, "overlay_pos.json")
POLL_SECONDS = 1.5
STOCK_SECONDS = 2.0   # 보유 수량은 이보다 자주 읽지 않는다 (같은 백그라운드 스레드에서)
STOCK_MAX_AGE = 10.0  # 이보다 오래된 보유 수량은 표시하지 않는다
STOCK_RETRY_MAX = 8.0  # 보유 읽기가 계속 실패할 때 다시 시도하는 간격의 상한
NEED_SETTLE = 1.5     # 필요 수량이 바뀐 물건은, 이만큼 뒤에 읽은 보유 수량으로 확인될 때까지 "충분" 표시를 하지 않는다
GRACE_SECONDS = 12.0  # 실시간 읽기가 잠깐 실패해도 이 시간 동안은 마지막으로 읽은 목록을 그대로 둔다
WIDTH = 300
MARGIN = 8           # 화면(작업 영역) 가장자리와의 최소 간격
FONT = "Malgun Gothic"
BG, FG, DIM, ACCENT = "#15171c", "#f2f2f2", "#8c93a0", "#ffd166"
GREEN, AMBER, RED = "#6fdc8c", "#ffb454", "#ff6b6b"


# ---------------------------------------------------------------- 데이터 (백그라운드 스레드)
_last_live = {"t": 0.0, "orders": None}  # 마지막으로 성공한 실시간 읽기


def fetch(progress=None):
    """현재 상태 한 번 읽기 -> {"source": "live"|"stale"|"none", "orders": [...], "note": str}
    세이브 파일은 읽지 않는다: 내 컴퓨터의 세이브는 지금 접속한 농장과 다를 수 있고(친구 방 참가),
    그러면 그럴듯하지만 틀린 목록이 된다. 읽기가 잠깐 실패하면 마지막 실시간 목록을 GRACE_SECONDS 동안 유지한다."""
    try:
        orders = live_reader.read_orders(progress)
        _last_live["t"], _last_live["orders"] = time.time(), orders
        note_needs(orders)
        return {"source": "live", "orders": orders, "note": ""}
    except ProcessLookupError:
        state, reason = "waiting", "게임 실행 대기 중"
        _last_live["orders"] = None  # 게임이 꺼졌다: 예전 목록을 붙잡고 있지 않는다
    except live_reader.OrderBoardNotFound:
        state, reason = "noboard", "게임 실행 중 · 주문 게시판 대기 중 (메인 메뉴/로딩)"
    except Exception as e:  # 예상 못 한 오류도 창을 죽이지 않는다
        state, reason = "error", "실시간 읽기 실패: %s" % (str(e)[:60] or type(e).__name__)
    if _last_live["orders"] is not None and time.time() - _last_live["t"] <= GRACE_SECONDS:
        return {"source": "stale", "state": state, "orders": _last_live["orders"], "note": ""}
    _last_live["orders"] = None
    return {"source": "none", "state": state, "orders": [], "note": reason}


# t: 마지막으로 "완전히" 읽은 시각(표시 중인 숫자의 나이), res: 마지막 결과, err: 마지막 시도가 실패했으면 그 이유
_stock = {"tried": 0.0, "t": 0.0, "res": None, "err": None, "fails": 0}
_need = {"prev": None, "changed": {}}  # changed: 물건 -> 필요 수량이 마지막으로 바뀐 시각 (보유 수량으로 확인되면 지운다)


def note_needs(orders):
    """필요 수량이 바뀐 물건을 기억한다. 납품 직후에는 필요 수량은 바로 줄지만 보유 수량은 1~4초 늦게
    따라오므로(흔들림 방지), 그 사이에 "예전 보유 >= 새 필요" 로 잘못 초록색이 되지 않게 하기 위함."""
    cur = {}
    for o in orders:
        for it in o["items"]:
            key = it.get("path") or it["en"]
            cur[key] = cur.get(key, 0) + it["qty"]
    prev, changed, now = _need["prev"], _need["changed"], time.time()
    if prev is not None:
        for key in set(cur) | set(prev):
            if cur.get(key) != prev.get(key):
                changed[key] = now
        for key in [k for k in changed if k not in cur]:
            del changed[key]
    _need["prev"] = cur


def fetch_stock():
    """보유 수량 한 번 읽기 (최대 STOCK_SECONDS 에 한 번). 반드시 백그라운드 스레드에서만 부른다:
    첫 호출과 5분마다 한 번은 1초쯤 걸린다. 주문 읽기와 같은 LiveReader(프로세스 핸들 하나)를 쓴다.
    실패해도 예외를 내지 않는다(직전 값은 STOCK_MAX_AGE 동안 "?" 표시와 함께 유지). 시도했으면 True."""
    if stock_reader is None or stock_due_in() > 0:
        return False
    started = _stock["tried"] = time.time()
    try:
        res = stock_reader.read_stock(live_reader._reader)
    except Exception as e:  # StockError, ProcessLookupError, 예상 못 한 오류
        _stock.update(err=str(e)[:80] or type(e).__name__, fails=_stock["fails"] + 1)
        return True
    _stock.update(res=res, err=None, fails=0)
    try:
        if res.get("complete") is not False:  # 불완전한 결과의 숫자는 직전 값이다: 나이를 갱신하지 않는다
            _stock["t"] = time.time()
            items = res.get("items") or {}
            for key, when in list(_need["changed"].items()):
                # 필요 수량이 바뀐 뒤 충분히 지나서 읽었고, 그 물건의 보유 수량이 변하는 중이 아니면 확인된 것
                if started >= when + NEED_SETTLE and not (items.get(key) or {}).get("settling"):
                    del _need["changed"][key]
    except Exception:  # 이상한 모양의 결과: 그대로 넘기면 apply_stock 이 "읽기 불가" 로 처리한다
        _stock["t"] = time.time()
    return True


def stock_due_in():
    """다음 보유 수량 읽기까지 남은 초 (0 이하면 지금 읽을 차례). 기능이 없으면 아주 큰 값."""
    if stock_reader is None:
        return 1e9
    # 계속 실패하면 조금 천천히 다시 시도 (2, 4, 8초): 주문 갱신을 방해하지 않되, 회복은 빨리 알아채게
    return _stock["tried"] + min(STOCK_RETRY_MAX, STOCK_SECONDS * 2 ** min(_stock["fails"], 4)) - time.time()


def stock_view():
    """모델에 넣을 보유 수량: None(기능 없음/아직 안 읽음) | {"error": str} | read_stock() 결과
    (+ "need_changed": 필요 수량이 방금 바뀌어 아직 "충분" 을 말할 수 없는 물건들).
    읽기가 실패해도 마지막으로 완전히 읽은 값을 STOCK_MAX_AGE 동안은 complete=False("?") 로 보여 준다."""
    if stock_reader is None:
        return None
    res = _stock["res"]
    if res is not None and time.time() - _stock["t"] <= STOCK_MAX_AGE:
        if isinstance(res, dict):
            res = dict(res, need_changed=frozenset(_need["changed"]))
            if _stock["err"] is not None:
                res["complete"] = False
        return res
    if _stock["err"] is not None or res is not None:
        return {"error": _stock["err"] or "오래된 값"}
    return None


# 상세 보기의 "어디에 있는지": (read_stock 키, 표시 이름)
WHERE_LABELS = (("storage", "보관"), ("on_delivery_points", "납품대"), ("pockets_local", "내 주머니"),
                ("in_machines", "기계"), ("loose_on_farm", "바닥"), ("on_vehicles", "차량"),
                ("other_players", "다른 사람"), ("other", "기타"))
HAVE_NOTE = "보유 = 내 주변 150m 안 공용 재고 · 상점 물건 제외"
STOCK_FAIL_HINT = "보유 수량 읽기 불가"


def apply_stock(totals, stock):
    """합계 행에 보유 수량을 붙인다 -> (hint, legend 줄 목록, 보유 표시 여부).
    stock 이 없거나 이상하면 행을 건드리지 않는다(필요 수량만 표시)."""
    if stock is None:
        return "", [], False
    if not isinstance(stock, dict) or "error" in stock or not isinstance(stock.get("items"), dict):
        return STOCK_FAIL_HINT, [], False
    complete, local = bool(stock.get("complete")), bool(stock.get("local_player_known"))
    unsure = stock.get("need_changed") or ()
    rows, any_far, any_lost = [], False, False
    for t in totals:
        e = stock["items"].get(t["key"]) or {}
        have, far, lost = int(e.get("have_total", 0)), int(e.get("far_last_seen", 0)), int(e.get("unplaced", 0))
        text = str(have)
        if far > 0 or lost > 0 or not local:
            text = "~" + text       # 실제로는 더 있을 수 있음(먼 곳/위치 불명) / 먼 곳의 옛 값이 섞였을 수 있음
        if not complete:
            text += "?"
        any_far, any_lost = any_far or far > 0, any_lost or lost > 0
        parts = ["%s %d" % (label, int(e.get(k, 0))) for k, label in WHERE_LABELS if int(e.get(k, 0)) > 0]
        if parts == ["보관 %d" % have]:
            parts = []              # 전부 보관 중이면 따로 적지 않는다 (상세 보기가 너무 길어지지 않게)
        if far > 0:
            parts.append("먼 곳 %d(미포함)" % far)
        if lost > 0:
            parts.append("위치 불명 %d(미포함)" % lost)
        if int(e.get("partial", 0)) > 0:
            parts.append("쓰던 것 %d 포함" % int(e["partial"]))
        rows.append({"have": have, "have_text": text, "where": " · ".join(parts),
                     # 내 위치를 모르면 먼 곳의 옛 값이 섞여 부풀려졌을 수 있다 -> "충분" 표시를 하지 않는다.
                     # 필요 수량이 방금 바뀐 물건(납품 직후)은 보유 수량이 따라올 때까지 "충분" 이라고 하지 않는다.
                     "enough": have >= t["qty"] and local and t["key"] not in unsure})
    for t, row in zip(totals, rows):  # 모든 행이 문제없이 만들어진 뒤에만 반영
        t.update(row)
    legend = []
    if not local:
        legend.append("~ : 내 위치를 알 수 없어 멀리 있는 재고를 구분하지 못함")
    elif any_far and any_lost:
        legend.append("~ : 멀리 있거나 위치를 알 수 없는 재고는 포함되지 않음")
    elif any_lost:
        legend.append("~ : 위치를 알 수 없는 재고는 포함되지 않음")
    elif any_far:
        legend.append("~ : 멀리 있는 재고는 포함되지 않음")
    if not complete:
        legend.append("? : 일부를 읽지 못해 직전 값 표시 중")
    return "", legend, True


def item_label(it):
    """게임이 표시하는 이름(live_reader 가 게임에서 읽은 것). 없으면 영어 내부 이름 그대로."""
    return (it.get("name") or "").strip() or it["en"]


def build_model(data):
    """화면에 그릴 내용 (글자만). 같은 모델이면 다시 그리지 않는다."""
    orders = data["orders"]
    totals = {}
    for o in orders:
        for it in o["items"]:
            key = it.get("path") or it["en"]  # 합계는 표시 이름이 아니라 에셋 기준
            t = totals.setdefault(key, {"key": key, "en": it["en"], "name": item_label(it), "qty": 0, "orders": 0})
            t["qty"] += it["qty"]
            t["orders"] += 1
    totals = sorted(totals.values(), key=lambda t: (-t["qty"], t["name"]))
    try:  # 보유 수량 때문에 주문 합계가 깨지는 일은 없어야 한다
        stock_hint, legend, has_stock = apply_stock(totals, data.get("stock") if orders else None)
    except Exception:
        for t in totals:
            for k in ("have", "have_text", "where", "enough"):
                t.pop(k, None)
        stock_hint, legend, has_stock = STOCK_FAIL_HINT, [], False
    note = data.get("note", "")
    if data["source"] == "live":
        status, color = "● 실시간 (LIVE)", GREEN
    elif data["source"] == "stale":
        status, color = "◌ 갱신 지연 · 방금 전 목록 표시 중", AMBER
    elif data.get("state") in ("waiting", "noboard"):
        status, color, note = "… " + note, DIM, ""
    else:
        status, color = "■ 읽을 수 없음", RED
    cards = []
    for o in sorted(orders, key=lambda o: (o["hours"] is None or o["hours"] < 0, o["hours"] or 0)):
        h = o["hours"]
        npc = (o.get("npc_name") or "").strip() or o["npc"]
        place = (o.get("place_name") or "").strip()
        cards.append({
            "npc": npc,
            "place": place if place != npc else "",
            "hours": "기한 없음" if h is None or h < 0 else "%d시간" % h,
            "urgent": h is not None and 0 <= h <= 6,
            "quality": o["min_quality"] or 0,
            "items": [(it["qty"], item_label(it)) for it in o["items"]],
        })
    return {"title": "필요한 물건 합계", "count": "주문 %d건" % len(orders), "status": status,
            "status_color": color, "note": note, "waiting": data["source"] == "none",
            "totals": totals, "orders": cards,
            "stock_hint": stock_hint, "legend": legend, "have_note": HAVE_NOTE if has_stock else ""}


def model_text(model, detail):
    lines = ["%s  (%s)" % (model["title"], model["count"]), model["status"]]
    if model["note"]:
        lines.append(model["note"])
    if model["stock_hint"]:
        lines.append("(%s)" % model["stock_hint"])
    if not model["totals"] and not model["waiting"]:
        lines.append("수락한 주문이 없습니다.")
    for t in model["totals"]:
        many = "  (주문 %d건)" % t["orders"] if t["orders"] > 1 else ""
        if "have_text" in t:  # 보유 / 필요  이름
            lines.append("%4s / %d  %s%s%s" % (t["have_text"], t["qty"], t["name"], many,
                                               "  [충분]" if t["enough"] else ""))
            if detail and t["where"]:
                lines.append("        %s" % t["where"])
        else:
            lines.append("%4d  %s%s" % (t["qty"], t["name"], many))
    lines += model["legend"]
    if detail and model["have_note"]:
        lines.append(model["have_note"])
    if detail and model["orders"]:
        lines.append("-- 주문별 --")
        for c in model["orders"]:
            lines.append("%s%s · %s · 최소 품질 %d" % (c["npc"], " → " + c["place"] if c["place"] else "",
                                                   c["hours"], c["quality"]))
            lines += ["    %3d  %s" % it for it in c["items"]]
    return "\n".join(lines)


class Poller(threading.Thread):
    def __init__(self, out):
        super().__init__(daemon=True)
        self.out, self.stop = out, threading.Event()

    def run(self):
        data, next_orders = None, 0.0
        while not self.stop.is_set():
            t = time.time()
            if t >= next_orders:
                try:
                    data = fetch(lambda text: self.out.put(("progress", text)))
                except BaseException as e:  # 절대 스레드가 죽지 않게
                    data = {"source": "none", "state": "error", "orders": [], "note": "오류: %s" % str(e)[:60]}
                # 주문 목록을 먼저 내보낸다: 보유 수량 읽기가 느리거나(첫 호출 ~1초) 실패해도 주문 표시는 늦어지지 않는다
                self.out.put(("data", dict(data, stock=stock_view())))
                # 실시간이 안 될 때는 조금 천천히 다시 시도
                next_orders = t + (POLL_SECONDS if data["source"] in ("live", "stale") else 3.0)
            live = data["source"] == "live"
            try:  # 보유 수량: 같은 스레드에서, 주문과 따로 STOCK_SECONDS 마다 (주문을 방금 실시간으로 읽었을 때만)
                if live and fetch_stock():
                    self.out.put(("data", dict(data, stock=stock_view())))
            except BaseException:
                log_error("보유 수량 읽기 오류")
            wait = next_orders - time.time()
            if live:
                wait = min(wait, stock_due_in())
            self.stop.wait(max(0.2, wait))


# ---------------------------------------------------------------- 창
GWL_EXSTYLE = -20
WS_EX_TOPMOST, WS_EX_TOOLWINDOW, WS_EX_NOACTIVATE = 0x8, 0x80, 0x08000000
MOD_ALT, MOD_CONTROL, MOD_NOREPEAT, WM_HOTKEY, WM_QUIT = 0x1, 0x2, 0x4000, 0x0312, 0x0012
_u32 = ctypes.WinDLL("user32", use_last_error=True)
_u32.GetAncestor.restype = wt.HWND
_u32.GetAncestor.argtypes = [wt.HWND, wt.UINT]
_u32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
_u32.GetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int]
_u32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
_u32.SetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_ssize_t]
_u32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT]
_u32.GetForegroundWindow.restype = wt.HWND
_u32.IsWindowVisible.argtypes = [wt.HWND]
_u32.MonitorFromPoint.restype = ctypes.c_void_p
_u32.MonitorFromPoint.argtypes = [wt.POINT, wt.DWORD]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", wt.RECT), ("rcWork", wt.RECT), ("dwFlags", wt.DWORD)]


_u32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_MONITORINFO)]


def work_rect(x, y, fallback):
    """(left, top, right, bottom) of the work area (screen minus taskbar) of the monitor nearest to (x, y).
    Any monitor, not only the primary one: a second monitor left of / above the primary has negative coordinates."""
    try:
        mi = _MONITORINFO()
        mi.cbSize = ctypes.sizeof(mi)
        mon = _u32.MonitorFromPoint(wt.POINT(int(x), int(y)), 2)  # MONITOR_DEFAULTTONEAREST
        r = mi.rcWork
        if mon and _u32.GetMonitorInfoW(mon, ctypes.byref(mi)) and r.bottom - r.top >= 200 and r.right - r.left >= 200:
            return r.left, r.top, r.right, r.bottom
    except Exception:
        pass
    return fallback


def _int(v, default):
    """설정 파일의 숫자: 숫자가 아니거나 터무니없으면 기본값."""
    try:
        if isinstance(v, bool):
            return default
        return max(-100000, min(100000, int(v)))
    except (TypeError, ValueError, OverflowError):
        return default


def hotkey_thread(out):
    """Ctrl+Alt+O -> 상세/간단 전환. 게임에 입력을 보내지 않고, 등록 실패해도 무시한다."""
    if not _u32.RegisterHotKey(None, 1, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, ord("O")):
        return
    msg = wt.MSG()
    while _u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        if msg.message == WM_HOTKEY:
            out.put(("toggle", None))


class Overlay:
    def __init__(self, selftest=False):
        self.selftest = selftest
        self.q = queue.Queue()
        self.model = None
        self.progress = "게임 찾는 중..."
        cfg = self._load_cfg()
        self.detail = bool(cfg.get("detail", False))

        self.root = root = tk.Tk()
        root.withdraw()
        root.title("납품 합계")
        root.overrideredirect(True)
        root.configure(bg=BG)
        root.attributes("-topmost", True)
        root.attributes("-alpha", 0.86)
        root.report_callback_exception = self._callback_error
        sw = root.winfo_screenwidth()
        # 저장된 자리를 "그 자리와 가장 가까운 모니터" 안으로만 맞춘다 (보조 모니터에 둔 자리도 그대로 유지)
        self.x, self.y = self._clamp(_int(cfg.get("x"), sw - WIDTH - 24), _int(cfg.get("y"), 24), WIDTH)
        self.vy = self.y        # y: 사용자가 놓은 자리, vy: 실제 표시 위치
        self.area = None        # 시험용: (top, bottom) 작업 영역을 강제로 지정
        self.clipped = False
        if selftest:            # 자가 시험: 창을 절대 화면에 보이지 않게 (숨김 + 완전 투명 + 화면 밖)
            root.attributes("-alpha", 0.0)
        self._place()

        self.f_title = (FONT, 11, "bold")
        self.f_qty = (FONT, 13, "bold")
        self.f_item = (FONT, 11)
        self.f_small = (FONT, 8)
        self.f_card = (FONT, 9, "bold")

        head = tk.Frame(root, bg=BG)
        head.pack(fill="x", padx=10, pady=(8, 0))
        self.l_title = tk.Label(head, text="필요한 물건 합계", bg=BG, fg=FG, font=self.f_title, anchor="w")
        self.l_title.pack(side="left")
        self.l_count = tk.Label(head, text="", bg=BG, fg=DIM, font=self.f_small)
        self.l_count.pack(side="left", padx=(6, 0), pady=(3, 0))
        b_quit = tk.Label(head, text=" × ", bg=BG, fg=DIM, font=self.f_title, cursor="hand2")
        b_quit.pack(side="right")
        self.b_mode = tk.Label(head, text="", bg="#2a2e37", fg=FG, font=self.f_small, cursor="hand2", padx=6, pady=1)
        self.b_mode.pack(side="right", padx=(0, 4))
        self.l_status = tk.Label(root, text="", bg=BG, fg=DIM, font=self.f_small, anchor="w", justify="left",
                                 wraplength=WIDTH - 20)
        self.l_status.pack(fill="x", padx=10)
        # 내용은 캔버스 안에 넣는다: 화면(작업 영역)보다 길어지면 높이를 자르고 마우스 휠로 스크롤
        self.canvas = tk.Canvas(root, bg=BG, highlightthickness=0, bd=0, width=WIDTH - 20, height=1,
                                yscrollincrement=24)
        self.canvas.pack(padx=10, pady=(4, 0))
        self.body = tk.Frame(self.canvas, bg=BG)
        self.body_id = self.canvas.create_window(0, 0, window=self.body, anchor="nw")
        self.l_more = tk.Label(root, text="", bg=BG, fg=DIM, font=self.f_small, anchor="e")
        self.l_more.pack(fill="x", padx=10, pady=(0, 4))
        tk.Frame(root, bg=BG, width=WIDTH, height=1).pack()  # 최소 폭 고정
        root.bind_all("<MouseWheel>", self._wheel)

        b_quit.bind("<ButtonRelease-1>", lambda e: self.quit())
        self.b_mode.bind("<ButtonRelease-1>", lambda e: self.toggle())
        self._buttons = (b_quit, self.b_mode)
        self._bind_drag(root)
        root.bind("<Button-3>", self._menu)
        self.menu = None

        self._drag = (0, 0)
        self.poller = None
        self.render()
        root.update_idletasks()
        self._no_activate(show=False)  # 보이기 전에 먼저 걸어서, 나타날 때도 게임 포커스를 뺏지 않게
        if selftest:  # 창을 띄우지 않는다: 폴링 스레드/단축키/맨 위 유지도 없음 (selftest() 가 직접 갱신)
            return
        root.deiconify()
        root.update_idletasks()
        self._no_activate()

        self.poller = Poller(self.q)
        self.poller.start()
        threading.Thread(target=hotkey_thread, args=(self.q,), daemon=True).start()
        root.after(100, self._pump)
        root.after(2000, self._keep_on_top)

    # ---- 설정
    def _load_cfg(self):
        try:
            with open(POS_FILE, encoding="utf-8") as f:
                cfg = json.load(f)
            return cfg if isinstance(cfg, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_cfg(self):
        if self.selftest:
            return
        try:
            with open(POS_FILE, "w", encoding="utf-8") as f:
                json.dump({"x": self.x, "y": self.y, "detail": self.detail}, f)
        except OSError:
            pass

    # ---- 포커스를 뺏지 않는 창
    def _hwnd(self):
        return _u32.GetAncestor(self.root.winfo_id(), 2) or self.root.winfo_id()  # GA_ROOT

    def _no_activate(self, show=True):
        hwnd = self._hwnd()
        style = _u32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
        want = style | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
        if want != style:
            _u32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, want)
        if show:  # HWND_TOPMOST, SWP_NOSIZE|NOMOVE|NOACTIVATE : 포커스는 건드리지 않고 맨 위 유지
            _u32.SetWindowPos(hwnd, wt.HWND(-1), 0, 0, 0, 0, 0x1 | 0x2 | 0x10)

    def _keep_on_top(self):
        # 게임(테두리 없는 전체 화면)이 다시 위로 올라와도 보이도록, 포커스는 건드리지 않고 맨 위 유지
        try:
            self._no_activate()
        except Exception:
            log_error("맨 위 유지 실패")
        finally:  # 한 번 실패해도 다음 예약은 반드시 건다
            self._again(2000, self._keep_on_top)

    def _again(self, ms, fn):
        try:
            self.root.after(ms, fn)
        except tk.TclError:  # 창이 이미 닫혔다
            pass

    def _callback_error(self, *exc):
        """Tk 콜백 안의 예외: pythonw 에서는 보이지 않으므로 로그에 남기고 상태 줄에 표시한다."""
        self._show_error("화면 처리 오류")

    def _show_error(self, what):
        log_error(what)
        try:
            self.l_status.config(text="■ %s - overlay_error.log 를 확인해 주세요" % what, fg=RED)
        except Exception:
            pass

    def _clamp(self, x, y, width):
        """(x, y) 를 가장 가까운 모니터의 작업 영역 안으로. 주 모니터가 아니어도 된다."""
        root = self.root
        left, top, right, bottom = work_rect(x + width // 2, y + 20,
                                             (0, 0, root.winfo_screenwidth(), root.winfo_screenheight()))
        return (min(max(x, left), max(left, right - width)), min(max(y, top), max(top, bottom - 40)))

    # ---- 끌기 / 버튼 / 메뉴
    def _bind_drag(self, w):
        if w in self._buttons:
            return
        w.bind("<ButtonPress-1>", self._drag_start)
        w.bind("<B1-Motion>", self._drag_move)
        w.bind("<ButtonRelease-1>", self._drag_end)

    def _drag_start(self, e):
        self._drag = (e.x_root - self.x, e.y_root - self.vy)

    def _drag_move(self, e):
        self.x, self.y = e.x_root - self._drag[0], e.y_root - self._drag[1]
        self.vy = self.y
        self._place()

    def _drag_end(self, e):
        # 화면 밖에 놓아도 다시 잡을 수 있게, 놓은 곳과 가장 가까운 모니터 안으로 되돌린다
        self.x, self.y = self._clamp(self.x, self.y, max(WIDTH, self.root.winfo_width()))
        self.vy = self.y
        self._place()
        self._save_cfg()
        self._fit()  # 새 자리(다른 모니터일 수도 있음)에 맞춰 높이를 다시 맞춘다

    # ---- 위치 / 화면 높이에 맞추기 / 스크롤
    def _place(self):
        if self.selftest:
            self.root.geometry("+-32000+-32000")  # 화면 밖
        else:
            self.root.geometry("+%d+%d" % (self.x, self.vy))

    def _fit(self):
        """내용 높이를 모니터 작업 영역 안으로 제한한다. 넘치면 잘라서 스크롤, 아래로 삐져나가면 위로 올린다."""
        root, cv = self.root, self.canvas
        root.update_idletasks()
        need_w = max(WIDTH - 20, self.body.winfo_reqwidth())
        need_h = max(1, self.body.winfo_reqheight())
        top, bottom = self.area or work_rect(self.x + WIDTH // 2, self.y + 20,
                                             (0, 0, root.winfo_screenwidth(), root.winfo_screenheight()))[1::2]
        cv.config(width=need_w)
        cv.itemconfigure(self.body_id, width=need_w)  # 행이 창 폭을 채우도록
        root.update_idletasks()
        chrome = root.winfo_reqheight() - cv.winfo_reqheight()  # 제목/상태/안내 줄 등 내용 밖의 높이
        avail = max(60, bottom - top - 2 * MARGIN - chrome)
        h = min(need_h, avail)
        self.clipped = need_h > h
        cv.config(height=h, scrollregion=(0, 0, need_w, need_h))
        if not self.clipped:
            cv.yview_moveto(0)
        self._more()
        root.update_idletasks()
        total = chrome + h
        self.vy = min(max(self.y, top + MARGIN), max(top + MARGIN, bottom - MARGIN - total))
        self._place()
        self.fit_info = {"content": need_h, "shown": h, "window": total, "top": self.vy, "work_area": (top, bottom)}

    def _more(self):
        if not self.clipped:
            self.l_more.config(text="")
        else:
            a, b = self.canvas.yview()
            self.l_more.config(text=("▲ " if a > 0.001 else "") + ("▼ " if b < 0.999 else "") + "마우스 휠로 스크롤")

    def _wheel(self, e):
        if self.clipped and e.delta:
            self.canvas.yview_scroll(-2 if e.delta > 0 else 2, "units")
            self._more()

    def _menu(self, e):
        """우클릭: 작은 팝업(자체 제작, 포커스 필요 없음)."""
        self._close_menu()
        m = self.menu = tk.Toplevel(self.root)
        m.overrideredirect(True)
        m.attributes("-topmost", True)
        m.configure(bg="#3a3f4b")
        for text, cmd in (("상세 보기" if not self.detail else "간단히 보기", self.toggle), ("종료", self.quit),
                          ("닫기", lambda: None)):
            lab = tk.Label(m, text=text, bg="#23262d", fg=FG, font=self.f_item, padx=14, pady=3, anchor="w")
            lab.pack(fill="x", padx=1, pady=(1, 0))
            lab.bind("<ButtonRelease-1>", lambda ev, c=cmd: (self._close_menu(), c()))
        m.geometry("+%d+%d" % (e.x_root, e.y_root))
        m.update_idletasks()
        hwnd = _u32.GetAncestor(m.winfo_id(), 2) or m.winfo_id()
        _u32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, _u32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
                               | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)
        self.root.after(4000, self._close_menu)

    def _close_menu(self):
        if self.menu is not None:
            try:
                self.menu.destroy()
            except tk.TclError:
                pass
            self.menu = None

    def toggle(self):
        self.detail = not self.detail
        self._save_cfg()
        self.render()

    def quit(self):
        if self.poller:
            self.poller.stop.set()
        self._save_cfg()
        try:
            live_reader.close()
        except Exception:
            pass
        self.root.destroy()

    # ---- 갱신
    def _pump(self):
        try:
            self._pump_once()
        except Exception:  # 여기서 죽으면 창이 "실시간" 표시인 채로 멈춘다 -> 오류를 표시하고 계속 돈다
            self._show_error("화면 갱신 오류")
        finally:
            self._again(150, self._pump)

    def _pump_once(self):
        changed = False
        try:
            while True:
                kind, val = self.q.get_nowait()
                if kind == "data":
                    model = build_model(val)
                    if model != self.model:
                        self.model, changed = model, True
                elif kind == "progress":
                    if self.model is None:
                        self.progress, changed = val + "...", True
                elif kind == "toggle":
                    self.detail = not self.detail
                    self._save_cfg()
                    changed = True
        except queue.Empty:
            pass
        if changed:
            self.render()

    def render(self):
        m = self.model
        self.b_mode.config(text="간단" if self.detail else "상세")
        for w in self.body.winfo_children():
            w.destroy()
        if m is None:
            self.l_count.config(text="")
            self.l_status.config(text=self.progress, fg=DIM)
            self._fit()
            return
        self.l_count.config(text=m["count"])
        self.l_status.config(text=m["status"] + ("\n" + m["note"] if m["note"] else ""), fg=m["status_color"])
        body = self.body
        if m["stock_hint"]:
            tk.Label(body, text=m["stock_hint"], bg=BG, fg=DIM, font=self.f_small, anchor="w").pack(fill="x")
        if not m["totals"] and not m["waiting"]:
            tk.Label(body, text="수락한 주문이 없습니다.", bg=BG, fg=DIM, font=self.f_item, anchor="w").pack(fill="x")
        grid = tk.Frame(body, bg=BG)
        grid.pack(fill="x")
        grid.columnconfigure(2, weight=1)
        r = 0
        for t in m["totals"]:
            if "have_text" in t:  # 보유 / 필요  이름  (보유 >= 필요 면 초록)
                fg = GREEN if t["enough"] else FG
                wide = max(4, len(t["have_text"]))  # "~123?" 처럼 길어도 잘리지 않게
                # 이름이 아주 길면 줄을 바꿔서 창이 WIDTH 보다 넓어지지 않게 한다
                wrap = max(60, (140 if t["orders"] > 1 else 168) - 10 * (wide - 4))
                tk.Label(grid, text=t["have_text"], bg=BG, fg=fg, font=self.f_qty, anchor="e", width=wide).grid(
                    row=r, column=0, sticky="e")
                tk.Label(grid, text="/ %d" % t["qty"], bg=BG, fg=ACCENT, font=self.f_qty, anchor="w").grid(
                    row=r, column=1, sticky="w", padx=(3, 0))
            else:
                fg, wrap = FG, 0
                tk.Label(grid, text=str(t["qty"]), bg=BG, fg=ACCENT, font=self.f_qty, anchor="e", width=3).grid(
                    row=r, column=0, columnspan=2, sticky="e")
            tk.Label(grid, text=t["name"], bg=BG, fg=fg, font=self.f_item, anchor="w", justify="left",
                     wraplength=wrap).grid(row=r, column=2, sticky="w", padx=(8, 0))
            if t["orders"] > 1:
                tk.Label(grid, text="%d건" % t["orders"], bg=BG, fg=DIM, font=self.f_small, anchor="e").grid(
                    row=r, column=3, sticky="e")
            r += 1
            if self.detail and t.get("where"):
                tk.Label(grid, text=t["where"], bg=BG, fg=DIM, font=self.f_small, anchor="w", justify="left",
                         wraplength=WIDTH - 40).grid(row=r, column=0, columnspan=4, sticky="w", padx=(14, 0))
                r += 1
        for line in m["legend"] + ([m["have_note"]] if self.detail and m["have_note"] else []):
            tk.Label(body, text=line, bg=BG, fg=DIM, font=self.f_small, anchor="w", justify="left",
                     wraplength=WIDTH - 24).pack(fill="x")
        if self.detail and m["orders"]:
            tk.Frame(body, bg="#3a3f4b", height=1).pack(fill="x", pady=(8, 4))
            for c in m["orders"]:
                row = tk.Frame(body, bg=BG)
                row.pack(fill="x", pady=(3, 0))
                # 오른쪽(기한/품질)을 먼저 배치: 자리가 모자라면 납품처 글자가 잘린다
                tk.Label(row, text="품질 %d+" % c["quality"] if c["quality"] else "품질 무관", bg=BG, fg=DIM,
                         font=self.f_small).pack(side="right")
                tk.Label(row, text=c["hours"], bg=BG, fg=RED if c["urgent"] else DIM,
                         font=self.f_small).pack(side="right", padx=(0, 8))
                tk.Label(row, text=c["npc"], bg=BG, fg=FG, font=self.f_card, anchor="w").pack(side="left")
                if c["place"]:
                    tk.Label(row, text="→ " + c["place"], bg=BG, fg=DIM, font=self.f_small,
                             anchor="w").pack(side="left", padx=(4, 0))
                tk.Label(body, text="   ".join("%s ×%d" % (name, qty) for qty, name in c["items"]), bg=BG,
                         fg="#c9ced8", font=self.f_small, anchor="w", justify="left",
                         wraplength=WIDTH - 32).pack(fill="x", padx=(8, 0))
        self._bind_tree(self.root)
        self._fit()

    def _bind_tree(self, w):
        self._bind_drag(w)
        if w is not self.root:
            w.bind("<Button-3>", self._menu)
        for c in w.winfo_children():
            if not isinstance(c, tk.Toplevel):
                self._bind_tree(c)


def _fake_orders(n):
    """높이 제한 시험용 가짜 주문 (화면에 표시되지 않는다)."""
    return [{"npc": "Test %d" % i, "npc_name": None, "place_name": None, "hours": i, "money": 1, "min_quality": 10,
             "items": [{"en": "Test Item %d" % (i * 3 + j), "name": None, "qty": j + 1,
                        "path": "/Test/Item%d" % (i * 3 + j)} for j in range(3)]} for i in range(n)]


def _private_desktop():
    """자가 시험용: 이 스레드를 "화면에 한 번도 표시되지 않는 별도의 데스크톱"으로 옮긴다.
    Tk 는 프로그램의 첫 창을 만들 때 (숨겨진 창이어도) 그 창을 활성화해서, 같은 데스크톱에서 만들면
    게임이 잠깐 포커스를 잃는다. 별도 데스크톱의 창은 사용자의 화면/포커스에 닿을 수 없다.
    창을 하나도 만들기 전에 불러야 한다. 성공하면 True."""
    _u32.CreateDesktopW.restype = wt.HANDLE
    _u32.CreateDesktopW.argtypes = [wt.LPCWSTR, wt.LPCWSTR, ctypes.c_void_p, wt.DWORD, wt.DWORD, ctypes.c_void_p]
    _u32.SetThreadDesktop.argtypes = [wt.HANDLE]
    desk = _u32.CreateDesktopW("fd_overlay_selftest_%d" % os.getpid(), None, None, 0, 0x10000000, None)  # GENERIC_ALL
    return bool(desk and _u32.SetThreadDesktop(desk))  # 프로세스가 끝나면 데스크톱도 사라진다


def _watch_foreground(stop, seen):
    """사용자의 진짜 데스크톱에서(이 스레드는 옮기지 않는다) 맨 앞 창을 계속 기록: (창, 프로세스 ID)."""
    pid = wt.DWORD()
    while not stop.is_set():
        h = _u32.GetForegroundWindow()
        _u32.GetWindowThreadProcessId(wt.HWND(h), ctypes.byref(pid))
        seen.add((h, pid.value))
        stop.wait(0.01)


def selftest():
    """창을 화면에 보이지 않게(별도 데스크톱 + 숨김 + 완전 투명 + 화면 밖) 만들고 한 번 갱신한 뒤, 그릴 내용을 글자로 출력."""
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    fg_before = _u32.GetForegroundWindow()
    fg_seen, fg_stop = set(), threading.Event()
    watcher = threading.Thread(target=_watch_foreground, args=(fg_stop, fg_seen), daemon=True)
    watcher.start()
    if not _private_desktop():  # 같은 데스크톱에서 창을 만들면 게임 포커스를 뺏을 수 있으므로 만들지 않는다
        print("selftest: 별도 데스크톱을 만들 수 없어 자가 시험을 하지 않습니다 (오류 %d)" % ctypes.get_last_error())
        sys.exit(1)
    ov = Overlay(selftest=True)
    seen = []  # 시험 도중 창이 한 번이라도 보였는지

    def check():
        ov.root.update_idletasks()
        seen.append(bool(ov.root.winfo_viewable()) or bool(_u32.IsWindowVisible(ov._hwnd())))

    def labels():
        out = []

        def walk(w):
            for c in w.winfo_children():
                if isinstance(c, tk.Label) and c.cget("text"):
                    out.append(c.cget("text"))
                walk(c)
        walk(ov.root)
        return out

    check()
    t = time.time()
    data = fetch()
    first = time.time() - t
    stock_times = []

    def read_stock_twice():  # 실제 오버레이와 똑같이 백그라운드 스레드에서만 읽는다 (첫 읽기 ~1초, 그다음은 갱신)
        for _ in range(2):
            _stock["tried"] = 0.0
            t0 = time.time()
            fetch_stock()
            stock_times.append(time.time() - t0)

    if data["source"] == "live" and stock_reader is not None:
        th = threading.Thread(target=read_stock_twice, daemon=True)
        th.start()
        th.join(60)
    data["stock"] = stock_view()
    ov.model = build_model(data)
    for detail in (False, True):
        ov.detail = detail
        ov.render()
        check()
        f = ov.fit_info
        print("=== %s 모드: 내용 높이 %d, 표시 %d, 창 높이 %d (작업 영역 %d~%d), 라벨 %d개 ===" % (
            "상세" if detail else "간단", f["content"], f["shown"], f["window"], f["work_area"][0],
            f["work_area"][1], len(labels())))
        print(model_text(ov.model, detail))
    names = [bool(it.get("name")) for o in data["orders"] for it in o["items"]]
    print("=== 이름 출처 ===")
    print("source=%s, 게임에서 읽은 물건 이름 %d/%d, 의뢰인 이름 %d/%d, 납품처 이름 %d/%d" % (
        data["source"], sum(names), len(names),
        sum(1 for o in data["orders"] if o.get("npc_name")), len(data["orders"]),
        sum(1 for o in data["orders"] if o.get("place_name")), len(data["orders"])))
    print("=== 보유 수량 ===")
    sv = data["stock"]
    if stock_reader is None:
        print("stock: 사용 안 함 (stock_reader.py 없음) -> 필요 수량만 표시")
    elif sv is None:
        print("stock: 읽지 않음 (source=%s) -> 필요 수량만 표시" % data["source"])
    elif "error" in sv:
        print("stock: 읽기 불가 (%s) -> 필요 수량만 표시" % sv["error"])
    else:
        rows = [t for t in ov.model["totals"] if "have_text" in t]
        print("stock: complete=%s local_player_known=%s, 물건 %d종 읽음, 주문 물건 중 충분 %d/%d, "
              "첫 읽기 %.3fs, 갱신 %.4fs" % (sv["complete"], sv["local_player_known"], len(sv["items"]),
                                        sum(1 for t in rows if t["enough"]), len(rows),
                                        stock_times[0], stock_times[-1]))
    fb = build_model(dict(data, stock={"error": "selftest"}))  # 보유 읽기 실패 -> 예전과 같은 "필요 수량만"
    print("보유 읽기 실패 시: 힌트='%s', 보유 표시 행 %d개, 합계 행 %d개 (필요 수량만)" % (
        fb["stock_hint"], sum(1 for t in fb["totals"] if "have_text" in t), len(fb["totals"])))
    # 높이 제한: 주문이 아주 많을 때(가짜 40건, 상세) 작업 영역을 넘지 않고 휠로 스크롤되는지
    print("=== 높이 제한 시험 (가짜 주문 40건, 상세) ===")
    ov.model = build_model({"source": "live", "orders": _fake_orders(40), "note": ""})
    for area in (None, (0, 600)):
        ov.area = area
        ov.render()
        check()
        f = ov.fit_info
        y0 = ov.canvas.yview()[0]
        ov.root.event_generate("<MouseWheel>", delta=-120, when="now")
        y1 = ov.canvas.yview()[0]
        ov.root.event_generate("<MouseWheel>", delta=120, when="now")
        top, bottom = f["work_area"]
        print("작업 영역 %d~%d: 내용 %d -> 표시 %d, 창 %d~%d, 영역 안=%s, 스크롤 필요=%s, 휠 스크롤 동작=%s, 안내='%s'" % (
            top, bottom, f["content"], f["shown"], f["top"], f["top"] + f["window"],
            top <= f["top"] and f["top"] + f["window"] <= bottom, ov.clipped, y1 > y0, ov.l_more.cget("text")))
    ex = _u32.GetWindowLongPtrW(ov._hwnd(), GWL_EXSTYLE)
    check()
    print("=== 창 상태 ===")
    print("window ever visible: %s (state=%s, alpha=%s, geometry=%s)" % (
        any(seen), ov.root.state(), ov.root.attributes("-alpha"), ov.root.geometry()))
    print("WS_EX_NOACTIVATE=%s TOOLWINDOW=%s" % (bool(ex & WS_EX_NOACTIVATE), bool(ex & WS_EX_TOOLWINDOW)))
    fg_stop.set()
    watcher.join(2)
    # 사용자의 데스크톱에서 본 맨 앞 창: 시험 내내 그대로였는지, 이 프로그램의 창이 맨 앞이 된 적이 있는지
    print("foreground window unchanged: %s, ever taken by this program: %s (private desktop, %d window(s) seen in front)" % (
        len(fg_seen) == 1 and next(iter(fg_seen))[0] == fg_before,
        any(pid == os.getpid() for _h, pid in fg_seen), len(fg_seen)))
    print("first read: %.3fs, refresh: %.4fs" % (first, _time_fetch()))
    ov.quit()


def _time_fetch():
    t = time.time()
    fetch()
    return time.time() - t


def main():
    if "--selftest" in sys.argv:
        selftest()
        return
    try:
        ov = Overlay()
        ov.root.mainloop()
    except Exception:
        fatal()
        sys.exit(1)


if __name__ == "__main__":
    main()
