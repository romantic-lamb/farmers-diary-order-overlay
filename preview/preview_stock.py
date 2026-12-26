# -*- coding: utf-8 -*-
"""미리보기: 보유 / 필요 수량 패널 (시험용 리더 사용, 정식 버전이 나오면 지워도 됨).

끌어서 이동, 우클릭으로 종료. 게임은 읽기 전용으로만 연다.
"""
import ctypes
import os
import queue
import sys
import threading
import time
import tkinter as tk

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.dont_write_bytecode = True
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "stock_proto"))

LABELS = (("pockets_local", "내 주머니"), ("storage", "보관"), ("loose_on_farm", "바닥"),
          ("on_delivery_points", "납품대"), ("other", "다른 사람·기타"))


def fetch():
    """[(need, have, name, where_text)], 상태 문자열"""
    import stock_reader
    rows = stock_reader.need_vs_have()
    out = []
    for r in rows:
        have = r.get("have_by_category") or r.get("have") or {}
        where = " · ".join("%s %d" % (ko, have[k]) for k, ko in LABELS if have.get(k))
        far = r.get("far_last_seen") or {}
        far_n = sum(far.values()) if isinstance(far, dict) else int(far or 0)
        out.append((r.get("need") or 0, r.get("have_total") or 0, r.get("name") or r.get("en") or "?",
                    where, far_n))
    out.sort(key=lambda t: -t[0])
    return out


def worker(q, stop):
    while not stop.is_set():
        try:
            q.put(("ok", fetch()))
        except ProcessLookupError:
            q.put(("msg", "게임 실행 대기 중"))
        except BaseException as e:  # 미리보기라 어떤 오류든 창은 유지
            q.put(("msg", "읽기 실패: %s" % (str(e)[:60] or type(e).__name__)))
        stop.wait(2.0)


def main():
    if "--once" in sys.argv:  # 창 없이 한 번 읽어 출력
        sys.stdout.reconfigure(encoding="utf-8")
        for need, have, name, where, far in fetch():
            print("%3d / %-3d %s   %s%s" % (have, need, name, where, "  (~멀리 %d)" % far if far else ""))
        return
    BG, FG, DIM, OK = "#1b1d22", "#e8e6df", "#8d8a80", "#7bd67b"
    root = tk.Tk()
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    root.attributes("-alpha", 0.9)
    root.configure(bg=BG)
    root.geometry("+40+120")
    tk.Label(root, text="보유 / 필요  (미리보기)", bg=BG, fg=FG, font=("Malgun Gothic", 11, "bold"),
             anchor="w").pack(fill="x", padx=10, pady=(8, 0))
    status = tk.Label(root, text="읽는 중…", bg=BG, fg=DIM, font=("Malgun Gothic", 8), anchor="w")
    status.pack(fill="x", padx=10)
    body = tk.Frame(root, bg=BG)
    body.pack(fill="both", padx=10, pady=(4, 10))

    drag = {}

    def press(e):
        drag["d"] = (e.x_root - root.winfo_x(), e.y_root - root.winfo_y())

    def move(e):
        if "d" in drag:
            root.geometry("+%d+%d" % (e.x_root - drag["d"][0], e.y_root - drag["d"][1]))

    stop = threading.Event()

    def quit_(e=None):
        stop.set()
        root.destroy()

    def bind(w):
        w.bind("<ButtonPress-1>", press)
        w.bind("<B1-Motion>", move)
        w.bind("<Button-3>", quit_)
        for c in w.winfo_children():
            bind(c)

    q = queue.Queue()
    state = {}
    threading.Thread(target=worker, args=(q, stop), daemon=True).start()

    def pump():
        try:
            item = None
            while True:
                item = q.get_nowait()
        except queue.Empty:
            pass
        try:
            if item:
                kind, data = item
                if kind == "msg":
                    status.config(text=data)
                else:
                    status.config(text="● 실시간 · 끌어서 이동 · 우클릭 종료")
                    if data != state.get("data"):
                        state["data"] = data
                        rows = state.setdefault("rows", [])
                        while len(rows) < len(data):  # 줄은 필요할 때만 새로 만든다
                            row = tk.Frame(body, bg=BG)
                            row.pack(fill="x")
                            a = tk.Label(row, bg=BG, font=("Malgun Gothic", 11, "bold"), width=9, anchor="e")
                            b = tk.Label(row, bg=BG, font=("Malgun Gothic", 11), anchor="w")
                            c = tk.Label(row, bg=BG, fg=DIM, font=("Malgun Gothic", 8), anchor="w")
                            for w in (a, b, c):
                                w.pack(side="left")
                            rows.append((row, a, b, c))
                            bind(row)
                        while len(rows) > len(data):
                            rows.pop()[0].destroy()
                        for (row, a, b, c), (need, have, name, where, far) in zip(rows, data):
                            color = OK if have >= need else FG
                            for w, text, fg in ((a, "%s%d / %d" % ("~" if far else "", have, need), color),
                                                (b, "  " + name, color), (c, "  " + where if where else "", DIM)):
                                if w.cget("text") != text or str(w.cget("fg")) != fg:
                                    w.config(text=text, fg=fg)
        finally:
            root.after(500, pump)

    root.update_idletasks()
    try:  # 게임 포커스를 뺏지 않게
        u = ctypes.windll.user32
        u.GetAncestor.restype = ctypes.c_void_p
        u.GetWindowLongPtrW.restype = ctypes.c_ssize_t
        u.GetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int]
        u.SetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
        h = u.GetAncestor(ctypes.c_void_p(root.winfo_id()), 2) or root.winfo_id()
        u.SetWindowLongPtrW(h, -20, u.GetWindowLongPtrW(h, -20) | 0x08000000 | 0x00000080)
    except Exception:
        pass
    bind(root)

    def keep_top():
        root.attributes("-topmost", True)
        root.after(3000, keep_top)

    keep_top()
    pump()
    root.mainloop()


if __name__ == "__main__":
    main()
