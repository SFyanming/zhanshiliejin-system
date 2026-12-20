#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
斩势猎金作战系统 engine.py  —— v2.0 八维增强版
源自《育鸿第四棒》四看法，扩展为「四看 + 四维」八维体系：

  四看（原始）
    1. 涨停家数   —— 人气
    2. 赚钱效应   —— 炸板率 + 昨日涨停今日表现（打板实收）
    3. 资金活跃度 —— 龙虎榜
    4. 连板高度   —— 突破压制位

  四维（新增）
    5. 晋级效率   —— N板→N+1板晋级率（短线接力意愿，最核心）
    6. 恐慌程度   —— 跌停家数 / 断层风险（昨日涨停今日跌停）
    7. 封板质量   —— 封成比（封单/流通市值）+ 早盘封板占比
    8. 题材聚焦   —— 行业集中度（主线是否明确）

数据源（全部实测可用）:
  push2ex.eastmoney.com        涨停池/炸板池/跌停池  ✅
  datacenter-web.eastmoney.com 龙虎榜                ✅
  qt.gtimg.cn (腾讯)            批量行情             ✅  ← 关键：东财 push2 在腾讯云被断连
"""
import json, sys, os, time, datetime, argparse, re, threading
from collections import Counter
import requests

UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
      "Referer": "https://quote.eastmoney.com/",
      "Accept": "*/*"}
S = requests.Session(); S.headers.update(UA)
TIMEOUT = 15

EM_UT = "7eea3edcaed734bea9cbfc24409ed989"


def _get(url, params, tries=3):
    for i in range(tries):
        try:
            r = S.get(url, params=params, timeout=TIMEOUT)
            if r.status_code == 200:
                return r.json()
        except Exception:
            pass
        time.sleep(0.5 * (i + 1))
    return None


# ────────────────────────── 交易日 / 池子 ──────────────────────────

def trade_dates(n=30):
    out, d = [], datetime.date.today()
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.strftime("%Y%m%d"))
        d -= datetime.timedelta(days=1)
    return list(reversed(out))


def pool(api, date, sort):
    j = _get("https://push2ex.eastmoney.com/" + api,
             {"ut": EM_UT, "dpt": "wz.ztzt", "Pageindex": 0, "pagesize": 800,
              "sort": sort, "date": date, "_": str(int(time.time() * 1000))})
    return ((j or {}).get("data") or {}).get("pool") or []


def zt_pool(d):
    return pool("getTopicZTPool", d, "fbt:asc")


def zb_pool(d):
    return pool("getTopicZBPool", d, "fbt:asc")


def dt_pool(d):
    return pool("getTopicDTPool", d, "fund:asc")


# ────────────────────── 腾讯批量行情（关键补充源）──────────────────────

def _tx(c):
    return ("sh" if c[0] == "6" else ("bj" if c[0] in "48" else "sz")) + c


_TX_CACHE = {}


def quotes(codes):
    """腾讯批量行情：一次最多 60 只，返回 {code: {pct, close, prev, name}}"""
    codes = [c for c in dict.fromkeys(codes) if c]
    todo = [c for c in codes if c not in _TX_CACHE]
    for i in range(0, len(todo), 60):
        chunk = todo[i:i + 60]
        try:
            r = S.get("https://qt.gtimg.cn/q=" + ",".join(_tx(c) for c in chunk),
                      timeout=TIMEOUT)
            r.encoding = "gbk"
            for seg in r.text.split(";"):
                seg = seg.strip()
                if not seg or "=" not in seg:
                    continue
                try:
                    p = seg.split("=")[1].strip('"').split("~")
                    if len(p) > 32 and p[32] not in ("", "-"):
                        _TX_CACHE[p[2]] = {"pct": float(p[32]), "close": p[3],
                                            "prev": p[4], "name": p[1]}
                except Exception:
                    continue
        except Exception:
            time.sleep(0.5)
    return {c: _TX_CACHE[c] for c in codes if c in _TX_CACHE}


# ────────────────────────── 龙虎榜 ──────────────────────────

def _fmt(d):
    return f"{d[:4]}-{d[4:6]}-{d[6:]}"


_LHB_CACHE = {}


def lhb_by_day(dates):
    todo = [d for d in dates if d not in _LHB_CACHE]
    if not todo:
        return {d: _LHB_CACHE[d] for d in dates}
    lo, hi = _fmt(min(todo)), _fmt(max(todo))
    j = _get("https://datacenter-web.eastmoney.com/api/data/v1/get",
             {"reportName": "RPT_DAILYBILLBOARD_DETAILSNEW",
              "columns": "TRADE_DATE,BILLBOARD_DEAL_AMT",
              "pageNumber": 1, "pageSize": 3000, "sortColumns": "TRADE_DATE",
              "sortTypes": -1, "source": "WEB", "client": "WEB",
              "filter": f"(TRADE_DATE>='{lo}')(TRADE_DATE<='{hi}')"})
    rows = (((j or {}).get("result") or {}).get("data")) or []
    agg = {d: 0.0 for d in todo}
    for r in rows:
        key = str(r.get("TRADE_DATE", ""))[:10].replace("-", "")
        if key in agg:
            agg[key] += float(r.get("BILLBOARD_DEAL_AMT") or 0)
    for d in todo:
        _LHB_CACHE[d] = agg[d]
    return {d: _LHB_CACHE[d] for d in dates}


# ────────────────────── 课件三大标准取数 ──────────────────────
# 《育鸿第四棒》：①涨得多-近3日涨幅居前且看资金 ②涨得好-近5日涨停≥15家
# ③资金追-龙虎榜上榜次数多、净买入多

_ZT5_CACHE = {}


def zt5_pools(dates):
    """近5日涨停池（按日缓存，历史池不变可长期复用）"""
    out = {}
    for d in dates:
        if d not in _ZT5_CACHE:
            _ZT5_CACHE[d] = zt_pool(d)
        out[d] = _ZT5_CACHE[d]
    return out


# ── 概念板块层（题材风口用）──
# 涨停池自带的 hybk 是东财"二级行业"，同一题材（如数据要素）会被拆散到
# IT服务/软件开发/电视广播等多个行业，抱团度被低估。此处叠加"概念板块"
# 榜单：取当日涨幅前列的真实概念（过滤昨日系/重仓系/指数系等统计型板块），
# 逐个拉成分股，得到 股票代码 → 概念名列表 的多对多映射。
_CONCEPT_CACHE = {"ts": 0.0, "data": None}
# 概念映射磁盘缓存：盘中/隔日概念板块成员几乎不变，东财限流时用缓存兜底
_CONCEPT_FILE = os.environ.get("CONCEPT_CACHE_FILE", "/data/qingxu/concepts_cache.json")
_CONCEPT_DISK_TTL = 36 * 3600   # 磁盘缓存有效期（秒）——概念成员一日内稳定
_EM_HOSTS_CPT = ["82.push2.eastmoney.com", "28.push2.eastmoney.com",
                 "12.push2.eastmoney.com",
                 "36.push2.eastmoney.com", "7.push2.eastmoney.com",
                 "15.push2.eastmoney.com", "107.push2.eastmoney.com",
                 "20.push2.eastmoney.com",
                 "push2delay.eastmoney.com"]
_CPT_BAD = re.compile(
    r"昨日|含一字|打二板|表现|题材股|次新|退市|ST板块|B股|股通|重仓|指数|"
    r"宁组合|融资融券|转融券|破净|百元股|低价|高价|微盘|预盈|预亏|预增|预减|"
    r"业绩|送转|申购|壳资源|同花顺|热股|人气|多板|连板|涨停|首板|活跃|强势|"
    r"热门|龙虎|榜单|成交|换手|振幅|量比|涨幅|跌幅|举牌|回购|增持|重组|可转债|"
    r"新高|新低|反转")

def _cpt_disk_load():
    """读磁盘概念映射缓存；无/过期/损坏返回 (None, None)。"""
    try:
        if not os.path.exists(_CONCEPT_FILE):
            return None, None
        j = json.load(open(_CONCEPT_FILE, encoding="utf-8"))
        if time.time() - j.get("ts", 0) > _CONCEPT_DISK_TTL:
            return None, None
        m = j.get("map") or {}
        return (m or None), (j.get("size") or {})
    except Exception:
        return None, None


def _cpt_disk_save(smap, ssz=None):
    """概念映射写磁盘（限流恢复前的兜底；失败静默）。"""
    try:
        os.makedirs(os.path.dirname(_CONCEPT_FILE), exist_ok=True)
        tmp = _CONCEPT_FILE + ".tmp"
        json.dump({"ts": time.time(), "map": smap, "size": ssz or {}},
                  open(tmp, "w", encoding="utf-8"), ensure_ascii=False)
        os.replace(tmp, _CONCEPT_FILE)
    except Exception:
        pass


def _cpt_get(url, params):
    """多镜像轮换请求：逐个 host 试，拿到有效 JSON 即返回。
    与 _em_rot 同款防 WAF：节流 + 优先最近成功 host + timeout3 + 全局封锁。"""
    global _EM_LAST_OK
    if time.time() < _EM_BLOCK["until"]:
        return None
    order = list(_EM_HOSTS_CPT)
    if _EM_LAST_OK in order:
        order.remove(_EM_LAST_OK)
        order.insert(0, _EM_LAST_OK)
    tried = 0
    for host in order:
        if tried >= 4:
            break
        tried += 1
        try:
            time.sleep(_EM_THROTTLE)
            r = S.get("http://" + host + url, params=params, timeout=3)
            if r.status_code == 200:
                j = r.json()
                if isinstance(j, dict) and j.get("data"):
                    _EM_LAST_OK = host
                    _EM_BLOCK["fails"] = 0
                    return j
        except Exception:
            pass
    _EM_BLOCK["fails"] += 1
    if _EM_BLOCK["fails"] >= 3:
        # 连续 3 次全 host 失败才封锁（2026-10-23 修正，原为 >=1）：
        # 东财对服务器 IP 是连接级概率丢包（成功率约 1/6），单次失败即全局
        # 封锁会误杀正常通道，并连带掐断同 analyze 内所有 push2 请求
        # （2026-10-23 上午黄金坑整卡空掉就是被这条误杀的）。
        _EM_BLOCK["fails"] = 0
        _EM_BLOCK["until"] = time.time() + 45
    return None


def active_concepts():
    """返回 {股票代码: [概念名, ...]}；网络失败时依次回退磁盘缓存→None(调用方回退hybk)。
    同时把每个概念的成分股总数存入 _CONCEPT_CACHE["size"]（归属用：最窄概念优先）。"""
    now = time.time()
    if _CONCEPT_CACHE["data"] is not None and now - _CONCEPT_CACHE["ts"] < 600:
        return _CONCEPT_CACHE["data"]
    try:
        j = _cpt_get("/api/qt/clist/get",
                     {"pn": 1, "pz": 80, "po": 1, "np": 1, "fltt": 2, "invt": 2,
                      "fid": "f3", "fs": "m:90+t:3", "fields": "f12,f14,f3"})
        rows = ((j or {}).get("data") or {}).get("diff") or []
        cands = [r for r in rows if r.get("f14") and not _CPT_BAD.search(r["f14"])][:60]
        smap = {}
        ssz = {}
        for r in cands:
            bk, name = r["f12"], r["f14"]
            j2 = _cpt_get("/api/qt/clist/get",
                          {"pn": 1, "pz": 600, "po": 1, "np": 1, "fltt": 2, "invt": 2,
                           "fid": "f3", "fs": "b:" + bk, "fields": "f12"})
            d2 = (j2 or {}).get("data") or {}
            for s in d2.get("diff") or []:
                smap.setdefault(s.get("f12", ""), []).append(name)
            ssz[name] = d2.get("total") or 0
        if smap and len(smap) >= 800:
            # 质量门槛：WAF 部分放行时只拿到几百只股票的小映射，
            # 绝不用它覆盖磁盘上的完整缓存（完整映射量级 ~1000+）
            _CONCEPT_CACHE["ts"] = now
            _CONCEPT_CACHE["data"] = smap
            _CONCEPT_CACHE["size"] = ssz
            _cpt_disk_save(smap, ssz)
            return smap
    except Exception:
        pass
    # ── 网络失败或映射过小：磁盘缓存优先（概念成员一日内稳定，缓存仍准确）──
    disk, dsz = _cpt_disk_load()
    if disk:
        _CONCEPT_CACHE["ts"] = now
        _CONCEPT_CACHE["data"] = disk
        _CONCEPT_CACHE["size"] = dsz or {}
        return disk
    if smap:                     # 磁盘也没有，勉强用网络小映射
        _CONCEPT_CACHE["ts"] = now
        _CONCEPT_CACHE["data"] = smap
        _CONCEPT_CACHE["size"] = ssz
        return smap
    return None


def active_concept_sizes():
    """{概念名: 成分股总数}；映射未就绪时返回 {}（归属退化为列表序=活跃度序）。"""
    return _CONCEPT_CACHE.get("size") or {}


# ── DDE 决策系统 · 黄金坑板块层（《双龙会》① DDE决策系统）──
# 课件逻辑（逐条对应原页）：
#   DDE = 大单净量(钱·DDX) + 散户数量(人·DDY) + 大单金额(势·DDZ)，均衡指标；
#   DDX = 大单净买入股数 ÷ 流通盘；数字越大主力买入比例越高，负数=主力在卖出；
#   散户跑得越多，主力吸筹越爽，后面越容易涨；DDX红+DDY红=散户跑得快主力笑得欢；
#   三D全红重仓干，三D全绿直接闪；黄金坑板块=3D模型找主力入场、散户离场的方向；
#   坑沿以板块指数站稳BBI(成本线)为准——双龙会第二龙（DDE+BBI）。
# 东财界面口径的板块级代理（量级已按课件反推对齐：煤炭DDX0.115≈主力净额/流通市值×1000）：
#   DDX = 主力净额 / 流通市值 × 1000     （课件 DDX=大单净买入股数/流通盘）
#   DDY = -小单净额 / 流通市值 × 1000    （散户离场强度：小单净流出为正）
#   DDZ = 主力净额 / 成交额 × 100        （=东财"主力净占比"，大单强度/势）
_EM_HOSTS = ["82.push2.eastmoney.com", "28.push2.eastmoney.com", "12.push2.eastmoney.com",
             "36.push2.eastmoney.com", "7.push2.eastmoney.com",
             "15.push2.eastmoney.com", "107.push2.eastmoney.com",
             "20.push2.eastmoney.com", "push2delay.eastmoney.com"]
_EM_MEM_HOSTS = ["push2.eastmoney.com", "82.push2.eastmoney.com", "28.push2.eastmoney.com",
                 "12.push2.eastmoney.com", "36.push2.eastmoney.com", "7.push2.eastmoney.com",
                 "15.push2.eastmoney.com", "107.push2.eastmoney.com",
                 "20.push2.eastmoney.com", "push2delay.eastmoney.com"]
_EMHIS_HOSTS = ["92.push2his.eastmoney.com", "22.push2his.eastmoney.com",
                "36.push2his.eastmoney.com",
                "push2his.eastmoney.com", "push2delay.eastmoney.com",
                # kline 在 push2 家族同样提供服务，WAF 间歇封堵时作冗余
                # （2026-10-22 实测：push2 对 kline 请求返回 data 非空但
                #  klines 为 []，空数据不算成功，故排最后且需 expect 校验）
                "82.push2.eastmoney.com", "28.push2.eastmoney.com",
                "12.push2.eastmoney.com"]
# 请求节流：东财 WAF 对突发批量封禁、慢速单请求放行（服务器 IP 实测规律）
_EM_THROTTLE = 0.35
_EM_LAST_OK = None   # 最近一次成功的 host，_em_rot 优先重试
# 全局封锁记忆：单次全 host 失败 → 封锁 45s（WAF 封禁是全封，
# 挂起连接只等 3s，避免 analyze 被拖到 nginx 90s 超时出 504）
_EM_BLOCK = {"fails": 0, "until": 0.0}
# 成分股通道独立封锁（2026-10-23）：东财对服务器 IP 变成连接级概率丢包
# （同 URL 连续 6 次仅 1 次成功，间隔 3s/6s 无效 → 不是速率节流）。
# 原实现走全局 _em_rot，一次失败即全局封锁 45s → 连带掐断板块 fflow/kline，
# 整个黄金坑卡空掉。改为成分股通道单独计数、单独封锁，绝不牵连全局。
_GMEM_BLOCK = {"fails": 0, "until": 0.0}
# 概念池里的统计型/风格型板块（QFII重仓、小盘成长、沪深300…）不是真实题材，剔除
_DE_BAD = re.compile(
    r"QFII|重仓|沪深|中证|上证|深证|大盘|小盘|微盘|白马|核心资产|茅|宁组合|"
    r"融资融券|转融券|注册制|破净|百元股|低价|高价|ST|退市|B股|股通|举牌|"
    r"回购|增持|减持|送转|申购|业绩|预盈|预亏|预增|预减|重组|可转债|壳资源|"
    r"次新|昨日|含一字|打二板|连板|涨停|首板|龙虎|热股|人气|多板|活跃|强势|"
    r"热门|榜单|成交|换手|振幅|量比|涨幅|跌幅|表现|题材股|新高|新低|反转")


def _em_rot(path, params, hosts, max_tries=4, expect=None):
    """东财接口多镜像轮换：任一镜像返回带 data 的有效 JSON 即成功。
    防 WAF 四招：① 优先重试最近成功的 host（无效连接本身消耗封禁忍耐度）；
    ② 每次请求前节流 _EM_THROTTLE 秒（实测慢速单请求放行、突发批量封禁）；
    ③ 单次最多试 max_tries 个 host——WAF 封禁是全封，82 优先失败后
       再试 3 个足够，避免一轮 30 次调用×9 host=270 连接的自我 DDoS；
    ④ timeout=3s + 全局封锁记忆——WAF 挂起时连接只等 3 秒，连续 2 次
       全 host 失败即封锁 60 秒，期间所有请求秒返回 None（analyze 不再 504）。
    ⑤ expect 数据有效性判定：push2 域对 kline/fflow 请求返回 data 非空但
       klines 为 []（2026-10-22 实测），空数据必须判失败继续换 host，
       否则冷缓存时板块会被静默跳过、黄金坑层一空榜。"""
    global _EM_LAST_OK
    if time.time() < _EM_BLOCK["until"]:
        return None
    order = list(hosts)
    if _EM_LAST_OK in order:            # 最近成功的 host 排到最前
        order.remove(_EM_LAST_OK)
        order.insert(0, _EM_LAST_OK)
    tried = 0
    for h in order:
        if tried >= max_tries:
            break
        tried += 1
        try:
            time.sleep(_EM_THROTTLE)
            r = S.get("http://%s%s" % (h, path), params=params, timeout=3)
            if r.status_code == 200:
                j = r.json()
                if isinstance(j, dict) and j.get("data") is not None:
                    if expect is not None and not expect(j):
                        continue          # 数据为空不算成功，换下一个 host
                    _EM_LAST_OK = h
                    _EM_BLOCK["fails"] = 0
                    return j
        except Exception:
            pass
    _EM_BLOCK["fails"] += 1
    if _EM_BLOCK["fails"] >= 3:
        # 连续 3 次失败才封锁（2026-10-23 修正，原为 >=1，防概率丢包误杀）
        _EM_BLOCK["fails"] = 0
        _EM_BLOCK["until"] = time.time() + 45
    return None


_POOL_MEM = {}
_POOL_TS = {}          # t -> 池子快照时间戳（磁盘兜底时为落盘时间，用于前端显示"截至HH:MM"）
_POOL_DATE = {}        # t -> 池子快照所属日期（跨日兜底时标注数据是哪天的）
_POOL_FILE = os.environ.get("POOL_CACHE_FILE", "/data/qingxu/pool_cache.json")

# ── 东财板块层级判定（2026-10-23，对齐东财 App「三级行业」榜）──
# 学员在东财 App「资金流向-行业板块 → 三级行业」看到的榜，口径是：
#   行业板块全集（fs=m:90+t:2）按【今日净流入】降序，且只显示三级行业。
# 之前我们把一级/二级/三级混在一起当候选池，导致榜上出现「个护用品/白酒Ⅱ」
# 这类东财 App 三级行业榜里根本没有的方向，学员对不上号。
# 判定规则（用东财 App 实测 11 个三级行业 + 8 个反例标定，命中 11/11、反例全排除）：
#   ① 名称以罗马数字结尾 → 就是那个层级：Ⅲ=三级、Ⅱ=二级、Ⅰ=一级
#   ② 无罗马数字 → 按代码区段：BK11xx~BK16xx = 三级行业（东财叶子行业）
#      BK0xxx / BK10xx = 东财一级行业（食品饮料 BK0438 / 一般零售 BK0482 /
#      工程机械 BK0739 / 美容护理 BK1035），一级行业不入三级行业候选池
_ROMAN3 = re.compile(r"[ⅠⅡⅢ]$")
# 申万一级行业名称白名单（2026-10-23 补充）：这些是一级行业，永不进入"三级行业"榜。
# 代码区段法会误判——实测【电子】【计算机】在东财 t:2 池里代码 ≥1100，
# 被判成三级行业混进榜（用户截图里"电子 +66.52亿"排在第1），但申万一级里
# 电子=801080、计算机=801750，本就不该出现在三级行业榜 → 名称白名单兜底。
_EM_L1_NAMES = {
    "电子", "计算机", "通信", "传媒", "国防军工", "机械设备", "电力设备", "汽车",
    "有色金属", "钢铁", "基础化工", "煤炭", "石油石化", "建筑材料", "建筑装饰",
    "家用电器", "食品饮料", "纺织服饰", "轻工制造", "医药生物", "公用事业",
    "交通运输", "房地产", "商贸零售", "社会服务", "银行", "非银金融", "农林牧渔",
    "美容护理", "环保", "综合",
}


def board_level(name, code):
    """东财板块层级 → '三级' / '二级' / '一级'（无法判定时返回 None）"""
    nm = (name or "").strip()
    if nm in _EM_L1_NAMES:            # 一级行业名称白名单优先（最可靠）
        return "一级"
    if _ROMAN3.search(nm):
        if nm.endswith("Ⅲ"):
            return "三级"
        if nm.endswith("Ⅱ"):
            return "二级"
        return "一级"
    m = re.match(r"^BK(\d{4})$", code or "")
    if not m:
        return None
    n = int(m.group(1))
    if n >= 1100:
        return "三级"
    return "一级"


def is_l3(name, code):
    """是否东财「三级行业」（东财 App 三级行业榜口径）"""
    return board_level(name, code) == "三级"


def board_pool(t, l3_only=True):
    """东财板块资金流榜：t=2 行业 / t=3 概念，按主力净额降序。
    → [{code,name,chg,main(元),main_pct,circ_yi(亿)}]
    内存缓存60s + 当日磁盘缓存10min：WAF 全封时用上轮候选池，不空榜。

    2026-10-23 修正两处（对齐东财 App「三级行业」榜）：
    ① l3_only=True 时只保留东财【三级行业】（board_level 判定）——
       之前一级/二级/三级混在一起，榜上出现东财 App 里根本没有的方向。
    ② 磁盘缓存兜底从 10min 缩到 5min 且【不再用于"最新"判断】：
       之前池子冻结在 10:57（服务器被封时的最后成功快照），
       午后盘面大变（科技股集体反攻）却仍用上午的榜 → 与东财 App 严重不符。
       现在磁盘兜底照旧兜底（防空榜），但会在输出里带 pool_ts，
       前端据此提示"数据截至HH:MM"，不假装是实时。
    """
    now = time.time()
    m = _POOL_MEM.get(t)
    if m and now - m[0] < 60:
        return m[1]
    j = _em_rot("/api/qt/clist/get",
                {"pn": 1, "pz": 120, "po": 1, "np": 1, "fltt": 2, "invt": 2,
                 "fid": "f62", "fs": "m:90+t:%d" % t,
                 "fields": "f12,f14,f3,f62,f84,f184,f20,f21"}, _EM_HOSTS)
    rows = ((j or {}).get("data") or {}).get("diff") or []
    if not rows:
        # 富字段（f84 小单净额）被东财整请求丢弃时，退回基础字段
        j = _em_rot("/api/qt/clist/get",
                    {"pn": 1, "pz": 120, "po": 1, "np": 1, "fltt": 2, "invt": 2,
                     "fid": "f62", "fs": "m:90+t:%d" % t,
                     "fields": "f12,f14,f3,f62,f184,f20,f21"}, _EM_HOSTS, max_tries=2)
        rows = ((j or {}).get("data") or {}).get("diff") or []
    out = []
    for r in rows:
        try:
            code = r["f12"]
            name = r.get("f14") or ""
            if l3_only and t == 2 and not is_l3(name, code):
                continue
            out.append({"code": code, "name": name,
                        "chg": float(r.get("f3") or 0),
                        "main": float(r.get("f62") or 0),
                        "main_pct": float(r.get("f184") or 0),
                        "small": (float(r["f84"]) if r.get("f84") is not None else None),
                        "circ_yi": float(r.get("f21") or 0) / 1e8})
        except Exception:
            continue
    if out:
        _POOL_MEM[t] = (now, out)
        _POOL_TS[t] = now
        _POOL_DATE[t] = datetime.date.today().strftime("%Y%m%d")
        try:
            today = datetime.date.today().strftime("%Y%m%d")
            old = {}
            if os.path.exists(_POOL_FILE):
                old = json.load(open(_POOL_FILE, encoding="utf-8"))
            if old.get("date") == today:
                old.setdefault("data", {})[str(t)] = out
            else:
                old = {"date": today, "data": {str(t): out}}
            old["ts"] = now
            os.makedirs(os.path.dirname(_POOL_FILE), exist_ok=True)
            tmp = _POOL_FILE + ".tmp"
            json.dump(old, open(tmp, "w", encoding="utf-8"), ensure_ascii=False)
            os.replace(tmp, _POOL_FILE)
        except Exception:
            pass
        return out
    # 网络失败：磁盘缓存兜底（不限时长、不限当日——WAF 全封或跨日/周末时
    # 旧候选池总比空榜好；盘中变化由 his/members 的当日缓存部分补偿）
    # 2026-10-25 修正：原来只认"当日"，跨日（周末/节假日）直接池空 → 整卡不显示。
    # 现在放宽到最近一次有效快照，并带 pool_date 供前端标注数据日期。
    try:
        if os.path.exists(_POOL_FILE):
            j2 = json.load(open(_POOL_FILE, encoding="utf-8"))
            cached = (j2.get("data") or {}).get(str(t)) or []
            # 兜底缓存同样只保留三级行业（旧缓存混了一级行业）
            if l3_only and t == 2:
                cached = [x for x in cached if is_l3(x.get("name"), x.get("code"))]
            if cached:
                _POOL_MEM[t] = (now, cached)
                _POOL_TS[t] = j2.get("ts") or 0
                _POOL_DATE[t] = j2.get("date") or ""
                return cached
    except Exception:
        pass
    return out


def board_fflow(code, lmt=10):
    """板块近lmt日资金流 → [(date, 主力, 小单, 中单, 大单)]（元）
    内存缓存→当日磁盘缓存→网络；网络成功回写缓存（his 域被 WAF
    间歇封禁时的兜底，板块资金流一日内稳定）。

    2026-10-23 修正：返回带【是否含今日】的标记 ——
    盘中 fflow 日K 的最后一条常常是【昨天】，"当日钱"绝不能拿它当今天。
    调用方据此决定：当日口径用东财板块池实时值（f62/f84），
    5日/10日汇总仍可用 fflow（近5日本就含历史日，不受影响）。"""
    now = time.time()
    c = _FFLOW_CACHE.get(code)
    if c and now - c[0] < 300:
        return c[1]
    disk = _his_disk_load(code)
    if disk and disk.get("fflow"):
        rows = [tuple(x) for x in disk["fflow"]]
        if rows:
            _FFLOW_CACHE[code] = (now, rows)
            return rows
    if time.time() < _EM_BLOCK["until"]:
        return []
    j = _his_get("/api/qt/stock/fflow/daykline/get",
                 {"secid": "90." + code, "fields1": "f1,f2,f3,f7",
                  "fields2": "f51,f52,f53,f54,f55", "lmt": lmt},
                 expect=lambda j: bool((((j or {}).get("data") or {}).get("klines"))))
    kl = (((j or {}).get("data") or {}).get("klines")) or []
    out = []
    for line in kl:
        p = line.split(",")
        if len(p) >= 5:
            out.append((p[0], float(p[1]), float(p[2]), float(p[3]), float(p[4])))
    if out:
        _FFLOW_CACHE[code] = (now, out)
        _his_disk_save(code, fflow=[list(x) for x in out])
    return out


def board_kline(code, days=45):
    """板块指数日K（近days自然日）→ [{d,o,c,h,l,v,amt}]
    内存缓存→当日磁盘缓存→网络；网络成功回写缓存。"""
    now = time.time()
    c = _KLINE_CACHE.get(code)
    if c and now - c[0] < 300:
        return c[1]
    disk = _his_disk_load(code)
    if disk and disk.get("kline"):
        _KLINE_CACHE[code] = (now, disk["kline"])
        return disk["kline"]
    if time.time() < _EM_BLOCK["until"]:
        return []
    j = _his_get("/api/qt/stock/kline/get",
                 {"secid": "90." + code, "klt": 101, "fqt": 1,
                  "beg": (datetime.date.today() -
                          datetime.timedelta(days=days + 20)).strftime("%Y%m%d"),
                  "end": "20500101",
                  "fields1": "f1,f2,f3,f4,f5,f6",
                  "fields2": "f51,f52,f53,f54,f55,f56,f57"},
                 expect=lambda j: bool((((j or {}).get("data") or {}).get("klines"))))
    kl = (((j or {}).get("data") or {}).get("klines")) or []
    out = []
    for line in kl:
        p = line.split(",")
        if len(p) >= 7:
            out.append({"d": p[0], "o": float(p[1]), "c": float(p[2]),
                        "h": float(p[3]), "l": float(p[4]),
                        "v": float(p[5]), "amt": float(p[6])})
    if out:
        _KLINE_CACHE[code] = (now, out)
        _his_disk_save(code, kline=out)
    return out


_SKKL_CACHE = {}


def stock_kline(sc, days=45):
    """个股日K（近days自然日）。sc 形如 '0.002249'（市场.代码）。
    个股BBI趋势线数据源：内存(当日) → 当日磁盘（键 's'+secid，复用 his 缓存文件）→ 网络。
    一股一天只发一次网络请求，当日复用零请求。"""
    now = time.time()
    c = _SKKL_CACHE.get(sc)
    if c and now - c[0] < 300:
        return c[1]
    disk = _his_disk_load("s" + sc)
    if disk and disk.get("kline"):
        _SKKL_CACHE[sc] = (now, disk["kline"])
        return disk["kline"]
    if time.time() < _EM_BLOCK["until"]:
        return []
    j = _his_get("/api/qt/stock/kline/get",
                 {"secid": sc, "klt": 101, "fqt": 1,
                  "beg": (datetime.date.today() -
                          datetime.timedelta(days=days + 20)).strftime("%Y%m%d"),
                  "end": "20500101",
                  "fields1": "f1,f2,f3,f4,f5,f6",
                  "fields2": "f51,f52,f53,f54,f55,f56,f57"},
                 expect=lambda j: bool((((j or {}).get("data") or {}).get("klines"))))
    kl = (((j or {}).get("data") or {}).get("klines")) or []
    out = []
    for line in kl:
        p = line.split(",")
        if len(p) >= 7:
            out.append({"d": p[0], "o": float(p[1]), "c": float(p[2]),
                        "h": float(p[3]), "l": float(p[4]),
                        "v": float(p[5]), "amt": float(p[6])})
    if out:
        _SKKL_CACHE[sc] = (now, out)
        _his_disk_save("s" + sc, kline=out)
    return out


def stock_trend(sc):
    """个股BBI趋势判定（学员逻辑）：收盘站上BBI（在线上）且 BBI 拐头向上 = 趋势到了。
    2026-10-23 用户补充第三维：资金放量（登康口腔=拐头向上且资金放大）。
    2026-10-26 用户口径「黄金坑个股」四条件中的两条，从同一份K线算，零新增请求：
      ① 坑：近35日高点回撤 ≥12%（dd/pit）——前期回调跌出坑，现在资金进场
      ② 线的新鲜度：站上BBI且拐头 ≤5个交易日（fresh_days/fresh）——"慢慢站上"
         超过5日说明已拉升一段，不再是"刚站上"，慎追
    数据不足返回 None（不造假，前端显示"—"）。"""
    kl = stock_kline(sc)
    if not kl or len(kl) < 25:
        return None
    bt, by = _bbi(kl), _bbi(kl[:-1])
    if not bt or not by:
        return None
    above = kl[-1]["c"] > bt
    turn = bt > by
    # 量能放大：当日成交额 ≥ 前5日均额 × 1.2
    amt5 = [r["amt"] for r in kl[-6:-1]]
    avg5 = (sum(amt5) / len(amt5)) if amt5 else 0.0
    vol = bool(avg5 > 0 and kl[-1]["amt"] >= avg5 * 1.2)
    # ── ① 坑：近35日高点回撤（用户口径 ≥12%）──
    # 高点取35日窗口内的最高价（h），回撤=(高点-今收)/高点——"跌出坑"的深度
    win = kl[-35:]
    hi = max(r["h"] for r in win)
    dd = round((hi - kl[-1]["c"]) / hi * 100, 1) if hi > 0 else None
    pit = bool(dd is not None and dd >= 12)
    # ── ② 新鲜度：站上BBI且拐头持续 ≤5个交易日 ──
    # 逐日回算"站上BBI且BBI拐头"，数到今天的连续满足天数（今天满足才算）
    fresh_days = 0
    if above and turn:
        fresh_days = 1
        n = len(kl)
        # back=2 起：i=n-2 是倒数第二根（今天已在上面数过，不能重复计）
        for back in range(2, 9):          # 最多回数7天，合计>5一律算"不新鲜"
            i = n - back
            if i < 26:                    # BBI(24) 至少需要24+根，留余量
                break
            seg = kl[:i + 1]
            b_i, b_prev = _bbi(seg), _bbi(seg[:-1])
            if not b_i or not b_prev:
                break
            if kl[i]["c"] > b_i and b_i > b_prev:
                fresh_days += 1
            else:
                break
    fresh = bool(above and turn and 1 <= fresh_days <= 5)
    return {"above": above, "turn": turn, "ready": above and turn,
            "vol": vol,
            "vol_ratio": (round(kl[-1]["amt"] / avg5, 2) if avg5 > 0 else None),
            "dd": dd, "pit": pit,
            "fresh_days": fresh_days, "fresh": fresh}


# ── his 数据磁盘缓存：WAF 封禁 push2his 时的兜底 ──
_HIS_FILE = os.environ.get("HIS_CACHE_FILE", "/data/qingxu/his_cache.json")
# loaded: 是否已从磁盘装载过（跨日兜底后 date≠today，用 loaded 防止每次重读文件）
_HIS_DISK = {"ts": 0.0, "date": "", "loaded": False, "data": {}}
_FFLOW_CACHE = {}
_KLINE_CACHE = {}
def _his_get(path, params, expect=None):
    """his 域请求包装：max_tries=5，失败计入全局封锁（_EM_BLOCK）。
    expect 用于校验 klines 非空（push2 域空 klines 不算成功）。"""
    return _em_rot(path, params, _EMHIS_HOSTS, max_tries=5, expect=expect)


def _his_disk_load(code):
    """读 his 缓存中某板块的数据；损坏返回 None。
    2026-10-25 修正：原来只认【当日】，跨日（周末/节假日/WAF 持续封禁）
    直接返回 None → kline 空 → 黄金坑整卡不显示（周日实测：池子有 72 条
    兜底候选，但 kline 全空 → items 空 → goldpit_boards 返回 None）。
    现在放宽到【最近一次有效快照】：数据自带日期（fflow 行首日期 /
    kline 的 d 字段），调用方据此在前端标注"截至 MM-DD"，不假装是实时。"""
    try:
        if not _HIS_DISK["loaded"]:
            if os.path.exists(_HIS_FILE):
                j = json.load(open(_HIS_FILE, encoding="utf-8"))
                _HIS_DISK["date"] = j.get("date", "")
                _HIS_DISK["ts"] = j.get("ts", 0)
                _HIS_DISK["data"] = j.get("data") or {}
            _HIS_DISK["loaded"] = True
        return _HIS_DISK["data"].get(code)
    except Exception:
        return None


def _his_disk_save(code, fflow=None, kline=None):
    """合并写 his 缓存（每板块一条；失败静默）。
    2026-10-25 修正：跨日不再清空 _HIS_DISK["data"]——可能是刚被
    _his_disk_load 装载的旧快照（兜底用），一保存就抹掉会自打脸；
    落盘前与磁盘旧文件合并，防止只写新 code 丢掉其他 code 的旧快照。"""
    try:
        today = datetime.date.today().strftime("%Y%m%d")
        if _HIS_DISK["date"] != today:
            _HIS_DISK["date"] = today
        ent = _HIS_DISK["data"].setdefault(code, {})
        if fflow:
            ent["fflow"] = fflow
        if kline:
            ent["kline"] = kline
        _HIS_DISK["ts"] = time.time()
        os.makedirs(os.path.dirname(_HIS_FILE), exist_ok=True)
        tmp = _HIS_FILE + ".tmp"
        merged = _HIS_DISK["data"]
        try:
            if os.path.exists(_HIS_FILE):
                old = json.load(open(_HIS_FILE, encoding="utf-8"))
                if old.get("data"):
                    merged = dict(old.get("data") or {})
                    merged.update(_HIS_DISK["data"])
        except Exception:
            pass
        json.dump({"date": today, "ts": _HIS_DISK["ts"], "data": merged},
                  open(tmp, "w", encoding="utf-8"), ensure_ascii=False)
        os.replace(tmp, _HIS_FILE)
    except Exception:
        pass


def board_members_dde(code, pz=200):
    """板块成分股 DDE 批量快照（课件 p107：成分股数值+颜色筛选）。
    一次请求拿全部成分股的 主力净额(f62)/小单净额(f84)/主力净占比(f184)/流通市值(f21)，
    按板块层同口径算个股三D（口径一致才能两层对照）：
      DDX = 主力净额 / 流通市值 × 1000   （主力=f66超大单+f72大单，已验算守恒）
      DDY = -小单净额 / 流通市值 × 1000  （散户离场强度）
      DDZ = 主力净占比 f184              （=主力净额/成交额×100）
    → {"n":实收成分股数, "total":板块成分总数, "red_n":三D全红数,
       "red_ratio":红股占比, "red_top":按DDX降序的前3红股, "sample":是否截断}

    2026-10-23 实测：东财对服务器 IP 变成「连接级概率丢包」——同一 URL 连续 6 次只有
    1 次成功（间隔 3s/6s 均无效，��是速率节流而是随机丢弃）。原实现走 _em_rot 连打
    4 个镜像，且任何一次失败就触发全局 45s 封锁 → 贰层永远拿不到，还连带掐断
    板块 fflow/kline（整个黄金坑卡空掉）。改为：
      ① 单 host 单发（一次连接只试一个镜像，避免瞬时并发被丢）
      ② 每个 host 最多重试 2 次、共 6 个镜像，整体走独立计数
      ③ 失败只锁"成分股通道"（_GMEM_BLOCK），不动全局 _EM_BLOCK
    成功率 1/6 时，6 镜像×2 次≈97% 命中；学员浏览器直连另有兜底。"""
    p = {"pn": 1, "pz": pz, "po": 1, "np": 1, "fltt": 2, "invt": 2,
         "fid": "f62", "fs": "b:" + code,
         "fields": "f12,f14,f13,f3,f62,f84,f164,f168,f174,f178,f184,f21"}
    p_base = {"pn": 1, "pz": pz, "po": 1, "np": 1, "fltt": 2, "invt": 2,
              "fid": "f62", "fs": "b:" + code,
              "fields": "f12,f14,f13,f3,f62,f84,f164,f174,f184,f21"}
    rows = None
    total = 0
    # 2026-10-26 二筛三维计分需要个股 5日/10日 主力+小单净额（f164/f168/f174/f178）。
    # 东财对无效字段会整请求丢弃——f168/f178 若被判无效则全部失败，此时回退
    # 半富字段（保留已实测有效的 f164/f174，DDX 三线分仍可算）重跑一遍；
    # 再失败才退纯当日。缺什么降什么，score 只算可得项，不崩不造假。
    for fields_set in (p, p_base):
        # 换字段集时清通道锁：全富失败多半是字段被判无效（请求级），不是 IP 封锁（连接级），
        # 不清锁会让回退阶段 8 次尝试全部被 until 拦截 → 回退形同虚设
        _GMEM_BLOCK["fails"] = 0
        _GMEM_BLOCK["until"] = 0.0
        for h in _EM_MEM_HOSTS[:4]:          # 只打 4 个镜像 ×2 次（8 连接上限）
            for _try in range(2):
                if time.time() < _GMEM_BLOCK["until"]:
                    break
                try:
                    time.sleep(_EM_THROTTLE)
                    r = S.get("http://%s/api/qt/clist/get" % h, params=fields_set, timeout=4)
                    if r.status_code == 200:
                        j = r.json()
                        d = (j or {}).get("data") or {}
                        rs = d.get("diff") or []
                        if rs:                      # diff 非空才算成功
                            rows = rs
                            total = int(d.get("total") or len(rs))
                            _GMEM_BLOCK["fails"] = 0
                            _GMEM_BLOCK["until"] = 0.0
                            break
                except Exception:
                    pass
            if rows:
                break
        if rows:
            break
    if not rows:
        _GMEM_BLOCK["fails"] += 1
        if _GMEM_BLOCK["fails"] >= 2:
            # 只锁成分股通道 60s，不牵连全局（板块 fflow/kline 仍需正常取数）
            _GMEM_BLOCK["fails"] = 0
            _GMEM_BLOCK["until"] = time.time() + 60
        return {"n": 0, "total": 0, "red_n": 0, "red_ratio": 0.0,
                "red_top": [], "red_all": [], "red_total": 0, "sample": False}
    items = []
    for r in rows:
        try:
            circ = float(r.get("f21") or 0)
            if circ <= 0:
                continue
            ddx = float(r.get("f62") or 0) / circ * 1000
            ddy = -float(r.get("f84") or 0) / circ * 1000
            ddz = float(r.get("f184") or 0)
            # 5日/10日 三D（富字段缺失时为 None，计分只算可得项）
            ddx5 = float(r["f164"]) / circ * 1000 if r.get("f164") is not None else None
            ddy5 = -float(r["f168"]) / circ * 1000 if r.get("f168") is not None else None
            ddx10 = float(r["f174"]) / circ * 1000 if r.get("f174") is not None else None
            ddy10 = -float(r["f178"]) / circ * 1000 if r.get("f178") is not None else None
            # 三维计分（用户 2026-10-26 拍板，替代"按DDZ排序"）：
            #   ① DDX 当日/5日/10日递增且全红（主力持续加码）+1
            #   ② DDY 当日/5日/10日递增且全红（散户持续离场）+1
            #   ③ DDY 当日 >0.191（课件阈值：离场明显）+1
            sc = 0
            if ddx > 0 and None not in (ddx5, ddx10) and ddx5 > ddx and ddx10 > ddx5:
                sc += 1
            if ddy > 0 and None not in (ddy5, ddy10) and ddy5 > ddy and ddy10 > ddy5:
                sc += 1
            if ddy > 0.191:
                sc += 1
            items.append({"name": r.get("f14") or "", "chg": float(r.get("f3") or 0),
                          "ddx": round(ddx, 3), "ddy": round(ddy, 3), "ddz": round(ddz, 2),
                          "ddx5": round(ddx5, 3) if ddx5 is not None else None,
                          "ddy5": round(ddy5, 3) if ddy5 is not None else None,
                          "ddx10": round(ddx10, 3) if ddx10 is not None else None,
                          "ddy10": round(ddy10, 3) if ddy10 is not None else None,
                          "score": sc,
                          "red": ddx > 0 and ddy > 0 and ddz > 0,
                          "mkt": str(r.get("f13") or "0") + "." + str(r.get("f12") or "")})
        except Exception:
            continue
    red = sorted([x for x in items if x["red"]], key=lambda x: (-x["ddx"]))
    n = len(items)
    return {"n": n, "total": total, "red_n": len(red),
            "red_ratio": round(len(red) / n, 3) if n else 0.0,
            "red_top": red[:3],
            "red_all": [{"name": x["name"], "chg": x["chg"], "ddx": x["ddx"],
                         "ddy": x["ddy"], "ddz": x["ddz"],
                         "ddx5": x["ddx5"], "ddy5": x["ddy5"],
                         "ddx10": x["ddx10"], "ddy10": x["ddy10"],
                         "score": x["score"], "mkt": x["mkt"]} for x in red[:30]],
            "red_total": len(red), "sample": total > n}


def _bbi(rows):
    """BBI = (MA3+MA6+MA12+MA24)/4 —— 课件成本线"""
    if len(rows) < 24:
        return None
    cs = [r["c"] for r in rows]
    return (sum(cs[-3:]) / 3 + sum(cs[-6:]) / 6 +
            sum(cs[-12:]) / 12 + sum(cs[-24:]) / 24) / 4


# 成分股快照缓存：盘中5分钟内有效，避免每个刷新周期重复拉
_GMEM_CACHE = {}


_GMEM_FILE = os.environ.get("MEMBERS_CACHE_FILE", "/data/qingxu/members_cache.json")


def goldpit_members(code):
    """带缓存的成分股 DDE 快照（异常返回 None）。
    取数顺序：内存(300s) → 网络 → 当日磁盘兜底（不限时长）。
    WAF 封 clist 可能持续数小时，盘中结构（哪些股三D红）相对稳定，
    旧快照比没有强；每条快照带 snap 时间戳，前端显示"截至HH:MM"。
    网络每 300s 重试一次，封禁解除后自动刷新。"""
    now = time.time()
    c = _GMEM_CACHE.get(code)
    if c and now - c[0] < 300:
        return c[1]
    today = datetime.date.today().strftime("%Y%m%d")
    # ── 网络优先（_em_rot 内部有全局封锁记忆，被封时秒返回 None）──
    d = None
    try:
        d = board_members_dde(code)
    except Exception:
        d = None
    if d and d.get("n"):
        d["snap"] = now
        _GMEM_CACHE[code] = (now, d)
        try:
            old = {}
            if os.path.exists(_GMEM_FILE):
                old = json.load(open(_GMEM_FILE, encoding="utf-8"))
            if old.get("date") != today:
                old = {"date": today, "data": {}}
            old.setdefault("data", {})[code] = d
            old["ts"] = now
            os.makedirs(os.path.dirname(_GMEM_FILE), exist_ok=True)
            tmp = _GMEM_FILE + ".tmp"
            json.dump(old, open(tmp, "w", encoding="utf-8"), ensure_ascii=False)
            os.replace(tmp, _GMEM_FILE)
        except Exception:
            pass
        return d
    # ── 网络失败：磁盘兜底 ──
    # 2026-10-25 修正：原来只认【当日】，周末/跨日时贰层全空 → 榜上永远
    # "候选待验"。现在放宽到最近一次快照，并把快照日期写进 snap_date，
    # 前端据此标注"快照 MM-DD"（不假装是实时）。
    try:
        if os.path.exists(_GMEM_FILE):
            j = json.load(open(_GMEM_FILE, encoding="utf-8"))
            ent = (j.get("data") or {}).get(code)
            if ent:
                ent = dict(ent)
                ent["snap_date"] = j.get("date") or ""
                if not ent.get("snap"):
                    ent["snap"] = j.get("ts") or 0
                _GMEM_CACHE[code] = (now, ent)
                return ent
    except Exception:
        pass
    return None


def _goldpit_why(it):
    mem = ""
    if it.get("red_n") is not None and it.get("m_n"):
        # 2026-10-26 精简：红股名单已在「贰层复验」行展示（强势红股带金标），
        # 结论里只留占比不重复名单——结论更短，一眼看到操作
        mem = "；成分股 %d/%d 三D全红（%d%%）%s" % (
            it["red_n"], it["m_n"], round(it["red_ratio"] * 100),
            "，前200只口径" if it.get("m_sample") else "")
    if it.get("stk_n") is None:
        stk = "个股趋势正在逐只核验中（每只都要拉日K，数据量较大，请稍候）"
    elif not it.get("stk_n"):
        stk = "强势红股（DDZ≥20）的日K还没取到，趋势待核"
    elif it.get("stk_pool") is not None:
        stk = "强势红股（三D全红且DDZ≥20）%d/%d 已站上个股BBI趋势线且拐头" % (it["stk_ready"], it["stk_n"])
    else:
        stk = "红股 %d/%d 已站上个股BBI趋势线且拐头" % (it["stk_ready"], it["stk_n"])
    bon = "；板块指数在BBI上方只是加分项" if it.get("above") else ""
    # 《DDX多日资金流速查表》：无论哪档结论，都先说清资金档位与对应操作
    pat = it.get("ddx_pat") or {}
    pat_txt = ""
    if pat:
        pat_txt = "【DDX档位 %s：%s → %s】" % (pat.get("text"), pat.get("mean"), pat.get("act"))
    # 《DDZ大资金博弈强弱参考》：势的强度分五档，一并说清
    dzp = it.get("ddz_pat") or {}
    ddz_txt = ""
    if dzp:
        ddz_txt = "【DDZ档位 %s：%s → %s】" % (dzp.get("text"), dzp.get("mean"), dzp.get("act"))
    # 《DDY散户行为参考》：说清散户在买还是在卖 + 三线趋势（看趋势不看单日）
    dyp = it.get("ddy_pat") or {}
    ddy_txt = ""
    if dyp:
        ddy_txt = "【DDY档位 %s：%s → %s】" % (dyp.get("text"), dyp.get("mean"), dyp.get("act"))
        if dyp.get("tri_text"):
            ddy_txt += "【" + dyp["tri_text"] + "】"
    # ── 个股层结论（2026-10-26 起判决主语=个股）──
    # 四条件：①坑=35日高点回撤≥12% ②钱=DDX>0 ③线=站上BBI拐头≤5日 ④人势=DDY>0且DDZ≥20
    pits = it.get("stk_pits") or []
    pit_txt = ""
    if pits:
        nm = "、".join("%s（坑%.1f%%·%d日新鲜·DDZ%.0f）" % (
            p["name"], p.get("dd") or 0.0, p.get("fresh_days") or 0, p.get("ddz") or 0)
            for p in pits[:3])
        more = " 等%d只" % it.get("stk_pit_n", 0) if it.get("stk_pit_n", 0) > 3 else ""
        pit_txt = "【个股层】%d只四条件全过：%s%s。" % (it.get("stk_pit_n") or len(pits), nm, more)
    elif it.get("m_n") and it.get("stk_n") is not None:
        # 贰层查完了但没个股凑齐——说清差在哪（不造假、不静默）
        seg = []
        if not it.get("stk_pool"):
            seg.append("红股里没有DDZ≥20的（大单没发力）")
        else:
            if it.get("stk_dd_fail"):
                seg.append("%d只站上BBI拐头但35日回撤不够12%%" % it["stk_dd_fail"])
            if it.get("stk_fresh_fail"):
                seg.append("%d只回撤够但站上BBI超5日（不新鲜）" % it["stk_fresh_fail"])
            if not it.get("stk_ready"):
                seg.append("强势红股还没站上BBI拐头")
        if not seg:
            seg.append("条件差一口气")
        pit_txt = "【个股层】贰层已核：强势红股%d只、%d只站上BBI拐头——%s，暂无个股凑齐四条件。" % (
            it.get("stk_n") or 0, it.get("stk_ready") or 0, "；".join(seg))
    if it["status"] == "黄金坑":
        if it.get("verify") == "ferment":
            base = "板块层差一口气，但坑内个股四条件全过，坑在发酵"
        else:
            base = "板块层三D全红，坑内个股四条件全过（坑·钱·线·人势），主力坑底吸筹"
        tail = ("；板块指数回踩BBI不破（方向加分项），沿坑内个股低吸" if it.get("retest")
                else "；等板块指数回踩BBI站稳（方向加分项）再低吸")
        return pat_txt + ddz_txt + ddy_txt + pit_txt + base + mem + tail
    if it["status"] == "候选坑":
        # 2026-10-23：一层全红但贰层未复验 → 只报候选，不下"黄金坑"结论
        return (pat_txt + ddz_txt + ddy_txt + "板块层三D全红（钱·人·势齐），但贰层成分股复验尚未完成，"
                "只能定为候选坑——等成分股翻红占比与个股四条件核完再定性" +
                ("" if it.get("m_n") else "（成分股与个股趋势正在拉取中，请稍候几秒）"))
    if it["status"] == "观察":
        if it.get("verify") == "fake":
            return (pat_txt + ddz_txt + ddy_txt + "板块层三D全红但成分股没跟上（仅%d%%翻红），"
                    "权重股拉动的假坑，只观察不动手" % round((it.get("red_ratio") or 0) * 100))
        if it.get("verify") == "waitstk":
            # 2026-10-26 精简：趋势明细已在【个股层】说清，这里只给操作
            return pat_txt + ddz_txt + ddy_txt + pit_txt + "方向成立（钱·人·势齐），等强势红股站上BBI拐头再动手%s%s" % (bon, mem)
        if it.get("verify") == "nopit":
            return (pat_txt + ddz_txt + ddy_txt + pit_txt +
                    "方向成立，但个股没凑齐四条件——先观察，等坑更深（回撤≥12%）、势更强（DDZ≥20）" + mem)
        # 未通过一层：直接按速查表给出操作口径
        if pat.get("key") == "grr":
            return (pat_txt + ddz_txt + ddy_txt + "中线趋势还在、只是短期调整（当日资金流出），"
                    "按速查表等回踩再看，不追也不砍%s%s" % (bon, mem))
        if pat.get("key") == "rrg":
            return (pat_txt + ddz_txt + ddy_txt + "短期在进但中线还没反转（10日仍绿），"
                    "只做短线、轻仓，别当中线持有%s%s" % (bon, mem))
        if pat.get("key") == "rgg":
            return (pat_txt + ddz_txt + ddy_txt + "当日进钱但5日/10日都没转红，一日游概率大，不追%s%s" % (bon, mem))
        miss = []
        # 字段缺失/键缺失（None）不当作流出，只在有值时判断（缺失≠利空）
        if it.get("ddx_d") is not None and it["ddx_d"] <= 0:
            miss.append("当日大单流出")
        if it.get("ddx_5") is not None and it["ddx_5"] <= 0:
            miss.append("5日大单流出")
        if it.get("ddx_10") is not None and it["ddx_10"] <= 0:
            miss.append("10日大单流出")
        if it.get("ddy") is not None and it["ddy"] <= 0:
            miss.append("散户还在进场")
        if it.get("ddz_d") is not None and it["ddz_d"] <= 0:
            miss.append("大单强度为负")
        if miss:
            return pat_txt + ddz_txt + ddy_txt + "三D未凑齐（%s），主力在进但前面有流出，只观察不动手" % "、".join(miss[:2]) + mem
        lack = it.get("known", 5)
        if lack < 5:
            return pat_txt + ddz_txt + ddy_txt + "三D已知 %d/5 项全红（其余字段暂缺待核），资金方向成立但证据不完整，先观察" % lack + mem
        # 三D已全红但个股趋势未到：缺的是个股站上BBI+拐头，不是资金
        return pat_txt + ddz_txt + ddy_txt + "三D已全红，但%s——个股趋势未到，等站上BBI趋势线并拐头再动手%s%s" % (stk, bon, mem)
    # 回避档：速查表已经给了明确操作口径
    if pat:
        head = pat_txt + ddz_txt + ddy_txt
    else:
        head = ""
    if it.get("red_n") is not None and it.get("m_n"):
        # 回避档也披露成分股占比：板块级在流出但成分股大面积翻红
        # =资金在板块内部轮动（权重→小票），不是板块级机会，仍回避
        return head + "按速查表「%s」操作：%s；成分股 %d/%d 三D全红（%d%%），只是权重股拖累的板块假象%s" % (
            pat.get("act", "回避"), pat.get("mean", "资金持续流出"),
            it["red_n"], it["m_n"], round((it.get("red_ratio") or 0) * 100),
            "，前200只口径" if it.get("m_sample") else "")
    return head + "按速查表「%s」操作：%s" % (pat.get("act", "回避"), pat.get("mean", "主力持续流出")) if pat else "三D全绿：大单持续流出、散户也在跑，没人做的方向，直接闪"


_GOLDPIT_CACHE = {"ts": 0.0, "data": None}
# 2026-11-09 拆分按需端点后加：同一时刻只放行 1 个线程真正拉东财数据，
# 其余线程等锁后复用结果，防止缓存过期瞬间并发击穿造成突发请求 → 限流
_GOLDPIT_LOCK = threading.Lock()

# ── 最后有效快照落盘兜底（2026-11-06）──
# 东财行情接口（push2his / board_kline）偶发故障时会把黄金坑整卡算成空榜（top 全空）。
# 仅当成功算出 top 板块时才落盘快照；接口故障（top 空 / 异常）时回退快照并标 stale。
GOLDPIT_SNAP_FILE = "/data/qingxu/goldpit_snapshot.json"
def _save_goldpit_snapshot(data):
    try:
        snap = dict(data)
        snap["_snap_ts"] = time.time()
        snap["_snap_date"] = datetime.date.today().strftime("%Y-%m-%d")
        with open(GOLDPIT_SNAP_FILE, "w", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False)
    except Exception:
        pass
def _load_goldpit_snapshot():
    try:
        with open(GOLDPIT_SNAP_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None
def _goldpit_fallback(now):
    """接口故障（top 空 / 异常）时回退到最后有效快照，标记 stale。"""
    snap = _load_goldpit_snapshot()
    if snap:
        snap = dict(snap)
        snap["stale"] = True
        snap["stale_from"] = snap.get("_snap_ts")
        snap["stale_reason"] = "行情接口暂未响应，展示最近一次有效数据，仅供参考"
        _GOLDPIT_CACHE["ts"] = now
        _GOLDPIT_CACHE["data"] = snap
        return snap
    return None


# 《DDX多日资金流速查表》五档标准（课件口径，用户 2026-10-23 提供原表）
# key = 当日/5日/10日 三色(r=红>0, g=绿<=0)；score 为该档的底分（0~40）
_DDX_PATTERNS = {
    "rrr": {"score": 40.0, "text": "红红红", "mean": "主力持续买入，趋势确认",
            "act": "重仓，拿趋势", "tone": "best"},
    "rrg": {"score": 26.0, "text": "红红绿", "mean": "短期行情，中线未反转",
            "act": "轻仓短线", "tone": "mid"},
    "rgg": {"score": 16.0, "text": "红绿绿", "mean": "一日游概率大",
            "act": "不追", "tone": "bad"},
    "grr": {"score": 30.0, "text": "绿红红", "mean": "短期调整，中线趋势还在",
            "act": "等回踩", "tone": "mid"},
    "ggg": {"score": 0.0, "text": "绿绿绿", "mean": "主力持续流出",
            "act": "回避", "tone": "worst"},
}
# 字段缺失（5日/10日拿不到）时的降级组合：只按当日定性，宁可保守
_DDX_FALLBACK = {
    "r": {"score": 22.0, "text": "红·待补", "mean": "当日主力买入，5日/10日待核",
          "act": "先观察，等中线数据", "tone": "mid"},
    "g": {"score": 8.0, "text": "绿·待补", "mean": "当日主力流出，5日/10日待核",
          "act": "不做", "tone": "bad"},
}


def _ddx_pattern(d1, d5, d10):
    """当日/5日/10日 DDX 三色组合 → 五档速查表（课件标准）。
    字段缺失时不猜，按"待补"档保守处理（不造假）。"""
    c1 = "r" if (d1 is not None and d1 > 0) else ("g" if d1 is not None else "?")
    c5 = "r" if (d5 is not None and d5 > 0) else ("g" if d5 is not None else "?")
    c10 = "r" if (d10 is not None and d10 > 0) else ("g" if d10 is not None else "?")
    key = c1 + c5 + c10
    if key in _DDX_PATTERNS:
        p = dict(_DDX_PATTERNS[key])
        p["key"] = key
        return p
    fb = _DDX_FALLBACK.get(c1, {"score": 10.0, "text": "待核", "mean": "当日数据待核",
                                "act": "不做", "tone": "bad"})
    p = dict(fb)
    p["key"] = key
    p["text"] = fb["text"] + "（%s%s）" % (c5 if c5 != "?" else "?", c10 if c10 != "?" else "?")
    return p


# 《DDZ大资金博弈强弱参考》五档（课件标准，用户 2026-10-23 提供原表）
# DDZ = 主力净占比（%），越大说明大单控场越强
#   >50      大单控场，主力主动买入占比超60%  → 重点关注，短线爆发力强
#   20~50    大单博弈激烈，主力有动作          → 可关注，结合DDX/DDY验证
#   10~20    力度一般，逆转大势劲头不足        → 谨慎介入，别重仓
#   0~10     小打小闹，大单参与度低            → 多为散户行情，观望
#   <-10     大单出逃明显，主力在卖            → 回避或减仓
# score 为该档底分（0~18，按"操作力度"分级）
_DDZ_PATTERNS = [
    (50.0, 1, {"score": 18.0, "text": ">50", "mean": "大单控场，主力主动买入占比超60%",
               "act": "重点关注，短线爆发力强", "tone": "best"}),
    (20.0, 1, {"score": 13.0, "text": "20~50", "mean": "大单博弈激烈，主力有动作",
               "act": "可关注，结合DDX/DDY验证", "tone": "best"}),
    (10.0, 1, {"score": 8.0, "text": "10~20", "mean": "力度一般，逆转大势劲头不足",
               "act": "谨慎介入，别重仓", "tone": "mid"}),
    (0.0, 1, {"score": 3.0, "text": "0~10", "mean": "小打小闹，大单参与度低",
              "act": "多为散户行情，观望", "tone": "mid"}),
    (-10.0, 1, {"score": 0.0, "text": "<-10", "mean": "大单出逃明显，主力在卖",
                "act": "回避或减仓", "tone": "worst"}),
]


def _ddz_pattern(dz):
    """DDZ（主力净占比%）→ 五档速查表（课件标准）。字段缺失不猜，标"待核"。"""
    if dz is None:
        return {"key": "na", "score": 5.0, "text": "待核", "mean": "主力净占比待核",
                "act": "先观察", "tone": "mid"}
    v = float(dz)
    if v > 50:
        p = dict(_DDZ_PATTERNS[0][2]); p["key"] = "gt50"; return p
    if v >= 20:
        p = dict(_DDZ_PATTERNS[1][2]); p["key"] = "20_50"; return p
    if v >= 10:
        p = dict(_DDZ_PATTERNS[2][2]); p["key"] = "10_20"; return p
    if v >= 0:
        p = dict(_DDZ_PATTERNS[3][2]); p["key"] = "0_10"; return p
    # -10 ~ 0 之间归入"散户行情"档；< -10 为大单出逃
    if v >= -10:
        p = dict(_DDZ_PATTERNS[3][2]); p["key"] = "0_10"; p["text"] = "-10~0"; return p
    p = dict(_DDZ_PATTERNS[4][2]); p["key"] = "lt-10"; return p


# 《DDY 散户行为参考》（课件口径，用户 2026-10-23 提供；经验绝对值仅供参考，不卡死）
#   DDY > 0.191  散户离场比例较明显，值得关注（加分项）
#   DDY < 0      散户在接盘，警惕（减分项）
#   真正的用法是"看趋势不看单日"：连续红柱、三线向上，才是主力真在收筹码
#   ① DDY正值且数值大 → 散户在卖在离场，筹码从散户流向主力，主力悄悄吸筹（好事）
#   ② DDY负值且数值小 → 散户在买在进场，筹码从主力流向散户，主力可能在派发（危险）
#   ③ DDY三线持续向上 → 筹码持续向少数人集中，主力在收集，中长线看涨，回调是买点
#   ④ 股价涨但DDY三线向下 → 游资短线+散户行情，没有主力真收集，别追高
_DDY_TH = 0.191          # 散户离场明显的经验阈值（仅供参考，不卡死）
_DDY_PATTERNS = {
    "out": {"score": 12.0, "text": "离场明显", "mean": "散户离场比例较明显，筹码从散户流向主力",
            "act": "值得关注，主力悄悄吸筹", "tone": "best"},
    "out_mid": {"score": 7.0, "text": "小幅离场", "mean": "散户小幅离场，方向偏主力",
                "act": "可关注", "tone": "mid"},
    "flat": {"score": 4.0, "text": "基本持平", "mean": "散户进出基本持平，方向不明",
             "act": "看其它条件", "tone": "mid"},
    "in": {"score": 0.0, "text": "散户接盘", "mean": "散户在接盘，筹码从主力流向散户",
           "act": "警惕，主力可能在派发", "tone": "worst"},
}


def _ddy_pattern(ddy, ddy5=None, ddy10=None, chg=None):
    """DDY（散户离场强度）档位 + 三线趋势（与引擎/前端同口径）。

    返回 {key,score,text,mean,act,tone, tri(三线状态), tri_text}
    tri 取值：
      "up"    三线持续向上（ddy > ddy5 > ddy10 且 ddy>0）→ 主力真在收筹码，中长线看涨
      "down"  三线向下（ddy < ddy5）→ 股价涨但没主力真收集，别追高
      "flat"  其余/数据不足
    """
    if ddy is None:
        p = {"key": "na", "score": 4.0, "text": "待核", "mean": "散户行为待核",
             "act": "先观察", "tone": "mid"}
    elif ddy < 0:
        p = dict(_DDY_PATTERNS["in"])
    elif ddy > _DDY_TH:
        p = dict(_DDY_PATTERNS["out"])
    elif ddy > 0:
        p = dict(_DDY_PATTERNS["out_mid"])
    else:
        p = dict(_DDY_PATTERNS["flat"])
    p["key"] = p["text"]
    # 三线趋势（"看趋势不看单日"）
    tri = "flat"
    if ddy is not None and ddy5 is not None and ddy10 is not None:
        if ddy > 0 and ddy > ddy5 > ddy10:
            tri = "up"
        elif ddy < ddy5:
            tri = "down"
    p["tri"] = tri
    if tri == "up":
        p["tri_text"] = "三线持续向上，筹码持续向少数人集中，主力在收集（中长线看涨，回调是买点）"
    elif tri == "down":
        p["tri_text"] = "三线向下，股价涨但没有主力真收集（游资短线+散户行情），没持续性，别追高"
    else:
        p["tri_text"] = ""
    p["tri_up"] = (tri == "up")
    p["tri_down"] = (tri == "down")
    return p


def _em_l3_rank():
    """东财「三级行业·今日净流入」榜前12（与东财 App 资金流向-行业板块-三级行业 同口径）。
    学员在 App 里看到的榜，这里原样给出 → 名字/金额能逐行对上，避免"完全不一样"的困惑。"""
    try:
        pool = board_pool(2)
        out = []
        for i, b in enumerate(pool[:12]):
            out.append({"name": b.get("name") or "", "code": b.get("code") or "",
                        "main_yi": round((b.get("main") or 0) / 1e8, 2),
                        "chg": round(b.get("chg") or 0, 2),
                        "rank": i + 1})
        return out
    except Exception:
        return []


def goldpit_boards():
    """并发安全入口（2026-11-09）：300s 缓存命中直接回；过期时只放行 1 个线程
    真正拉外部数据，其余等锁后双重检查复用结果 —— 无论多少学员同时点击，
    服务器 IP 对东财的黄金坑请求每 5 分钟最多 1 轮。"""
    now = time.time()
    if _GOLDPIT_CACHE["data"] is not None and now - _GOLDPIT_CACHE["ts"] < 300:
        return _GOLDPIT_CACHE["data"]
    # 已有线程在算（锁被占）：不排队、不并发拉数据，直接回旧缓存或落盘快照
    if not _GOLDPIT_LOCK.acquire(blocking=False):
        if _GOLDPIT_CACHE["data"] is not None:
            return _GOLDPIT_CACHE["data"]
        snap = _load_goldpit_snapshot()
        if snap:
            snap = dict(snap)
            snap["stale"] = True
            snap["stale_reason"] = "正在刷新黄金坑数据，先展示上一次有效结果"
            return snap
        return None
    try:
        now = time.time()
        if _GOLDPIT_CACHE["data"] is not None and now - _GOLDPIT_CACHE["ts"] < 300:
            return _GOLDPIT_CACHE["data"]
        return _goldpit_boards_calc()
    finally:
        _GOLDPIT_LOCK.release()


def _goldpit_boards_calc():
    """两层DDE黄金坑榜 top5。一层板块三D+BBI初筛，二层成分股三D全红占比复验。
    失败/数据不足返回 None（前端隐藏该卡）。
    超时预算 45s：WAF 全封时逐 host 重试会把 analyze 拖到 nginx 90s 超时，
    到点用已算出的 items 出榜（哪怕只有两三个），保证页面不 504。"""
    now = time.time()
    deadline = now + 45
    try:
        # 候选池：行业（三级行业）按东财净流入 top12 + 概念 top6
        # 课件：净流入排名靠前的行业；概念池先剔统计型/风格型板块，只留真实题材
        # 2026-10-23：行业池只取【三级行业】（对齐东财 App 三级行业榜），
        # 数量从 8 放宽到 12 —— 三级行业数量多（80+），取少了会漏掉真正起量的方向。
        cands = []
        for t, n in ((2, 12), (3, 6)):
            pool = board_pool(t)
            if t == 3:
                pool = [b for b in pool if not _DE_BAD.search(b["name"])]
            cands += pool[:n]
        items = []
        for b in cands:
            if time.time() > deadline and items:
                break
            circ = b["circ_yi"]
            if circ <= 0:
                continue
            fl = board_fflow(b["code"])
            kl = board_kline(b["code"])
            if not kl:
                continue
            # ── 当日三D：全部用东财板块池的【实时值】（与东财 App 同源同口径）──
            # 2026-10-23 修正（对齐东财 App）：
            #   原来 fl[-1] 是 fflow 日K最后一条，盘中常常是【昨天】→ "当日钱"用昨日数
            #   （营销代理：东财实时 +13.37亿 vs 我们 -7.67亿，符号都反了）。
            #   现在：当日主力净额=f62池子实时值；当日小单净额=f84池子实时值（人）；
            #   当日势=主力净占比 f184（与东财 App「净占比」同源）。
            #   5日/10日 仍用 fflow（东财没有板块级的 5日/10日实时字段）。
            today = datetime.date.today().strftime("%Y%m%d")
            m_t = b.get("main") or 0.0                 # 当日主力净额（东财实时，元）
            s_t = b.get("small")                       # 当日小单净额（f84，可能为 None）
            # 5日/10日 主力净额用 fflow（近5/10日本身含历史日，用到昨天是对的）
            m5 = sum(x[1] for x in fl[-5:]) if len(fl) >= 5 else None
            m10 = sum(x[1] for x in fl[-10:]) if len(fl) >= 10 else None
            # 小单净额：优先池子实时 f84；缺失时退 fflow 最后一日（近端参考）
            small_dated = today
            if s_t is None and fl:
                s_t = fl[-1][2]
                small_dated = fl[-1][0]
            # DDY 5日/10日（小单净额累计）——"看趋势不看单日"需要三线：
            # 当日/5日/10日 三条 DDY 线，用于判断"三线持续向上"（主力真在收筹码）
            s5 = sum(x[2] for x in fl[-5:]) if len(fl) >= 5 else None
            s10 = sum(x[2] for x in fl[-10:]) if len(fl) >= 10 else None
            amt_t = kl[-1]["amt"]
            amt5 = sum(r["amt"] for r in kl[-5:])
            amt10 = sum(r["amt"] for r in kl[-10:])
            it = {
                "name": b["name"], "code": b["code"], "chg": b["chg"],
                "ddx_d": round(m_t / 1e8 / circ * 1000, 3) if circ else 0.0,
                "ddx_5": round(m5 / 1e8 / circ * 1000, 3) if (m5 is not None and circ) else None,
                "ddx_10": round(m10 / 1e8 / circ * 1000, 3) if (m10 is not None and circ) else None,
                "ddy": round(-s_t / 1e8 / circ * 1000, 3) if (s_t is not None and circ) else None,
                "ddy_5": round(-s5 / 1e8 / circ * 1000, 3) if (s5 is not None and circ) else None,
                "ddy_10": round(-s10 / 1e8 / circ * 1000, 3) if (s10 is not None and circ) else None,
                "ddz_d": round(b.get("main_pct") if b.get("main_pct") is not None else
                               (m_t / amt_t * 100 if amt_t else 0.0), 2),
                "ddz_5": round(m5 / amt5 * 100, 2) if (m5 is not None and amt5) else None,
                "ddz_10": round(m10 / amt10 * 100, 2) if (m10 is not None and amt10) else None,
                # 供前端与东财 App 对账
                "main_yi": round(m_t / 1e8, 2),
                "main_pct": b.get("main_pct"),
                "fflow_dated": fl[-1][0] if fl else None,
                "small_dated": small_dated,
            }
            bbi = _bbi(kl)
            it["bbi"] = round(bbi, 2) if bbi else None
            it["close"] = round(kl[-1]["c"], 2)
            # K线数据日期（跨日兜底时前端标注"K线截至MM-DD"，不假装是实时）
            it["kl_date"] = (kl[-1].get("d") or "").replace("-", "")
            it["above"] = bool(bbi and kl[-1]["c"] > bbi)
            it["retest"] = bool(bbi and kl[-1]["c"] > bbi and
                                min(r["l"] for r in kl[-3:]) <= bbi * 1.015)
            # 三D红数：字段缺失（None）不计红也不算凑齐（不造假、不报错）
            _checks = [it["ddx_d"], it["ddx_5"], it["ddx_10"], it["ddy"], it["ddz_d"]]
            reds = sum(1 for v in _checks if v is not None and v > 0)
            known = sum(1 for v in _checks if v is not None)
            it["reds"] = reds
            it["known"] = known
            # ── 《DDX多日资金流速查表》五档（课件标准，用户 2026-10-23 补充）──
            # 当日/5日/10日 三档组合决定资金持续性，是【一级权重】，
            # 远重于 DDY(人)/DDZ(势) 的简单红绿计数：
            #   红红红 = 主力持续买入，趋势确认 → 重仓，拿趋势（最优）
            #   红红绿 = 短期行情，中线未反转     → 轻仓短线
            #   红绿绿 = 一日游概率大             → 不追
            #   绿红红 = 短期调整，中线趋势还在   → 等回踩
            #   绿绿绿 = 主力持续流出             → 回避（最差）
            it["ddx_pat"] = _ddx_pattern(it["ddx_d"], it["ddx_5"], it["ddx_10"])
            pat = it["ddx_pat"]
            # 《DDZ大资金博弈强弱参考》五档（课件标准）：势的强度不是"红/绿"二分，
            # 而是分五档 —— DDZ>50 大单控场（爆发力强）／20~50 博弈激烈／
            # 10~20 力度一般／0~10 散户行情／<-10 大单出逃（主力在卖）
            dzp = _ddz_pattern(it["ddz_d"])
            it["ddz_pat"] = dzp
            # 《DDY散户行为参考》：看趋势不看单日 —— 三线向上才是主力真在收筹码
            dyp = _ddy_pattern(it["ddy"], it.get("ddy_5"), it.get("ddy_10"), it.get("chg"))
            it["ddy_pat"] = dyp
            # 一层档位：DDX 组合为主，DDZ 强弱 + DDY 筹码流向为辅
            if dzp["key"] == "lt-10":
                # 大单出逃明显（DDZ<-10）→ 无论DDX组合如何，一律回避
                it["status"] = "回避"
            elif pat["key"] == "rrr" and reds == 5 and known == 5 and dzp["key"] in ("gt50", "20_50") \
                    and dyp["key"] != "散户接盘":
                it["status"] = "候选坑"   # 持续买入 + 大单控场 + 散户离场 = 最优候选
            elif pat["key"] == "rrr" and dyp["key"] == "散户接盘":
                it["status"] = "观察"     # 资金在进但散户在接盘 → 派发嫌疑，先看
            elif pat["key"] == "rrr":
                it["status"] = "观察"     # 持续买入但人/势不齐，先看
            elif pat["key"] == "grr":
                it["status"] = "观察"     # 中线趋势还在、短期调整 → 等回踩
            else:
                it["status"] = "回避"
            # 分数：DDX 底分(0~40) + DDZ 底分(0~18) + DDY 底分(0~12)
            #       + 三线向上加分(6) + 5日强度 + 坑沿加分
            it["score"] = round(pat["score"] + dzp["score"] + dyp["score"] +
                                (6 if dyp.get("tri_up") else 0) +
                                (min(it["ddx_5"], 5) * 2 if it["ddx_5"] is not None else 0) +
                                (min(max(it["ddz_5"], -10), 10) * 0.5 if it["ddz_5"] is not None else 0) +
                                (4 if it["retest"] else 0) +
                                (3 if it["above"] else 0), 1)
            it["why"] = _goldpit_why(it)
            items.append(it)
        items.sort(key=lambda x: -x["score"])
        top = items[:5]
        # ── 第二层：个股层 DDE 复验（课件 p107 成分股数值+颜色筛选）──
        # 漏斗逻辑：第一层板块三D只回答"哪个方向有钱在进"；第二层拉成分股
        # 批量快照，看三D全红个股的占比——占比高=板块整体行为，坑为真；
        # 占比低=权重股（大市值）拉动的假坑，自动降级观察。
        # 只对上榜 top5 中通过一层预筛（五项三D中≥2项红）的板块发请求，
        # 最多5个——查询预算必须花在展示的榜上，不浪费在榜外。
        checked = 0
        for it in top:
            if it["reds"] < 2 or checked >= 5:
                continue
            if time.time() > deadline:
                break
            mem = goldpit_members(it["code"])
            if not mem or mem["n"] < 5:
                continue
            checked += 1
            it["m_n"] = mem["n"]
            it["m_total"] = mem["total"]
            it["red_n"] = mem["red_n"]
            it["red_ratio"] = mem["red_ratio"]
            it["red_top"] = mem["red_top"]
            it["red_all"] = mem.get("red_all")
            it["red_total"] = mem.get("red_total")
            it["m_sample"] = mem["sample"]
            # 快照时间（HH:MM）：缓存兜底时前端显示"截至"，保证数据新鲜度透明
            snap = mem.get("snap")
            if snap:
                it["m_snap"] = time.strftime("%H:%M", time.localtime(snap))
            # 快照日期：跨日兜底时标注"快照MM-DD"（2026-10-25）
            if mem.get("snap_date"):
                it["m_date"] = str(mem.get("snap_date")).replace("-", "")
            # ── 黄金坑个股筛选（2026-10-26 用户口径，四条件）──
            # 用户本意：筛【个股】的黄金坑——前期回调跌出坑、现在资金进场、
            # 慢慢站上BBI主力成本线、三D都转好。个股层才是判决主语，
            # 板块层只回答"钱在进哪个行业"（方向发现 + 效率入口）。
            #   ① 坑：近35日高点回撤 ≥12%（stock_trend.pit，K线算，零新增请求）
            #   ② 钱：DDX>0（red_all 成员=三D全红，天然满足）
            #   ③ 线：站上BBI且拐头 ≤5个交易日（stock_trend.fresh——"慢慢站上"）
            #   ④ 人+势：DDY>0（成员即满足）+ DDZ≥20（大单有动作，课件档位）
            # 顺序：先用快照字段 DDZ≥20 过滤（零请求），再对通过者拉K线核坑+线，
            # 把有限的K线请求预算花在最有希望的个股上。
            tn = rd = 0
            pits = []
            pool_ddz = fail_dd = fail_fresh = 0
            budget = 24
            for x in (it.get("red_all") or []):
                if time.time() > deadline or budget <= 0:
                    break
                sc = x.get("mkt")
                if not sc or "." not in sc:
                    continue
                if (x.get("ddz") or 0) < 20:
                    continue          # ④势门槛：快照预过滤，不花K线预算
                pool_ddz += 1
                budget -= 1
                t = stock_trend(sc)
                if t:
                    x["trend"] = t
                    tn += 1
                    if t["ready"]:
                        rd += 1
                    if t.get("pit") and t.get("fresh"):
                        pits.append({"name": x["name"], "mkt": x["mkt"],
                                     "chg": x["chg"], "ddx": x["ddx"],
                                     "ddy": x["ddy"], "ddz": x["ddz"],
                                     "dd": t.get("dd"),
                                     "fresh_days": t.get("fresh_days"),
                                     "vol": t.get("vol"),
                                     "vol_ratio": t.get("vol_ratio")})
                    elif t["ready"]:
                        # 站上BBI拐头但没过：记下差在哪（why 文案要说清，不造假）
                        if t.get("pit"):
                            fail_fresh += 1
                        else:
                            fail_dd += 1
            pits.sort(key=lambda s: -(s["ddx"] or 0))
            it["stk_n"], it["stk_ready"] = tn, rd
            it["stk_pool"] = pool_ddz          # 强势红股口径（三D全红且DDZ≥20）总数
            it["stk_pits"] = pits[:8]          # 每行业最多列8只
            it["stk_pit_n"] = len(pits)
            it["stk_dd_fail"] = fail_dd        # 站上BBI拐头但回撤不够12%
            it["stk_fresh_fail"] = fail_fresh  # 回撤够但站上BBI超5日（不新鲜）
            rr = mem["red_ratio"]
            # 趋势闸门：强势红股（DDZ≥20）中过半趋势达标=闸门开；
            # 个股趋势数据不足时退回板块坑沿（保底不造假）
            if tn:
                it["stk_ratio"] = round(rd / tn, 3)
                gate = rd / tn
            else:
                it["stk_ratio"] = None
                gate = 1.0 if it["above"] else 0.0
            # 2026-10-26：黄金坑的主语改成【个股】——两层共振只是方向确认，
            # 必须至少有1只个股四条件全过（坑+钱+线+人势）才叫黄金坑
            if it["status"] == "候选坑":
                if pits and rr >= 0.30 and gate >= 0.5:
                    it["status"] = "黄金坑"        # 方向真 + 坑内个股凑齐，坑为真
                    it["verify"] = "confirm"
                elif rr >= 0.30 and gate >= 0.5:
                    it["status"] = "观察"          # 方向真但个股没凑齐四条件
                    it["verify"] = "nopit"
                elif rr >= 0.30:
                    it["status"] = "观察"          # 成分股翻红但强势红股趋势未到
                    it["verify"] = "waitstk"
                else:
                    it["status"] = "观察"          # 权重股拉动的假坑
                    it["verify"] = "fake"
            elif it["status"] == "观察":
                if pits and rr >= 0.50 and gate >= 0.5:
                    it["status"] = "黄金坑"        # 成分股大面积翻红 + 坑内个股凑齐
                    it["verify"] = "ferment"
                else:
                    it["verify"] = "weak"
            it["why"] = _goldpit_why(it)
        if top:
            n_gold = sum(1 for x in top if x["status"] == "黄金坑")
            n_cand = sum(1 for x in top if x["status"] == "候选坑")
            # 2026-10-26：主语改成【个股】——跨行业汇总四条件全过的黄金坑个股，
            # 每只带所属行业（钱从哪个行业来），按 DDX 降序
            # 跨行业去重（2026-11-06 用户要求：同一只个股属于多个题材只算 1 只）
            # 按 mkt 代码去重，行业标签合并（如"种子·种植业"），n_stk 计真实去重数量
            stk_all = []
            _seen = {}
            for x in top:
                for s in (x.get("stk_pits") or []):
                    d = dict(s)
                    d["ind"] = x["name"]
                    key = d.get("mkt") or d.get("name")
                    if key in _seen:
                        if d["ind"] not in _seen[key]["inds"]:
                            _seen[key]["inds"].append(d["ind"])
                            _seen[key]["ind"] = "·".join(_seen[key]["inds"])
                        continue
                    d["inds"] = [d["ind"]]
                    _seen[key] = d
                    stk_all.append(d)
            stk_all.sort(key=lambda s: -(s.get("ddx") or 0))
            n_stk = len(stk_all)
            n_stk_dup = sum(len(d.get("inds", [])) - 1 for d in stk_all)
            inds = []
            for s in stk_all:
                if s["ind"] not in inds:
                    inds.append(s["ind"])
            if n_stk >= 2:
                stage = "多坑并存"
                desc = (f"今日 {n_stk} 只个股四条件全过（35日回撤≥12%的坑 + DDX资金进场 + "
                        f"站上BBI拐头≤5日 + 人势齐），来自 {'、'.join(inds[:3])}"
                        f" 等 {len(inds)} 个行业；板块层同步确认，坑为真。")
            elif n_stk == 1:
                s0 = stk_all[0]
                stage = "单坑确认"
                desc = (f"「{s0['name']}」（{s0['ind']}）四条件全过——35日高点回撤 {s0.get('dd')}% "
                        f"跌出坑，DDX/DDY/DDZ 转好，{s0.get('fresh_days')} 日前站上BBI拐头，"
                        f"是今天唯一的黄金坑个股。")
            elif n_cand:
                # 2026-10-23 口径：贰层没验完就不能说"黄金坑"——只报候选
                stage = "候选待验"
                desc = (f"{n_cand} 个方向板块层三D全红（钱·人·势齐），但成分股四条件未凑齐"
                        f"（回撤要≥12%、站上BBI拐头≤5日、DDZ≥20）——还没有个股能定性为黄金坑，先观察。")
            elif any(x.get("verify") == "nopit" for x in top):
                stage = "个股未凑齐"
                desc = ("板块层有方向（三D全红＋成分股翻红＋强势红股趋势过半），但没有个股同时满足四条件"
                        "——多在回撤不够12%、或DDZ未到20、或站上BBI已超5日（不新鲜）。先观察，等下一只凑齐。")
            else:
                stage = "无坑"
                desc = "今日没有四条件全过的个股，主力进场迹象不足，观望为主。"
            data = {"stage": stage, "stage_desc": desc, "top": top,
                    "pool_n": len(cands),
                    "n_gold": n_gold, "n_cand": n_cand,
                    "n_stk": n_stk, "n_stk_dup": n_stk_dup, "stk_top": stk_all[:10],
                    # 东财对账信息：池子快照时间（前端显示"数据截至HH:MM"）
                    "pool_ts": time.strftime("%H:%M", time.localtime(_POOL_TS.get(2) or now)),
                    "pool_ts_epoch": _POOL_TS.get(2) or 0,
                    "pool_date": _POOL_DATE.get(2) or datetime.date.today().strftime("%Y%m%d"),
                    # his 缓存（板块K线/资金流）的快照日期：跨日兜底时前端标注
                    "his_date": (_HIS_DISK.get("date") or "").replace("-", ""),
                    "l3_only": True,
                    # 东财三级行业净流入榜（学员在 App 里看到的同一张榜，用于对账）
                    "em_rank": _em_l3_rank()}
            _GOLDPIT_CACHE["ts"] = now
            _GOLDPIT_CACHE["data"] = data
            _save_goldpit_snapshot(data)   # 落盘最后有效快照（仅成功算出时）
            return data
    except Exception:
        # 东财接口异常（WAF/限流/网络）→ 回退最后有效快照
        return _goldpit_fallback(now)
    # 算出 0 个板块（K线全拉不到 / board_pool 失败）→ 接口故障，回退快照
    return _goldpit_fallback(now)


_LHB_ROWS = {}


def lhb_stock_rows(dates):
    """近N日龙虎榜个股明细 → {code: {name, cnt 上榜次数, net 累计净买(元)}}"""
    todo = [d for d in dates if d not in _LHB_ROWS]
    if todo:
        lo, hi = _fmt(min(todo)), _fmt(max(todo))
        j = _get("https://datacenter-web.eastmoney.com/api/data/v1/get",
                 {"reportName": "RPT_DAILYBILLBOARD_DETAILSNEW",
                  "columns": "TRADE_DATE,SECUCODE,SECURITY_NAME_ABBR,BILLBOARD_NET_AMT",
                  "pageNumber": 1, "pageSize": 3000, "sortColumns": "TRADE_DATE",
                  "sortTypes": -1, "source": "WEB", "client": "WEB",
                  "filter": f"(TRADE_DATE>='{lo}')(TRADE_DATE<='{hi}')"})
        rows = (((j or {}).get("result") or {}).get("data")) or []
        per = {d: [] for d in todo}
        for r in rows:
            key = str(r.get("TRADE_DATE", ""))[:10].replace("-", "")
            if key not in per:
                continue
            code = (r.get("SECUCODE") or "")[:6]
            if code:
                per[key].append({"c": code,
                                 "n": r.get("SECURITY_NAME_ABBR") or "",
                                 "net": float(r.get("BILLBOARD_NET_AMT") or 0)})
        for d in todo:
            _LHB_ROWS[d] = per[d]
    out = {}
    for d in dates:
        for r in _LHB_ROWS.get(d, []):
            o = out.setdefault(r["c"], {"name": r["n"], "cnt": 0, "net": 0.0})
            o["cnt"] += 1
            o["net"] += r["net"]
    return out


_K3_CACHE = {"ts": 0.0, "data": {}}


def gain3(codes):
    """近3日涨幅(%)：现价 / 3个交易日前收盘 - 1。5分钟缓存，仅对热点股调用。
    2026-11-06 并发化：原串行逐只 _get+sleep(0.1)，76 只冷算烧 28s
    （analyze 冷算 40s 的主因）；改 8 线程并发后降到约 4s。"""
    now = time.time()
    if now - _K3_CACHE["ts"] > 300:
        _K3_CACHE["ts"] = now
        _K3_CACHE["data"] = {}
    data = _K3_CACHE["data"]
    todo = [c for c in dict.fromkeys(codes) if c not in data]

    def _one(c):
        try:
            j = _get("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
                     {"param": f"{_tx(c)},day,,,4,qfq"})
            node = (j.get("data") or {}).get(_tx(c)) or {}
            arr = node.get("qfqday") or node.get("day") or []
            if len(arr) >= 4:
                return c, (float(arr[-1][2]) / float(arr[-4][2]) - 1) * 100
        except Exception:
            pass
        return c, None

    if todo:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=8) as ex:
            for c, v in ex.map(_one, todo):
                data[c] = v
    return {c: data.get(c) for c in codes}


# ────────────────────── 大盘量能（沪深两市）──────────────────────

_MKT_CACHE = {"ts": 0.0, "data": None}


def _traded_frac():
    """当日已交易时间占比（9:30-11:30, 13:00-15:00 共 240 分钟），用于盘中量能预估"""
    t = datetime.datetime.now().hour * 100 + datetime.datetime.now().minute
    if t < 930:
        return 0.0
    if t < 1130:
        return (t - 930) / 240
    if t < 1300:
        return 0.5
    if t < 1500:
        return (120 + t - 1300) / 240
    return 1.0


def market_volume():
    """今日实时成交额(qt.gtimg 指数) + 近6日成交量(ifzq 日K)，60 秒缓存"""
    now = time.time()
    if _MKT_CACHE["data"] and now - _MKT_CACHE["ts"] < 60:
        return _MKT_CACHE["data"]
    out = None
    try:
        amt_sh = amt_sz = None
        r = S.get("https://qt.gtimg.cn/q=sh000001,sz399001", timeout=TIMEOUT)
        r.encoding = "gbk"
        for seg in r.text.split(";"):
            if "=" not in seg:
                continue
            p = seg.split("=")[1].strip('"').split("~")
            if len(p) > 35 and "/" in p[35]:
                amt = float(p[35].split("/")[2]) / 1e8   # 元 -> 亿
                if p[2] == "000001":
                    amt_sh = amt
                elif p[2] == "399001":
                    amt_sz = amt
        if amt_sh is None or amt_sz is None:
            raise ValueError("成交额解析失败")
        vol_series, vol_dates = [], []
        for idx in ("sh000001", "sz399001"):
            j = _get("https://web.ifzq.gtimg.cn/appstock/app/kline/kline",
                     {"param": f"{idx},day,,,6"}) or {}
            rows = (((j.get("data") or {}).get(idx) or {}).get("day")) or []
            if not vol_dates:
                vol_dates = [x[0] for x in rows]
                vol_series = [0.0] * len(rows)
            for i, x in enumerate(rows[:len(vol_series)]):
                vol_series[i] += float(x[5]) / 1e4       # 手 -> 万手
        frac = _traded_frac()
        pro_rate = 0.05 < frac < 0.98
        if pro_rate and vol_series:
            vol_series[-1] = vol_series[-1] / frac       # 盘中按时间占比预估全天
        out = {"amt_yi": round(amt_sh + amt_sz, 0),
               "amt_sh": round(amt_sh, 0), "amt_sz": round(amt_sz, 0),
               "vol_series": [round(v, 0) for v in vol_series],
               "vol_dates": vol_dates, "pro_rate": pro_rate}
    except Exception:
        out = None
    _MKT_CACHE["ts"] = now
    _MKT_CACHE["data"] = out
    return out


# ────────────────────── 全市场涨跌比（腾讯 rank 翻页）──────────────────────

_BR_CACHE = {"ts": 0.0, "data": None}


def market_breadth():
    """腾讯自选股 rank 接口翻页拉全 A，统计涨跌家数，120 秒缓存"""
    now = time.time()
    if _BR_CACHE["data"] and now - _BR_CACHE["ts"] < 120:
        return _BR_CACHE["data"]
    out = None
    try:
        from concurrent.futures import ThreadPoolExecutor
        url = ("https://proxy.finance.qq.com/cgi/cgi-bin/rank/hs/getBoardRankList"
               "?board_code=aStock&sort_type=price&direct=down&offset={o}&count=200")
        j = S.get(url.format(o=0), timeout=TIMEOUT).json()
        data = (j or {}).get("data") or {}
        items = data.get("rank_list") or []
        total = min(int(data.get("total") or 0), 6000)
        offs = list(range(200, total, 200))

        def fetch(o):
            jj = S.get(url.format(o=o), timeout=TIMEOUT).json()
            return ((jj or {}).get("data") or {}).get("rank_list") or []

        with ThreadPoolExecutor(8) as ex:
            for lst in ex.map(fetch, offs):
                items += lst
        up = sum(1 for x in items if float(x.get("zdf") or 0) > 0)
        down = sum(1 for x in items if float(x.get("zdf") or 0) < 0)
        flat = len(items) - up - down
        strong = sum(1 for x in items if float(x.get("zdf") or 0) >= 5)
        weak = sum(1 for x in items if float(x.get("zdf") or 0) <= -5)
        out = {"up": up, "down": down, "flat": flat, "strong": strong,
               "weak": weak, "total": len(items),
               "ratio": round(up / down, 2) if down else None,
               "bal": round(up / (up + down) * 100, 1) if up + down else None}
    except Exception:
        out = None
    _BR_CACHE["ts"] = now
    _BR_CACHE["data"] = out
    return out


# ────────────────────────── 工具 ──────────────────────────

def _hm(sec):
    """封板时间 HHMMSS(可含 5 位) -> HHMM 整数"""
    s = str(sec).zfill(6)
    return int(s[:2]) * 100 + int(s[2:4])


def _clamp(x, lo=0, hi=100):
    return max(lo, min(hi, x))


# ────────────────────────── 主分析 ──────────────────────────

LEVELS = [
    (0,   18, "冰点", "❄️", "#3b82f6",
     "情绪冰点，恐慌弥漫。空仓等信号，别急着抄底——冰点里最忌重仓。"),
    (18,  38, "复苏", "🌱", "#22c55e",
     "情绪触底回升，资金试探性进场。可小仓位试错，聚焦刚启动的主线。"),
    (38,  58, "发酵", "🔥", "#f59e0b",
     "赚钱效应渐起但未确认，参与主线龙头必须控仓位：情绪分过 50 方可加码，任何位置不满仓。"),
    (58,  78, "高潮", "🚀", "#ef4444",
     "情绪亢奋，赚钱效应最强。但物极必反，冲高宜减仓、只留最强。"),
    (78,  101, "退潮", "💀", "#6b7280",
     "情绪透支，连板断层+炸板激增+跌停抬头。防守为主，空仓等新周期。"),
]


def load_news():
    """读取「重大消息面」数据（由 daily-stock-news-v2 技能产出，每日定时刷新）。

    返回结构：{"date","source","ok","warm":[...],"cold":[...],"neutral":[...],"note":...}
    引擎只读不抓，避免每次刷新都触发新闻抓取；缺失/异常时安全降级。
    """
    try:
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "news_briefing.json")
        if not os.path.exists(p):
            return {"ok": False, "date": "", "source": "", "warm": [], "cold": [], "neutral": [],
                    "note": "尚未生成消息面数据（请运行 daily-stock-news-v2 技能产出 news_briefing.json）"}
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        data.setdefault("ok", True)
        data.setdefault("warm", [])
        data.setdefault("cold", [])
        data.setdefault("neutral", [])   # 2026-11-11 三档分类，兼容旧 JSON
        data.setdefault("source", "")
        data.setdefault("note", "")
        return data
    except Exception as e:
        return {"ok": False, "date": "", "source": "", "warm": [], "cold": [],
                "note": "读取消息面失败: %s" % e}


def analyze(lite=False):
    dates = trade_dates(22)
    today = dates[-1]
    prev = dates[-2] if len(dates) > 1 else None

    zt = zt_pool(today)
    zb = zb_pool(today)
    dt = dt_pool(today)
    zt_now, zb_now, dt_now = len(zt), len(zb), len(dt)

    # ── 1. 涨停家数 ──
    zt_series = []
    for d in dates[-10:]:
        zt_series.append(len(zt_pool(d)))
    zt_ma5 = sum(zt_series[-5:]) / 5
    zt_trend = "上升" if zt_now > zt_ma5 else ("下降" if zt_now < zt_ma5 else "走平")

    s_zt = min(100, zt_now / 1.2)
    s_zt *= 0.6 if zt_trend == "下降" else (0.85 if zt_trend == "走平" else 1.0)

    # ── 2. 赚钱效应：炸板率 + 昨日涨停今日实收 ──
    zbf = (zb_now / (zt_now + zb_now) * 100) if (zt_now + zb_now) else 0.0
    zbf_score = _clamp(100 - zbf * 1.9)

    prev_zt = zt_pool(prev) if prev else []
    pmap = {x["c"]: x for x in prev_zt}
    q = quotes([x["c"] for x in prev_zt]) if prev_zt else {}
    pcts = [v["pct"] for v in q.values()]
    if pcts:
        ret_avg = sum(pcts) / len(pcts)
        ret_up = sum(1 for v in pcts if v > 0) / len(pcts)
        ret_med = sorted(pcts)[len(pcts) // 2]
    else:
        ret_avg = ret_up = ret_med = None
    s_dzb = 50 if ret_avg is None else _clamp(50 + ret_avg * 9 + (ret_up - 0.5) * 40)
    # 上涨占比≤55%＝近半数接力的亏钱，均值再好看也是极端分化，实收分强封顶
    if ret_avg is not None and ret_up <= 0.55:
        s_dzb = min(s_dzb, 55)

    # ── 2b. 全市场涨跌比（赚钱效应主参）──
    br = market_breadth()
    s_breadth = None
    if br and (br["up"] + br["down"]) > 0:
        bal = br["up"] / (br["up"] + br["down"])          # 0.5=平分, 0.6=涨六成
        s_breadth = _clamp(50 + (bal - 0.5) * 160)
        s_eff = _clamp(s_dzb * 0.30 + zbf_score * 0.30 + s_breadth * 0.40)
    else:
        s_eff = s_dzb * 0.6 + zbf_score * 0.4

    # ── 3.资金活跃度 ──
    # 龙虎榜数据盘后约17:00才公布：当日未出时回退到最近一个已公布日
    lhb_ref = today
    lhb_now = lhb_by_day([today]).get(today, 0.0)
    if not lhb_now:
        for d in reversed(dates[:-1]):
            v = lhb_by_day([d]).get(d, 0.0)
            if v:
                lhb_ref, lhb_now = d, v
                break
    i_ref = dates.index(lhb_ref)
    hist_dates = dates[max(0, i_ref - 5):i_ref]
    nz = [x for x in (lhb_by_day([d]).get(d, 0.0) for d in hist_dates) if x]
    lhb_ma5 = (sum(nz) / len(nz)) if nz else 0
    lhb_trend = "上升" if (lhb_ma5 and lhb_now > lhb_ma5) else (
        "下降" if (lhb_ma5 and lhb_now < lhb_ma5) else "走平")
    s_lhb = 50 if not lhb_ma5 else min(100, lhb_now / lhb_ma5 * 60)
    if lhb_trend == "上升":
        s_lhb = min(100, s_lhb + 15)
    elif lhb_trend == "下降":
        s_lhb = max(0, s_lhb - 15)

    # ── 3b. 大盘量能（资金活跃度主参：量在价先）──
    mv = market_volume()
    vol_series = mv["vol_series"] if mv else []
    vol_dates = mv["vol_dates"] if mv else []
    vol_ma5 = (sum(vol_series[-6:-1]) / 5) if len(vol_series) >= 6 else 0
    vol_today = vol_series[-1] if vol_series else 0
    vol_chg = ((vol_today / vol_ma5 - 1) * 100) if vol_ma5 else 0.0
    vol_word = "放量" if vol_chg > 5 else ("缩量" if vol_chg < -5 else "平量")
    s_amt = _clamp(50 + vol_chg * 2.5) if vol_ma5 else 50
    s_fund = _clamp(s_amt * 0.6 + s_lhb * 0.4)   # 资金活跃度 = 量能60% + 龙虎榜40%

    # ── 4. 连板高度 ──
    lbcs = [x.get("lbc", 1) for x in zt]
    cur_max = max(lbcs) if lbcs else 0
    hist_max = []
    for d in dates[-10:-1]:
        p = zt_pool(d)
        hist_max.append(max([x.get("lbc", 1) for x in p]) if p else 0)
    prior = [x for x in hist_max if x > 0]
    pressure = max(prior) if prior else max(0, cur_max - 1)
    broke = bool(cur_max > pressure) if pressure else False
    s_lbc = min(100, cur_max / 8 * 100)
    if broke:
        s_lbc = min(100, s_lbc + 12)
    elif pressure > cur_max:
        # 未突破压制：差距越大扣分越多（最高扣10分）
        s_lbc = max(0, s_lbc - min(10, pressure - cur_max))

    # ── 5. 晋级效率（新增·核心）──
    cmap = {x["c"]: x.get("lbc", 1) for x in zt}
    promo = []
    lv_prev = [v.get("lbc", 1) for v in pmap.values()]
    for k in sorted(set(lv_prev)):
        cand = [c for c, v in pmap.items() if v.get("lbc", 1) == k]
        got = sum(1 for c in cand if cmap.get(c, 0) >= k + 1)
        promo.append({"from": k, "to": k + 1, "got": got, "tot": len(cand),
                      "rate": (got / len(cand) * 100) if cand else 0.0})
    if promo:
        w = sum(p["tot"] * (1.6 if p["from"] == 1 else 1.0) for p in promo)
        promo_rate = (sum(p["rate"] * p["tot"] * (1.6 if p["from"] == 1 else 1.0)
                          for p in promo) / w) if w else 0
    else:
        promo_rate = 50.0
    # 晋级率映射：40%=60分及格、50%=85、28%=42（偏低必须显性拉低，
    # 旧映射 rate*2.4 把 28% 抬到 67 分，与"晋级率偏低"的结论自相矛盾）
    s_promo = _clamp(promo_rate * 1.5 + (10 if promo_rate >= 50 else 0))

    ladder = {}
    for v in lbcs:
        ladder[v] = ladder.get(v, 0) + 1
    ladder = dict(sorted(ladder.items(), reverse=True))
    lianban_cnt = sum(1 for v in lbcs if v >= 2)

    # ── 6. 恐慌程度（新增）──
    crash = len(set(pmap) & {x["c"] for x in dt})
    dt_ratio = (dt_now / (zt_now + dt_now) * 100) if (zt_now + dt_now) else 0.0
    # 恐慌程度：跌停占比是主因，断层风险放大；两者叠加但保底留可读区间
    s_panic = _clamp(100 - dt_ratio * 2.2 - crash * 3.0)

    # ── 7. 封板质量（新增）──
    # 封成比：主流个股 1%~3% 属正常区间，取2% 为满分基准
    fm = [x.get("fund", 0) / x["ltsz"] for x in zt if x.get("ltsz")]
    fengcheng = (sum(fm) / len(fm) * 100) if fm else 0.0
    fts = [_hm(x["lbt"]) for x in zt if x.get("lbt")]
    early = sum(1 for t in fts if t <= 1030)
    early_ratio = (early / len(fts) * 100) if fts else 0.0
    s_seal = _clamp(min(100, fengcheng / 2.0 * 100) * 0.45 +
                    _clamp(early_ratio * 1.6) * 0.55)

    # ── 7b. 连板质量（合成维度：高度35% + 晋级30% + 封板20% + 梯队15%）──
    # 梯队健康：连续=90（仍有断层风险），有断档=50，仅首板=40
    if cur_max >= 2:
        gaps = [k for k in range(1, cur_max) if k not in ladder]
        lad_health = 90 if not gaps else 50
    else:
        lad_health = 40
    s_lbq = _clamp(s_lbc * 0.35 + s_promo * 0.30 +
                   s_seal * 0.20 + lad_health * 0.15)

    # ── 8/9 前置：概念板块层（题材聚焦 + 题材风口共用同一套聚合）──
    cmap_cpt = active_concepts()
    cpt_sizes = active_concept_sizes()

    def _prim(code, hybk=None):
        """个股主归属概念：在活跃概念里取成分股最少的（口径最窄=最具体）。
        修「机器人股被新能源车吸走」：襄阳轴承/兆威机电等同时挂机器人+新能源车
        标签，全概念口径会让宽容器概念（新能源车数百只）冒领窄题材的票；
        一股只计一票，归给最窄概念。旧磁盘缓存可能仍含统计型板块名，再滤一道。"""
        cs = (cmap_cpt or {}).get(code)
        if cs:
            best, bn = None, None
            for k in cs:
                if _CPT_BAD.search(k):
                    continue
                n = cpt_sizes.get(k, 10 ** 9)
                if bn is None or n < bn:
                    best, bn = k, n
            if best:
                return best
        return hybk or "其他"

    sect = {}
    for x in zt:
        k = _prim(x.get("c", ""), x.get("hybk"))
        d = sect.setdefault(k, {"n": 0, "maxlbc": 0, "lb": 0, "early": 0, "stocks": []})
        d["n"] += 1
        lbc = x.get("lbc", 1)
        d["maxlbc"] = max(d["maxlbc"], lbc)
        if lbc >= 2:
            d["lb"] += 1
        try:
            if _hm(x["lbt"]) <= 1030:
                d["early"] += 1
        except Exception:
            pass
        d["stocks"].append({
            "c": x.get("c", ""), "n": x.get("n", ""),
            "lbc": lbc,
            "fund": round((x.get("fund") or 0) / 1e8, 2),   # 封单资金(亿)
            "lbt": _hm(x.get("lbt", 0)),
            "ltsz": round((x.get("ltsz") or 0) / 1e8, 1),   # 流通市值(亿)
        })

    # ── 8. 题材聚焦（新增）──
    # 口径与题材风口完全一致：复用同一套概念聚合（一股可命中多个活跃概念），
    # 保证"题材聚焦 TOP3"和下方"题材风口榜"说的是同一件事，不再两套口径打架。
    hy = Counter({k: d["n"] for k, d in sect.items()})
    top_hy = hy.most_common(6)
    top1 = top_hy[0][1] if top_hy else 0
    hy_ratio = min(100.0, (top1 / zt_now * 100) if zt_now else 0.0)
    top3 = sum(n for _, n in top_hy[:3])
    hy3_ratio = min(100.0, (top3 / zt_now * 100) if zt_now else 0.0)
    if hy_ratio > 55:
        s_focus = _clamp(80 - (hy_ratio - 55) * 1.2)   # 过度集中=过热，扣分
    else:
        s_focus = _clamp(20 + hy3_ratio * 1.15)

    # ── 9. 题材风口（新增·资金抱团方向）──
    # 《育鸿第四棒》p59-62：短线资金正在抱团 → 主力资金抱团方向诞生新的主流题材风口
    # → 两个选择：① 跟着抱团资金去追高  ② 看高做低，做低位挖掘
    # （sect 聚合已前置到第 8 节之前，此处直接使用）
    # 昨日风口按同一套概念映射统计（概念成分是全量成分股，昨日涨停股也能命中）
    # 昨日风口按同一套主归属口径统计（与今日涨停股归属一致，退潮检测才可比）
    yday_hy = Counter()
    for x in prev_zt:
        k = _prim(x.get("c", ""), x.get("hybk") or "")
        if k:
            yday_hy[k] += 1
    yday_top3 = {k for k, _ in yday_hy.most_common(3)}
    themes = []
    for k, d in sect.items():
        share = d["n"] / zt_now * 100 if zt_now else 0
        p_codes = [x["c"] for x in prev_zt
                   if _prim(x["c"], x.get("hybk")) == k]
        promo_s = None
        if p_codes:
            got = sum(1 for c in p_codes if cmap.get(c, 0) >= 2)
            promo_s = got / len(p_codes) * 100
        yday_n = yday_hy.get(k, 0)
        # 初评分（用于圈定需要深算的重点板块）
        s_v = _clamp(
            min(100, share * 2.8) * 0.35 +
            (d["maxlbc"] / cur_max * 100 if cur_max else 0) * 0.30 +
            (promo_s if promo_s is not None else 50) * 0.20 +
            min(100, (yday_n / d["n"] * 60 if d["n"] else 0) +
                (40 if k in yday_top3 else 0)) * 0.15)
        stocks = sorted(d["stocks"], key=lambda s: (-s["lbc"], -s["fund"]))[:10]
        themes.append({"name": k, "n": d["n"], "share": round(share, 1),
                       "maxlbc": d["maxlbc"], "lb": d["lb"],
                       "early": d["early"],
                       "promo": round(promo_s, 1) if promo_s is not None else None,
                       "yday_n": yday_n, "score": round(s_v),
                       "stocks": stocks})
    themes.sort(key=lambda t: (-t["score"], -t["n"]))

    # ── 课件三大标准增强：涨得多 / 涨得好 / 资金追 ──
    tds5 = trade_dates(10)[-5:]
    pools5 = zt5_pools(tds5)
    code_theme = {}
    zt5_cnt = Counter()
    for dd in tds5:
        for x in pools5[dd]:
            k = _prim(x.get("c", ""), x.get("hybk"))
            code_theme[x.get("c", "")] = k
            zt5_cnt[k] += 1
    lhb_map = lhb_stock_rows(tds5)
    lhb_cnt, lhb_net = Counter(), Counter()
    for c, o in lhb_map.items():
        k = _prim(c, code_theme.get(c))
        lhb_cnt[k] += o["cnt"]
        lhb_net[k] += o["net"]
    # 近3日涨幅：只对初评前6的板块深算（每板块取梯队前5只，控制请求量）
    k3codes = []
    for t in themes[:6]:
        k3codes += [s["c"] for s in t["stocks"][:5]]
    k3 = gain3(k3codes) if k3codes else {}
    for t in themes:
        t["zt5"] = zt5_cnt.get(t["name"], t["n"])
        t["lhb_n"] = lhb_cnt.get(t["name"], 0)
        t["lhb_net"] = round(lhb_net.get(t["name"], 0.0) / 1e8, 2)
        if t in themes[:6]:
            g = [k3[s["c"]] for s in t["stocks"][:5] if k3.get(s["c"]) is not None]
            t["gain3"] = round(sum(g) / len(g), 1) if g else None
        else:
            t["gain3"] = None
        # 终评分 = 涨得好25% + 涨得多20% + 资金追20% + 今日体量20% + 接力15%
        zt5s = min(100, t["zt5"] / 15 * 100)          # 课件线：近5日涨停≥15家
        g3s = _clamp(t["gain3"] / 15 * 100) if t["gain3"] is not None else 50
        lhb_s = _clamp(min(100, t["lhb_n"] / 5 * 70) +
                       min(30, max(0.0, t["lhb_net"]) / 2 * 30))
        s_new = _clamp(
            zt5s * 0.25 + g3s * 0.20 + lhb_s * 0.20 +
            min(100, t["share"] * 2.8) * 0.20 +
            (t["promo"] if t["promo"] is not None else 50) * 0.15)
        t["score"] = round(s_new)
    themes.sort(key=lambda t: (-t["score"], -t["n"]))
    themes = themes[:5]

    # 风口阶段 + 退潮检测
    decay = None
    if yday_hy:
        yname, yn = yday_hy.most_common(1)[0]
        if yn >= 8:
            tn = sect.get(yname, {}).get("n", 0)
            if tn <= yn * 0.4:
                decay = {"name": yname, "y": yn, "t": tn}
    if not themes or zt_now < 10:
        stage, stage_desc = "散沙", "涨停过于分散，资金没有抱团方向，暂无题材风口。"
    else:
        t1 = themes[0]
        if decay and decay["name"] == t1["name"]:
            stage, stage_desc = "退潮", f"昨日最大风口「{t1['name']}」今日明显缩水，抱团正在瓦解。"
        elif t1["share"] < 12 or t1["score"] < 40:
            stage, stage_desc = "散沙", "涨停过于分散，最大方向占比不足 12%，抱团不成立。"
        elif t1["score"] >= 68 and t1["share"] >= 28:
            stage, stage_desc = "主升", f"资金抱团确认，「{t1['name']}」就是当前主流题材风口。"
        elif t1["score"] >= 55 and t1["share"] >= 18:
            stage, stage_desc = "发酵", f"风口正在发酵，「{t1['name']}」抱团初步形成。"
        else:
            stage, stage_desc = "萌芽", f"「{t1['name']}」有抱团苗头，还需晋级确认。"

    # 课件两个选择的落地打法
    t1 = themes[0] if themes else None
    if t1:
        pr_txt = f"{t1['promo']:.0f}%" if t1["promo"] is not None else "无数据"
        if stage in ("主升", "发酵") and (t1["promo"] or 0) >= 30:
            play_zhui = (f"可跟：只做「{t1['name']}」封板最坚决的高标（当前最高 "
                         f"{t1['maxlbc']} 板），板块晋级率 {pr_txt} 支承接力；分歧转一致时再上，不追一字。")
        else:
            play_zhui = (f"慎追：「{t1['name']}」虽有苗头（晋级率 {pr_txt}），"
                         f"但抱团未成形、体量不足，追高容易被挂在山顶；等占比、晋级率双双走强再跟。")
        play_diwei = (f"看高做低：「{t1['name']}」最高 {t1['maxlbc']} 板打开空间"
                      f"（占比 {t1['share']}%），做同题材低位首板/二板补涨，不碰高位跟风。")
    else:
        play_zhui = "无抱团方向，追高没有目标，等风口成形。"
        play_diwei = "无风口参考，低位挖掘改做个股逻辑，不做题材跟风。"
    # 概念口径标记 + 前端兜底原材料（服务器IP被东财限流时，学员浏览器直连重算）
    cpt_hit = sum(1 for x in zt if (cmap_cpt or {}).get(x.get("c", "")))
    concept_ok = bool(cmap_cpt) and (cpt_hit >= max(3, zt_now * 0.25))
    themes_raw = {
        "zt_now": zt_now, "cur_max": cur_max,
        "zt": [{"c": x.get("c", ""), "n": x.get("n", ""), "hybk": x.get("hybk", ""),
                "lbc": x.get("lbc", 1), "lbt": x.get("lbt", 0),
                "fund": x.get("fund", 0), "ltsz": x.get("ltsz", 0)} for x in zt],
        "prev_codes": [x.get("c", "") for x in prev_zt],
        "prev_hy": {x.get("c", ""): x.get("hybk", "") for x in prev_zt},
        "zt5_codes": [x.get("c", "") for dd in tds5 for x in pools5[dd]],
        "zt5_hy": {x.get("c", ""): x.get("hybk", "")
                   for dd in tds5 for x in pools5[dd]},
        "lhb": {c: {"cnt": o["cnt"], "net": round(o["net"] / 1e8, 2)}
                for c, o in lhb_map.items()},
        "k3": k3,
        "yday_hy": dict(yday_hy),
    }
    # 2026-11-09 拆分：lite 模式（开始诊断首屏）不算黄金坑板块层（省 5~9 秒），
    # 学员点「黄金坑检测」时由 /api/goldpit.json 单独按需提供
    themes_out = {"stage": stage, "stage_desc": stage_desc,
                  "top": themes, "play_zhui": play_zhui,
                  "play_diwei": play_diwei, "decay": decay,
                  "goldpit": None if lite else goldpit_boards(),
                  "concept_ok": concept_ok, "raw": themes_raw}

    # ── 总分：四看 56% + 四维 34%（合计 90%，余 10% 留冗余）──
    total = round(
        s_zt * .16 + s_eff * .16 + s_fund * .12 + s_lbc * .12 +
        s_promo * .16 + s_panic * .08 + s_seal * .06 + s_focus * .08)
    # ── 极端恐慌一票否决（2026-10-22 修复，与体检诊断系统同口径）──
    # 复合分是加权平均，恐慌日会被"题材聚焦/连板高度"等健康维度稀释：
    # 10-22 涨停33/跌停46(占比58.2%)/断层6家/打板实亏-1.69%，复合分仍算出33分，
    # 落进"复苏"档建议小仓位试错——与体检结论"病情危重·0-2成保命"自相矛盾。
    # 尾部风险不接受平均：以下任一命中，复合分压至冰点档（<18）：
    #   ① 跌停占比≥35%（跌停比涨停还多，什么平均都是假的）
    #   ② 断层≥5家（昨日涨停今天被砸，赚钱效应归零）
    #   ③ 打板实亏：昨日涨停今日均跌<-1.5%
    veto = None
    if dt_ratio >= 35:
        veto = "跌停占比 %.0f%%（跌停 %d 家 vs 涨停 %d 家）" % (dt_ratio, dt_now, zt_now)
    elif crash >= 5:
        veto = "昨日涨停今日跌停 %d 家，打板断层" % crash
    elif ret_avg is not None and ret_avg < -1.5:
        veto = "昨日涨停今日均跌 %+.2f%%，打板实亏" % ret_avg
    elif br and (br.get("down") or 0) >= 3000 and (br.get("down") or 0) >= 3 * (br.get("up") or 0):
        # 2026-11-06 新增第④条：全市场普跌宽度否决。
        # 当日实证：上涨670/下跌3863、涨停32/跌停15，复合分仍算出30落"复苏"档，
        # 副文案"可小仓位试错"与体检"病情危重·0-2成保命"自相矛盾——
        # 普跌日的低分是"下跌途中"，不是"触底回升"，直接按冰点计。
        veto = "全市场普跌（下跌 %d 家 vs 上涨 %d 家），涨跌比极端恶化" % (br["down"], br["up"])
    if veto:
        total = min(total, 17)
    level = LEVELS[-1]
    for lv in LEVELS:
        if lv[0] <= total < lv[1]:
            level = lv
            break

    scores = {"涨停家数": round(s_zt), "赚钱效应": round(s_eff),
              "资金活跃度": round(s_fund), "连板高度": round(s_lbc),
              "晋级效率": round(s_promo), "恐慌程度": round(s_panic),
              "封板质量": round(s_seal), "题材聚焦": round(s_focus),
              "连板质量": round(s_lbq), "量能": round(s_amt)}
    if s_breadth is not None:
        scores["涨跌比"] = round(s_breadth)

    # ── 信号解读 ──
    sig = [f"① 涨停家数 {zt_now} 家（{zt_trend}，5日均 {zt_ma5:.0f}）",
           f"② 赚钱效应：炸板率 {zbf:.1f}%" +
           (f"，昨日涨停今日均涨 {ret_avg:+.2f}%／上涨占比 {ret_up*100:.0f}%"
            if ret_avg is not None else ""),
           (f"③ 资金活跃度：两市成交 {mv['amt_yi']/1e4:.2f} 万亿，量能较5日均 {vol_chg:+.0f}%（{vol_word}）"
            if mv else "③ 资金活跃度：量能数据暂缺") +
           f"；龙虎榜 {lhb_now/1e8:.1f} 亿（{lhb_trend}）" +
           ("" if lhb_ref == today else f"｜龙虎榜为 {lhb_ref[4:6]}-{lhb_ref[6:]} 数据，今日盘后更新"),
           f"④ 连板高度：{cur_max} 板" +
           (f"，突破 {pressure} 板压制 ✅" if broke else "，未突破压制"),
           "⑤ 晋级效率：加权晋级率 %.0f%%%s" % (
               promo_rate,
               ("｜" + " ".join(f"{p['from']}→{p['to']} {p['rate']:.0f}%"
                                 for p in promo[:3])) if promo else ""),
           f"⑥ 恐慌程度：跌停 {dt_now} 家（占比 {dt_ratio:.1f}%）" +
           (f"，🚨昨日涨停今日跌停 {crash} 家" if crash else "，无断层"),
           f"⑦ 封板质量：封成比 {fengcheng:.2f}%，10:30前封板占比 {early_ratio:.0f}%",
           (f"⑧ 题材聚焦：{top_hy[0][0]} {top1} 家（占比 {hy_ratio:.0f}%）"
            if top_hy else "⑧ 题材聚焦：无数据"),
           (f"⑨ 题材风口：{stage} · " +
            (f"「{t1['name']}」{t1['n']} 家（占比 {t1['share']:.0f}%，最高 {t1['maxlbc']} 板）"
             if stage not in ("散沙", "退潮") else
             f"最大方向「{t1['name']}」仅 {t1['n']} 家（占比 {t1['share']:.0f}%）")
            if t1 else "⑨ 题材风口：散沙 · 无抱团方向")]

    # ── 结构诊断 ──
    diag = []
    if promo_rate >= 40:
        diag.append("接力意愿强，短线资金敢于做高标，可关注晋级链。")
    elif promo_rate <= 20:
        diag.append("晋级率偏低，资金只做低位不敢接力，高度板风险大。")
    if crash >= 3:
        diag.append(f"⚠️ 昨日涨停今日跌停 {crash} 家，打板环境恶化，隔夜风险高。")
    if zbf >= 35:
        diag.append("炸板率偏高，封板意愿不坚决，盘中冲高回落风险大。")
    if cur_max <= 2 and not broke and zt_now < 40:
        diag.append("高度板断层、资金无主线，典型冰点或退潮特征。")
    if early_ratio >= 30:
        diag.append("早盘封板占比高，资金抢筹坚决，情绪在早盘就点燃。")
    if early_ratio <= 10:
        diag.append("早盘封板稀少，涨停多在尾盘偷袭，说明资金白天不敢出手。")
    if hy_ratio >= 45 or hy3_ratio >= 55:
        diag.append(f"题材高度集中在「{top_hy[0][0]}」，主线明确但注意拥挤度。")
    elif hy3_ratio >= 32 or hy_ratio >= 25:
        diag.append(f"主线初步聚焦在「{top_hy[0][0]}」等方向（TOP3 合计占比 {hy3_ratio:.0f}%），跟随最强方向即可。")
    elif hy_ratio <= 18 and zt_now >= 25:
        _broad_down = (dt_now >= zt_now) or (br and br.get("down") and br.get("up") and br["down"] > br["up"])
        if _broad_down:
            diag.append(f"涨停分散在多个方向、无明确主线，且市场普跌（跌停 {dt_now} 家 vs 涨停 {zt_now} 家），聚焦度不足，多看少动。")
        else:
            diag.append("涨停分散在多个方向、无明确主线，属普涨行情，聚焦度不足。")
    if stage in ("主升", "发酵"):
        diag.append(f"资金正在抱团「{t1['name']}」，题材风口成立，顺势而为优于逆势猜顶。")
    if decay:
        diag.append(f"⚠️ 昨日风口「{decay['name']}」家数 {decay['y']}→{decay['t']}，"
                    f"抱团瓦解，回避该方向高位股。")

    # 近10日逐日涨/跌停家数（前移到 play 之前：周期修正与明日打法都要用）
    detail = {}
    for d in dates[-10:]:
        z = zt_pool(d)
        lb = [x.get("lbc", 1) for x in z]
        detail[d] = {"zt": len(z), "zb": len(zb_pool(d)), "first": lb.count(1),
                     "lianban": len([x for x in lb if x >= 2]),
                     "maxlbc": max(lb) if lb else 0, "dt": len(dt_pool(d))}

    # ── 情绪周期爬梯修正（2026-10-23）──
    # 单日复合分只看"今天"：冰点/退潮后的首日反弹，会被午后的单边赚钱效应冲进高潮带。
    # 10-23 实证：早盘尚是恐慌（涨停19/跌停42），午后反弹复合分冲到 61（高潮带），
    # 但昨日跌停 46>涨停 33、前 3 日连跌——修复日不是高潮日。
    # 周期规则：前 3 个交易日内有恐慌日（跌停≥涨停），或前三日均涨停 <45 家（冰位基数），
    # 单日分数再高也只按「复苏」计（压到 37）。原始分保留 raw_total，压分给原因（ctx）。
    ctx = None
    raw_total = total
    if not veto and total >= 58:
        prev3 = dates[-4:-1]
        zt3 = [detail[d]["zt"] for d in prev3]
        dt3 = [detail[d]["dt"] for d in prev3]
        panic_days = sum(1 for zn, dn in zip(zt3, dt3) if dn >= zn)
        weak_base = sum(zt3) / 3.0 if zt3 else 0.0
        if panic_days >= 1 or weak_base < 45:
            total = min(total, 37)
            ctx = ("近3日尚在恐慌修复期（恐慌日 %d 天、日均涨停 %.0f 家），"
                   "原始分 %d 按「复苏」计，未到高潮"
                   % (panic_days, weak_base, raw_total))
            level = LEVELS[-1]
            for lv in LEVELS:
                if lv[0] <= total < lv[1]:
                    level = lv
                    break

    # ── 明日打法 ──
    play = []
    if total >= 78:
        play.append("情绪透支期：只持最强，不开新仓，不追高。")
    elif total >= 58:
        play.append("主升段：持股为主，主线龙头不轻易下车，可高抛吸低。")
    elif total >= 50:
        play.append("发酵偏暖段：半仓以内低吸主线二线，回调分批买，不追高、不满仓。")
    elif total >= 38:
        play.append("发酵初段：情绪未过半，小仓位试错主线龙头，走弱即撤。")
    elif total >= 18:
        play.append("复苏段：小仓位试错，首板打板优先，不追高标。")
    else:
        play.append("冰点段：空仓为主，等首板出现/放量信号再动手。")
    if promo_rate >= 40:
        play.append("晋级率高 → 可参与 N 板接力（只做晋级率高的板块）。")
    elif promo_rate <= 20:
        play.append("晋级率低 → 回避高位连板，只做首板。")
    if crash >= 3:
        play.append("有跌停断层 → 隔夜持仓减半，忌重仓过夜。")
    if s_seal < 35:
        play.append("封板质量弱 → 不追一字/秒板，等换手充分再介入。")
    elif s_seal >= 70:
        play.append("封板质量好 → 可适度参与打板，优先早盘封板品种。")
    if t1 and stage in ("主升", "发酵"):
        play.append(f"题材风口 → 主力抱团「{t1['name']}」：要么跟抱团资金做龙头（控制仓位，龙头断板即离场），"
                    f"要么看高做低做低位挖掘（同题材首板/二板）。")

    return {
        "date": today, "date_h": f"{today[:4]}-{today[4:6]}-{today[6:]}",
        "total": total, "level": level[2], "icon": level[3], "color": level[4],
        "advice": level[5],
        "veto": veto, "ctx": ctx, "raw_total": raw_total,
        "scores": scores,
        "core4": ["涨停家数", "赚钱效应", "资金活跃度", "连板高度"],
        "extra4": ["晋级效率", "恐慌程度", "封板质量", "题材聚焦"],
        "signals": sig, "diag": diag, "play": play,
        "detail": detail, "zt_series": zt_series,
        "ladder": [{"lb": k, "n": v} for k, v in sorted(ladder.items(), reverse=True)],
        "promo": promo,
        "top_hy": [{"name": n, "n": c} for n, c in top_hy],
        "themes": themes_out,
        "metrics": {
            "zt": zt_now, "zb": zb_now, "dt": dt_now, "zbf_rate": round(zbf, 1),
            "ret_avg": round(ret_avg, 2) if ret_avg is not None else None,
            "ret_up": round(ret_up * 100) if ret_up is not None else None,
            "ret_med": round(ret_med, 2) if ret_med is not None else None,
            "ret_med": round(ret_med, 2) if ret_med is not None else None,
            "lhb_yi": round(lhb_now / 1e8, 1), "lhb_ref": _fmt(lhb_ref), "cur_max": cur_max,
            "pressure": pressure, "broke": broke, "first": lbcs.count(1),
            "lianban": lianban_cnt, "zt_ma5": round(zt_ma5, 1),
            "zt_trend": zt_trend, "lhb_trend": lhb_trend,
            "promo_rate": round(promo_rate, 1), "crash": crash,
            "dt_ratio": round(dt_ratio, 1), "fengcheng": round(fengcheng, 2),
            "early_ratio": round(early_ratio), "hy_ratio": round(hy_ratio, 1),
            "hy3_ratio": round(hy3_ratio, 1),
            "amt_yi": (mv["amt_yi"] if mv else None),
            "amt_sh": (mv["amt_sh"] if mv else None),
            "amt_sz": (mv["amt_sz"] if mv else None),
            "vol_series": ([round(v) for v in vol_series] if mv else []),
            "vol_dates": vol_dates, "vol_chg": round(vol_chg, 1),
            "vol_word": vol_word, "vol_pro": bool(mv and mv["pro_rate"]),
            "up": (br["up"] if br else None), "down": (br["down"] if br else None),
            "flat": (br["flat"] if br else None),
            "updown_ratio": (br["ratio"] if br else None),
            "strong": (br["strong"] if br else None),
            "weak": (br["weak"] if br else None),
            "s_breadth": (round(s_breadth) if s_breadth is not None else None),
            "s_lbq": round(s_lbq), "lad_health": lad_health,
        },
        "fund": mv,
        "news": load_news(),
    }


def render(a):
    L = ["\n" + "=" * 64, f"  斩势猎金作战系统 v2.0   {a['date_h']}", "=" * 64,
         f"  {a['icon']}  综合情绪分  {a['total']}/100  →  【{a['level']}】",
         "  " + "█" * (a["total"] // 5) + "░" * (20 - a["total"] // 5),
         "\n  ── 四看（原始） ──"]
    for k in a["core4"]:
        v = a["scores"][k]
        L.append(f"    {k:6s} {v:3d}/100  {'█'*(v//10)}{'░'*(10-v//10)}")
    L.append("  ── 四维（新增） ──")
    for k in a["extra4"]:
        v = a["scores"][k]
        L.append(f"    {k:6s} {v:3d}/100  {'█'*(v//10)}{'░'*(10-v//10)}")
    L.append("\n  ── 信号解读 ──")
    L += [f"    {s}" for s in a["signals"]]
    if a["diag"]:
        L.append("\n  ── 结构诊断 ──")
        L += [f"    · {d}" for d in a["diag"]]
    L.append("\n  ── 操作建议 ──")
    L += [f"    · {p}" for p in a["play"]]
    L.append(f"    {a['advice']}")
    L.append("\n  ── 连板梯队 ──")
    L.append("    " + " ".join(f"{x['lb']}板×{x['n']}" for x in a["ladder"]))
    th = a.get("themes") or {}
    if th.get("top"):
        L.append("\n  ── 题材风口（抱团方向） ──")
        L.append(f"    阶段：{th['stage']}  {th['stage_desc']}")
        for t in th["top"]:
            pr = f"{t['promo']:.0f}%" if t["promo"] is not None else "-"
            L.append(f"    {t['name']:8s} {t['n']:3d} 家  占比 {t['share']:4.1f}%  "
                     f"最高 {t['maxlbc']} 板  晋级 {pr}  风口分 {t['score']}")
        if th.get("decay"):
            dc = th["decay"]
            L.append(f"    ⚠️ 退潮：{dc['name']} {dc['y']}→{dc['t']} 家")
    L.append("=" * 64 + "\n")
    return "\n".join(L)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    try:
        res = analyze()
    except Exception as e:
        import traceback
        print(f"[错误] {type(e).__name__}: {e}")
        traceback.print_exc()
        sys.exit(1)
    print(json.dumps(res, ensure_ascii=False, indent=2) if args.json else render(res))