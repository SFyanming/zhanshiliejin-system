#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""斩势猎金作战系统 · 后端服务
端口 8912，提供 /api/sentiment.json 接口
"""
import json, os, sys, time, threading, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from engine import analyze, goldpit_boards

CACHE = {"data": None, "ts": 0, "lock": threading.Lock(), "refreshing": False}
CACHE_LITE = {"data": None, "ts": 0}   # lite 版（不含黄金坑板块层）单独缓存
TTL = 180  # 3分钟缓存，避免频繁请求打爆数据源
_CALC_LOCK = threading.Lock()   # 冷算串行化：同一时刻只允许 1 轮 analyze，防并发重复拉东财


def _strip_goldpit(d):
    """从整包 payload 剥离黄金坑板块层（首屏用不到，点了黄金坑检测再单独取）"""
    out = dict(d)
    th = dict(out.get("themes") or {})
    th.pop("goldpit", None)          # 键一并移除，前端按需判断更干净
    out["themes"] = th
    return out


def _bg_refresh():
    """后台预刷新：缓存快过期时提前重算，让下一位请求者不再撞冷算
    （2026-11-06：冷算最长约40s，过期后第一个请求者要全程等待）。"""
    try:
        # 2026-11-09 拆分后：后台只刷首屏数据（lite），不再无条件重算黄金坑板块层。
        # 黄金坑由 /api/goldpit.json 按需触发（goldpit_boards 自带 300s 缓存 + 并发锁），
        # 没人点黄金坑时服务器对东财的黄金坑请求 = 0，请求总量比拆分前只减不增。
        with _CALC_LOCK:
            d = analyze(lite=True)
        with CACHE["lock"]:
            if d.get("status") == "ok" or True:
                CACHE["data"] = d
                CACHE["ts"] = time.time()
                CACHE_LITE["data"] = d
                CACHE_LITE["ts"] = time.time()
    except Exception:
        pass
    finally:
        CACHE["refreshing"] = False


def get_payload(lite=False):
    """2026-11-09 拆分：lite=True 首屏快速版——跳过黄金坑板块层（省 5~9 秒冷算）。
    整包缓存新鲜时 lite 直接剥离复用；否则走 analyze(lite=True) 单独算、单独缓存。"""
    now = time.time()
    with CACHE["lock"]:
        if CACHE["data"] and now - CACHE["ts"] < TTL:
            # 剩余不足 45s 时后台提前刷新，稳态请求永远命中热缓存
            if TTL - (now - CACHE["ts"]) < 45 and not CACHE["refreshing"]:
                CACHE["refreshing"] = True
                threading.Thread(target=_bg_refresh, daemon=True).start()
            if lite:
                return _strip_goldpit(CACHE["data"])
            return CACHE["data"]
        if CACHE["data"] and CACHE["refreshing"]:
            out = CACHE["data"]   # 后台正在刷，旧数据先顶着
            return _strip_goldpit(out) if lite else out
        if lite and CACHE_LITE["data"] and now - CACHE_LITE["ts"] < TTL:
            # 拆分后主用 lite 缓存：后台预刷新也必须挂在这里，
            # 否则 lite 缓存过期后第一个学员会重新撞上 25s 冷算
            if TTL - (now - CACHE_LITE["ts"]) < 45 and not CACHE["refreshing"]:
                CACHE["refreshing"] = True
                threading.Thread(target=_bg_refresh, daemon=True).start()
            return CACHE_LITE["data"]
    # 冷算只允许 1 个线程跑（开机预热 / 首个学员请求 / 缓存过期后台刷新互不重复）
    with _CALC_LOCK:
        now = time.time()
        with CACHE["lock"]:
            if CACHE["data"] and now - CACHE["ts"] < TTL:
                return _strip_goldpit(CACHE["data"]) if lite else CACHE["data"]
            if lite and CACHE_LITE["data"] and now - CACHE_LITE["ts"] < TTL:
                return CACHE_LITE["data"]
        try:
            d = analyze(lite=lite)
        except Exception as e:
            with CACHE["lock"]:
                if CACHE["data"]:
                    out = CACHE["data"]
                    return _strip_goldpit(out) if lite else out
            return {"status": "error", "msg": f"{type(e).__name__}: {e}"}
        now = time.time()

    m = d["metrics"]
    out = {
        "status": "ok",
        "updated": datetime.datetime.now().strftime("%H:%M:%S"),
        # 整包透传：新增维度/诊断/打法/梯队无需改这里
        **{k: v for k, v in d.items() if k != "detail"},
    }
    if lite:
        out = _strip_goldpit(out)   # 连 null 键一并去掉，前端按需端点判断更干净
    with CACHE["lock"]:
        if lite:
            CACHE_LITE["data"] = out
            CACHE_LITE["ts"] = now
        else:
            CACHE["data"] = out
            CACHE["ts"] = now
    return out


INDEX = None
DIAG_JS = None


def read_index():
    global INDEX, DIAG_JS
    base = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(base, "index.html"), encoding="utf-8") as f:
        INDEX = f.read().encode("utf-8")
    p = os.path.join(base, "diagnosis.js")
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            DIAG_JS = f.read().encode("utf-8")
    else:
        DIAG_JS = None


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self):
        p = self.path.split("?")[0]
        if p in ("/", "/index.html"):
            if INDEX is None:
                read_index()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(INDEX)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
        elif p == "/diagnosis.js":
            if DIAG_JS is None:
                read_index()
            if DIAG_JS is None:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript; charset=utf-8")
                self.send_header("Content-Length", str(len(DIAG_JS)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
        elif p in ("/health", "/api/sentiment.json", "/api.php"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", "2")
            self.end_headers()
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def do_GET(self):
        p = self.path.split("?")[0]
        if p == "/__v":
            try:
                v = str(int(os.path.getmtime(os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html"))))
            except Exception:
                v = "0"
            self._send(200, v.encode("utf-8"), "text/plain; charset=utf-8")
        elif p in ("/", "/index.html"):
            if INDEX is None:
                read_index()
            self._send(200, INDEX, "text/html; charset=utf-8")
        elif p == "/diagnosis.js":
            if DIAG_JS is None:
                read_index()
            if DIAG_JS is None:
                self._send(404, b"not found", "text/plain")
            else:
                self._send(200, DIAG_JS, "application/javascript; charset=utf-8")
        elif p in ("/api/sentiment.json", "/api.php"):
            lite = "lite=1" in (self.path or "")
            data = json.dumps(get_payload(lite=lite), ensure_ascii=False).encode("utf-8")
            self._send(200, data, "application/json; charset=utf-8")
        elif p == "/api/goldpit.json":
            # 黄金坑板块层按需端点（2026-11-09）：点「黄金坑检测」时才取，
            # goldpit_boards 自带 300s 缓存 + 落盘兜底，后台预刷新时已被保温
            try:
                gp = goldpit_boards()
                data = json.dumps({"status": "ok", "goldpit": gp},
                                  ensure_ascii=False).encode("utf-8")
            except Exception as e:
                data = json.dumps({"status": "error", "msg": f"{type(e).__name__}: {e}"},
                                  ensure_ascii=False).encode("utf-8")
            self._send(200, data, "application/json; charset=utf-8")
        elif p == "/health":
            self._send(200, b'{"ok":true}', "application/json")
        else:
            self._send(404, b"not found", "text/plain")


def _warmup():
    """2026-11-09 开机预热：服务启动即后台算好首屏数据。
    原本这轮冷算由「重启后第一个学员」承担（约25秒），现在挪到开机后台，
    学员打开直接命中热缓存秒开。请求总量 1:1 平移，不增加对东财的调用。"""
    time.sleep(1)
    try:
        get_payload(lite=True)
    except Exception:
        pass


if __name__ == "__main__":
    read_index()
    PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8912
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), H)
    print(f"斩势猎金作战系统服务已启动 :{PORT}", flush=True)
    threading.Thread(target=_warmup, daemon=True).start()
    srv.serve_forever()