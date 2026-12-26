# -*- coding: utf-8 -*-
"""Farmer's Diary - 납품 합계 오버레이.

게임 화면 위에 항상 떠 있는 작은 창으로, 수락한 주문에 필요한 물건의 합계를 실시간으로 보여 줍니다.
게임 메모리를 "읽기만" 하며(live_reader.py), 게임/세이브 파일은 절대 건드리지 않습니다.

    창 끌기            : 마우스 왼쪽 버튼으로 아무 곳이나 잡고 이동 (위치는 overlay_pos.json 에 기억)
    [상세] / [간단]    : 주문별 내역 보기 전환 (단축키 Ctrl+Alt+O)
    [x] 또는 우클릭    : 종료

    python overlay.py             실행
    python overlay.py --selftest  창을 만들고 한 번 갱신한 뒤, 표시 내용을 글자로 출력하고 종료
"""
import ctypes
import json
import os
import queue
import sys
import threading
import time
import tkinter as tk
from ctypes import wintypes as wt

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import farmers_orders as fo  # noqa: E402  (세이브 파일 읽기 + 한글 이름표)
import live_reader  # noqa: E402  (게임 메모리 읽기)

POS_FILE = os.path.join(HERE, "overlay_pos.json")
POLL_SECONDS = 1.5
WIDTH = 300
FONT = "Malgun Gothic"
BG, FG, DIM, ACCENT = "#15171c", "#f2f2f2", "#8c93a0", "#ffd166"
GREEN, AMBER, RED = "#6fdc8c", "#ffb454", "#ff6b6b"

# farmers_orders.KO 에 없는 이름 보충 (게임 안 표기와 조금 다를 수 있음). 없으면 영어 이름 그대로.
KO_EXTRA = {
    "Glazed Donut": "글레이즈 도넛", "Veggie Fritters": "채소 튀김", "Cornbread": "옥수수빵",
    "Apple Jam": "사과잼", "Olive Oil": "올리브유", "Onion Rings": "어니언 링",
    "Caramel Popcorn": "캐러멜 팝콘", "Lemonade": "레모네이드", "Olive": "올리브", "Lemon": "레몬",
}
KO_NPC = {
    "Fred": "프레드", "Rita": "리타", "Mini Mart": "미니마트", "Video Rental": "비디오 대여점",
    "School Cafeteria": "학교 급식실", "Motel": "모텔", "Community Center": "커뮤니티 센터",
    "Factory": "공장",
}


def ko_item(en):
    package = en.endswith(" Package")
    base = en[:-8] if package else en
    ko = fo.KO.get(base) or KO_EXTRA.get(base)
    if not ko:
        return en
    return ko + (" " + fo.KO.get("Package", "상자") if package else "")


def ko_npc(npc):
    return KO_NPC.get(npc, npc)


# ---------------------------------------------------------------- 데이터 (백그라운드 스레드)
def _save_orders():
    """(orders, 저장 시각 문자열) - 세이브 파일 기준. 실패하면 (None, 이유)."""
    try:
        path = fo.latest_save()
        orders, _totals = fo.load(path)
        stamp = time.strftime("%H:%M", time.localtime(os.path.getmtime(path)))
        return [{"npc": o["npc"], "hours": o["hours"], "money": o["money"], "min_quality": o["min_quality"],
                 "items": [{"en": it["en"], "qty": it["qty"]} for it in o["items"]]} for o in orders], stamp
    except (SystemExit, Exception) as e:  # farmers_orders 는 세이브가 없으면 SystemExit 을 던진다
        return None, str(e)


def fetch(progress=None):
    """현재 상태 한 번 읽기 -> {"source": "live"|"save"|"none", "orders": [...], "note": str}"""
    reason = ""
    try:
        orders = live_reader.read_orders(progress)
        return {"source": "live", "orders": orders, "note": ""}
    except ProcessLookupError:
        reason = "게임이 실행 중이 아님"
    except live_reader.OrderBoardNotFound:
        reason = "게임 실행 중 · 주문 게시판 없음(메인 메뉴/로딩)"
    except Exception as e:  # 예상 못 한 오류도 창을 죽이지 않는다
        reason = "실시간 읽기 실패: %s" % (str(e)[:60] or type(e).__name__)
    orders, stamp = _save_orders()
    if orders is None:
        return {"source": "none", "orders": [], "note": reason}
    return {"source": "save", "orders": orders, "note": reason, "saved": stamp}


def build_model(data):
    """화면에 그릴 내용 (글자만). 같은 모델이면 다시 그리지 않는다."""
    orders = data["orders"]
    totals = {}
    for o in orders:
        for it in o["items"]:
            t = totals.setdefault(it["en"], {"en": it["en"], "name": ko_item(it["en"]), "qty": 0, "orders": 0})
            t["qty"] += it["qty"]
            t["orders"] += 1
    totals = sorted(totals.values(), key=lambda t: (-t["qty"], t["name"]))
    if data["source"] == "live":
        status, color = "● 실시간 (LIVE)", GREEN
    elif data["source"] == "save":
        status, color = "▲ 세이브 파일 기준 (%s 저장) - 오래된 정보일 수 있음" % data.get("saved", "?"), AMBER
    else:
        status, color = "■ 읽을 수 없음", RED
    cards = []
    for o in sorted(orders, key=lambda o: (o["hours"] is None or o["hours"] < 0, o["hours"] or 0)):
        h = o["hours"]
        cards.append({
            "npc": ko_npc(o["npc"]),
            "hours": "기한 없음" if h is None or h < 0 else "%d시간" % h,
            "urgent": h is not None and 0 <= h <= 6,
            "quality": o["min_quality"] or 0,
            "items": [(it["qty"], ko_item(it["en"])) for it in o["items"]],
        })
    return {"title": "필요한 물건 합계", "count": "주문 %d건" % len(orders), "status": status,
            "status_color": color, "note": data.get("note", ""), "totals": totals, "orders": cards}


def model_text(model, detail):
    lines = ["%s  (%s)" % (model["title"], model["count"]), model["status"]]
    if model["note"]:
        lines.append(model["note"])
    if not model["totals"]:
        lines.append("수락한 주문이 없습니다.")
    for t in model["totals"]:
        lines.append("%4d  %s%s" % (t["qty"], t["name"], "  (주문 %d건)" % t["orders"] if t["orders"] > 1 else ""))
    if detail:
        lines.append("-- 주문별 --")
        for c in model["orders"]:
            lines.append("%s · %s · 최소 품질 %d" % (c["npc"], c["hours"], c["quality"]))
            lines += ["    %3d  %s" % it for it in c["items"]]
    return "\n".join(lines)


class Poller(threading.Thread):
    def __init__(self, out):
        super().__init__(daemon=True)
        self.out, self.stop = out, threading.Event()

    def run(self):
        while not self.stop.is_set():
            t = time.time()
            try:
                data = fetch(lambda text: self.out.put(("progress", text)))
            except BaseException as e:  # 절대 스레드가 죽지 않게
                data = {"source": "none", "orders": [], "note": "오류: %s" % str(e)[:60]}
            self.out.put(("data", data))
            # 실시간이 안 될 때는 조금 천천히 다시 시도
            wait = POLL_SECONDS if data["source"] == "live" else 3.0
            self.stop.wait(max(0.2, wait - (time.time() - t)))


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
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        x = cfg.get("x", sw - WIDTH - 24)
        y = cfg.get("y", 24)
        self.x = min(max(0, int(x)), max(0, sw - 60))
        self.y = min(max(0, int(y)), max(0, sh - 40))
        root.geometry("+%d+%d" % (self.x, self.y))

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
        self.body = tk.Frame(root, bg=BG, width=WIDTH)
        self.body.pack(fill="both", padx=10, pady=(4, 10))
        tk.Frame(root, bg=BG, width=WIDTH, height=1).pack()  # 최소 폭 고정

        b_quit.bind("<ButtonRelease-1>", lambda e: self.quit())
        self.b_mode.bind("<ButtonRelease-1>", lambda e: self.toggle())
        self._buttons = (b_quit, self.b_mode)
        self._bind_drag(root)
        root.bind("<Button-3>", self._menu)
        self.menu = None

        self._drag = (0, 0)
        self.render()
        root.update_idletasks()
        self._no_activate(show=False)  # 보이기 전에 먼저 걸어서, 나타날 때도 게임 포커스를 뺏지 않게
        root.deiconify()
        root.update_idletasks()
        self._no_activate()

        self.poller = Poller(self.q)
        self.poller.start()
        if not selftest:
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
        self._no_activate()
        self.root.after(2000, self._keep_on_top)

    # ---- 끌기 / 버튼 / 메뉴
    def _bind_drag(self, w):
        if w in self._buttons:
            return
        w.bind("<ButtonPress-1>", self._drag_start)
        w.bind("<B1-Motion>", self._drag_move)
        w.bind("<ButtonRelease-1>", self._drag_end)

    def _drag_start(self, e):
        self._drag = (e.x_root - self.x, e.y_root - self.y)

    def _drag_move(self, e):
        self.x, self.y = e.x_root - self._drag[0], e.y_root - self._drag[1]
        self.root.geometry("+%d+%d" % (self.x, self.y))

    def _drag_end(self, e):
        self._save_cfg()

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
        self.poller.stop.set()
        self._save_cfg()
        try:
            live_reader.close()
        except Exception:
            pass
        self.root.destroy()

    # ---- 갱신
    def _pump(self):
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
        self.root.after(150, self._pump)

    def render(self):
        m = self.model
        self.b_mode.config(text="간단" if self.detail else "상세")
        for w in self.body.winfo_children():
            w.destroy()
        if m is None:
            self.l_count.config(text="")
            self.l_status.config(text=self.progress, fg=DIM)
            return
        self.l_count.config(text=m["count"])
        self.l_status.config(text=m["status"] + ("\n" + m["note"] if m["note"] else ""), fg=m["status_color"])
        body = self.body
        if not m["totals"]:
            tk.Label(body, text="수락한 주문이 없습니다.", bg=BG, fg=DIM, font=self.f_item, anchor="w").pack(fill="x")
        grid = tk.Frame(body, bg=BG)
        grid.pack(fill="x")
        grid.columnconfigure(1, weight=1)
        for r, t in enumerate(m["totals"]):
            tk.Label(grid, text=str(t["qty"]), bg=BG, fg=ACCENT, font=self.f_qty, anchor="e", width=3).grid(
                row=r, column=0, sticky="e")
            tk.Label(grid, text=t["name"], bg=BG, fg=FG, font=self.f_item, anchor="w").grid(
                row=r, column=1, sticky="w", padx=(8, 0))
            if t["orders"] > 1:
                tk.Label(grid, text="%d건" % t["orders"], bg=BG, fg=DIM, font=self.f_small, anchor="e").grid(
                    row=r, column=2, sticky="e")
        if self.detail and m["orders"]:
            tk.Frame(body, bg="#3a3f4b", height=1).pack(fill="x", pady=(8, 4))
            for c in m["orders"]:
                row = tk.Frame(body, bg=BG)
                row.pack(fill="x", pady=(3, 0))
                tk.Label(row, text=c["npc"], bg=BG, fg=FG, font=self.f_card, anchor="w").pack(side="left")
                tk.Label(row, text="품질 %d+" % c["quality"] if c["quality"] else "품질 무관", bg=BG, fg=DIM,
                         font=self.f_small).pack(side="right")
                tk.Label(row, text=c["hours"], bg=BG, fg=RED if c["urgent"] else DIM,
                         font=self.f_small).pack(side="right", padx=(0, 8))
                tk.Label(body, text="   ".join("%s ×%d" % (name, qty) for qty, name in c["items"]), bg=BG,
                         fg="#c9ced8", font=self.f_small, anchor="w", justify="left",
                         wraplength=WIDTH - 24).pack(fill="x", padx=(8, 0))
        self._bind_tree(self.root)

    def _bind_tree(self, w):
        self._bind_drag(w)
        if w is not self.root:
            w.bind("<Button-3>", self._menu)
        for c in w.winfo_children():
            if not isinstance(c, tk.Toplevel):
                self._bind_tree(c)


def selftest():
    """창을 실제로 만들고 한 번 갱신한 뒤, 그려진 내용을 글자로 출력하고 끝낸다."""
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    fg_before = _u32.GetForegroundWindow()
    ov = Overlay(selftest=True)
    t0 = time.time()
    while ov.model is None and time.time() - t0 < 60:
        ov.root.update()
        time.sleep(0.05)
    for detail in (False, True):
        ov.detail = detail
        ov.render()
        ov.root.update()
        time.sleep(0.3)
        ov.root.update()
        labels = []

        def walk(w):
            for c in w.winfo_children():
                if isinstance(c, tk.Label) and c.cget("text"):
                    labels.append(c.cget("text"))
                walk(c)
        walk(ov.root)
        print("=== %s 모드: 창 %dx%d @ (%d,%d), 라벨 %d개 ===" % (
            "상세" if detail else "간단", ov.root.winfo_width(), ov.root.winfo_height(),
            ov.root.winfo_x(), ov.root.winfo_y(), len(labels)))
        print(model_text(ov.model, detail) if ov.model else "(데이터 없음)")
    ex = _u32.GetWindowLongPtrW(ov._hwnd(), GWL_EXSTYLE)
    print("=== 창 상태 ===")
    print("WS_EX_NOACTIVATE=%s TOPMOST=%s TOOLWINDOW=%s viewable=%s" % (
        bool(ex & WS_EX_NOACTIVATE), bool(ex & WS_EX_TOPMOST), bool(ex & WS_EX_TOOLWINDOW),
        bool(ov.root.winfo_viewable())))
    print("foreground window unchanged: %s" % (_u32.GetForegroundWindow() == fg_before))
    ov.poller.stop.set()
    ov.poller.join(10)
    print("refresh time: %.4fs" % _time_fetch())
    ov.quit()


def _time_fetch():
    t = time.time()
    fetch()
    return time.time() - t


def main():
    if "--selftest" in sys.argv:
        selftest()
        return
    ov = Overlay()
    ov.root.mainloop()


if __name__ == "__main__":
    main()
