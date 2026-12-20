# -*- coding: utf-8 -*-
"""qingxu 消息面 · AI 语义研判层（移植自 yanming.site/radar「新闻照妖镜」研判内核）

设计要点（2026-11-11）：
- 复用照妖镜同一套免费模型与密钥：从 /opt/mirror/mirror.env 运行时读取，
  **密钥绝不硬编码、绝不打印**；模型为 glm-4.6v-flash（智谱免费）。
- 研判内核照搬照妖镜：三层传导链（政策/事件→行业供需→公司订单利润）、
  五级证据强度、盘面事实与消息方向分开、A股预期先行、不臆造。
- 离线批量研判：由 refresh_news.py 在每交易日 8:30 定时调用，结果落进
  news_briefing.json；学员打开页面只读 JSON，零等待、零额外请求。
- 结果按「标题+正文」哈希落盘缓存，重复运行不重复消耗模型调用。
- 任何异常/密钥缺失/返回不完整 → 返回 None，由 refresh_news.py 回退
  到原关键词规则引擎，保证消息面永不空榜。
"""

import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.request

# 密钥文件：环境变量优先 → 仓库内 mirror.env（本地自备，已 gitignore）→ 服务器旧路径兜底
# 密钥绝不硬编码；缺文件时本模块返回 None，由规则引擎兜底。
_LOCAL_ENV = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mirror.env")
ENV_FILE = os.environ.get("QINGXU_AI_ENV") or (
    _LOCAL_ENV if os.path.exists(_LOCAL_ENV) else "/opt/mirror/mirror.env")
CACHE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "news_ai_cache.json")
CACHE_MAX = 2000
BATCH = 6                 # 每批条数（稳定文本模型，少调用、省成本）
TEXT_LIMIT = 420          # 每条正文送入模型的字数（标题+导语足够定方向）
RETRY = 1                 # 批次内重试次数；429 走指数退避
TIMEOUT = 60
DAILY_CALL_CAP = 60       # 每日模型调用硬上限（正常约 5~10 次/天，防异常烧钱）
USAGE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "news_ai_usage.json")
DIRS = ("warm", "cold", "neutral")
LV_NAME = {5: "硬逻辑", 4: "政策驱动", 3: "供需传导", 2: "历史映射", 1: "题材联想"}
MODEL_NAME = ""   # 最近一次研判所用模型（供 refresh_news 写入 JSON 标识）

SYSTEM_PROMPT = """你是「消息面研判官」，沿用「新闻照妖镜」的研判内核，服务对象是普通散户学员。

【任务】逐条判定财经资讯对 A 股 / 相关板块的方向，并给证据强度与一句理由。只依据给定文字判断，不臆造数据、公司名、政策文件；不荐股、不给买卖点、不预测涨跌。

【三层传导链】政策/事件 → 行业供需 → 公司订单利润。先看事件落在哪一环；链没落地就如实写成「预期/情绪」，不能写成已兑现的业绩。
【五级证据强度】两级之间取更保守一档：
- 第5级 硬逻辑：文件、订单、利润全部落地
- 第4级 政策驱动：文件是真的，钱在路上
- 第3级 供需传导：行业需求扩张/涨价/资金进场，订单还没到公司
- 第2级 历史映射：老剧本重演，偏情绪记忆
- 第1级 纯题材联想：只沾概念、无公开硬逻辑

【方向口径】
- warm 偏暖：政策落地、资金进场（涨停/净申购/主力吸筹）、板块大涨、产品或订单落地、业绩高增、经贸摩擦降级、产业景气验证等对 A 股或相关板块构成正面催化。
- cold 偏冷：监管立案/处罚、股东减持/解禁、业绩亏损预亏、指数大跌、货币收紧（加息/放鹰）、冲突升级、需求下滑等构成负面压制。
- neutral 中性：①汇编/日程/盘点/日历/早报类（一篇拼多条不同新闻，整体无方向）；②无新增冲击的平稳推进、例行数据披露；③降温表态（「没必要/暂缓军事行动」说的是不打仗，不是利空）；④盘面事实与消息方向不一致、或证据不足以定方向。

【关键纠偏 · 必须遵守】
1. 不许靠关键词词频定方向。出现「风险警示/亏损/制裁/破产」等词，但语境是回顾、撤销、降温、汇编或表态，都不是利空。
2. 消息方向与盘面表现分开说：板块已经大涨不改变消息本身偏暖，但理由里要点明「资金已抢跑」；不要因为涨过了就改判中性。
3. A股预期先行：即便传导链尚未落到公司利润，明确的政策/产品/资金催化仍应判偏暖，用证据强度体现成色，不要一律塞进中性。
4. 明显偏暖的产业新闻（新品发布、板块涨停、龙头营收预期上修、IPO 路演）必须判 warm；只对真正无方向或证据不足的判 neutral。宁可判准，不要为了保守什么都不判。
5. 标题出现「利好 / 集体拉升 / 涨停潮 / 需求爆棚 / 营收大增 / 业绩倍增 / 订单旺盛 / 主力吸筹 / 重要突破」等明确正面事实词时判 warm；除非整篇是回顾、疑问或警惕语气（如「能否打破次日必跌魔咒」）。「A股突发！午后集体拉升！两大利好奔袭」这类是典型偏暖，不许判中性。

【结论 why】22~38 字，一句话：点明方向 + 传导链落在哪一环 + 证据成色。必须与 dir 同向：warm 不写利空话术，cold 不写利好话术，neutral 明确写「无明确方向/仅作备忘」。
【输出】严格只输出 JSON 数组，不要任何解释、不要 markdown 代码块。每条：
{"i":序号,"dir":"warm|cold|neutral","lv":1-5,"why":"一句话结论"}

【示范】
- 「腾讯鹅次元亮相！游戏多股涨停主力吸筹」→ warm / 3 / AI新品落地＋游戏板块涨停潮，资金已进场，属供需传导
- 「Anthropic启动IPO路演 高盛预测2030年营收6850亿美元」→ warm / 3 / 海外AI龙头营收预期上修，验证算力需求景气，映射A股产业链
- 「离岸信托收益征税平稳有序推进」→ neutral / 4 / 征管过渡期平稳结束，无新增市场冲击，仅作政策备忘
- 「美国务卿：没必要对伊朗开展大规模军事行动」→ neutral / 4 / 冲突未升级属降温表态，不是利空，避险情绪暂缓
- 「11月11日投资日历」「四大证券报头版头条精华摘要」→ neutral / 1 / 汇编日程多篇拼接，无统一方向，仅作信息备忘
- 「美联储12月加息板上钉钉」→ cold / 4 / 货币收紧压制风险偏好，流动性预期转弱
- 「XX医疗因信披违规被证监会立案调查」→ cold / 5 / 监管风险落地，公司基本面承压
- 「XX科技：控股股东拟减持不超过3%股份」→ cold / 5 / 股东减持带来直接抛压，短期回避
"""

# 提示词版本：方法论或示范一改，旧缓存自动失效，避免"过度保守"的旧判定一直复用
PROMPT_VER = hashlib.md5(SYSTEM_PROMPT.encode("utf-8")).hexdigest()[:8]

# 结论与档位明显打架时，用通用点评替换（延续 refresh_news.py 的方向一致性要求）
WARM_FORBID = ("利空", "抛压", "回避", "业绩雷", "监管风险", "承压")
COLD_FORBID = ("利好", "提振", "抢筹", "净申购", "受益", "走强")
GENERIC = {
    "warm": "消息面偏暖，留意相关板块联动效应",
    "cold": "利空扰动，留意相关板块短期承压",
    "neutral": "中性信息，暂无明确利好或利空方向，仅作盘面备忘",
}


def _load_env():
    """从照妖镜 env 文件读配置（不打印密钥）。失败返回空字典。"""
    cfg = {}
    try:
        with open(ENV_FILE, encoding="utf-8") as f:
            for line in f:
                m = re.match(r"^\s*([A-Z_0-9]+)\s*=\s*(.*?)\s*$", line)
                if m and not line.lstrip().startswith("#"):
                    cfg[m.group(1)] = m.group(2).strip().strip('"').strip("'")
    except Exception:
        return {}
    # 只复用照妖镜的密钥与网关，模型另选：qingxu 是纯文本批量研判，
    # 实测 glm-4-air 方向准确率 6/6 且不限流；免费 glm-4-flash 仅 3/6 且串号，
    # 视觉模型 glm-4.6v-flash 全站 429。可用 QINGXU_AI_MODEL 环境变量覆盖。
    return {
        "key": cfg.get("ANALYZER_API_KEY", ""),
        "base": (cfg.get("ANALYZER_BASE_URL") or "https://open.bigmodel.cn/api/paas/v4").rstrip("/"),
        "model": os.environ.get("QINGXU_AI_MODEL") or "glm-4-air",
    }


class DailyCapExceeded(Exception):
    pass


def _bump_usage():
    """每日调用计数（硬上限）。异常情况下也不会无限烧模型调用。"""
    today = time.strftime("%Y-%m-%d")
    try:
        with open(USAGE_FILE, encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict):
            d = {}
    except Exception:
        d = {}
    cur = int(d.get(today, 0))
    if cur >= DAILY_CALL_CAP:
        raise DailyCapExceeded()
    tmp = USAGE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({today: cur + 1}, f)
    os.replace(tmp, USAGE_FILE)


def _key(it):
    # 绑定提示词版本 + 模型名：方法论或模型一换，旧判定自动失效重判
    raw = (PROMPT_VER + "|" + MODEL_NAME + "|" + it.get("title", "") + "|" +
           it.get("text", "")[:200]).encode("utf-8", "ignore")
    return hashlib.md5(raw).hexdigest()[:16]


def _load_cache():
    try:
        with open(CACHE_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_cache(cache):
    try:
        if len(cache) > CACHE_MAX:
            cache = dict(list(cache.items())[-CACHE_MAX:])
        tmp = CACHE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)
        os.replace(tmp, CACHE_FILE)
    except Exception:
        pass


def _sanitize(r):
    """校验模型返回：档位合法、结论与方向同向、证据级合法。"""
    if not isinstance(r, dict):
        return None
    d = r.get("dir")
    if d not in DIRS:
        return None
    try:
        lv = int(r.get("lv", 0))
    except Exception:
        lv = 0
    if lv not in LV_NAME:
        lv = 3 if d != "neutral" else 1
    why = re.sub(r"\s+", "", str(r.get("why") or "")).strip()
    bad = WARM_FORBID if d == "warm" else (COLD_FORBID if d == "cold" else ())
    if len(why) < 8 or any(w in why for w in bad):
        why = GENERIC[d]
    else:
        why = why[:60]
    return {"dir": d, "lv": lv, "why": why, "lv_name": LV_NAME[lv]}


def _extract_array(text):
    """从模型输出里稳健抠出 JSON 数组（容忍代码块/前后客套话）。"""
    t = (text or "").strip()
    m = re.search(r"```(?:json)?\s*([\s\S]*?)```", t)
    if m:
        t = m.group(1).strip()
    i, j = t.find("["), t.rfind("]")
    if i >= 0 and j > i:
        try:
            arr = json.loads(t[i:j + 1])
            if isinstance(arr, list):
                return arr
        except Exception:
            pass
    # 退路：逐个抠 {"i":...} 对象
    objs = re.findall(r"\{[^{}]*?\}", t)
    arr = []
    for o in objs:
        try:
            d = json.loads(o)
            if isinstance(d, dict) and "i" in d:
                arr.append(d)
        except Exception:
            continue
    return arr or None


def _call(cfg, messages, max_tokens=2048):
    _bump_usage()
    body = {
        "model": cfg["model"],
        "messages": messages,
        "temperature": 0.1,
        "max_tokens": max_tokens,
    }
    req = urllib.request.Request(
        cfg["base"] + "/chat/completions",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + cfg["key"]},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    c = data["choices"][0]["message"]["content"]
    if isinstance(c, list):
        c = "".join(x.get("text", "") for x in c if isinstance(x, dict))
    return c or ""


def _judge_batch(cfg, chunk, verbose=False, retry=None):
    """一次研判一批，返回 {全局序号: 判定}；失败返回 None。
    智谱免费模型会返回 429「该模型当前访问量过大」，按指数退避重试。"""
    tries = RETRY if retry is None else retry
    valid_idx = {idx for idx, _it, _k in chunk}
    lines = ["请逐条研判以下 %d 条财经资讯，严格只输出 JSON 数组，不要解释。\n" % len(chunk)]
    for idx, it, _k in chunk:
        title = re.sub(r"\s+", " ", it.get("title", ""))[:90]
        text = re.sub(r"\s+", " ", it.get("text", ""))[:TEXT_LIMIT]
        lines.append("[%d] 标题：%s\n    正文：%s" % (idx, title, text))
    user = "\n".join(lines)
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": [{"type": "text", "text": user}]},
    ]
    for attempt in range(tries + 1):
        try:
            raw = _call(cfg, messages)
            arr = _extract_array(raw)
            if arr:
                out = {}
                for r in arr:
                    try:
                        idx = int(r.get("i"))
                    except Exception:
                        continue
                    s = _sanitize(r)
                    if s and idx in valid_idx:   # 过滤模型串号/越界编号
                        out[idx] = s
                if out:
                    return out
            if verbose:
                print("    [ai] 第%d批返回无法解析" % (attempt + 1))
        except urllib.error.HTTPError as e:
            code = getattr(e, "code", 0)
            if verbose:
                print("    [ai] 第%d批 HTTP %d（模型繁忙限流）" % (attempt + 1, code))
            if attempt < tries:
                time.sleep(7 * (attempt + 1) if code == 429 else 2)
                continue
        except DailyCapExceeded:
            if verbose:
                print("    [ai] 达到每日调用上限，剩余条目走规则兜底")
            break
        except Exception as e:
            if verbose:
                print("    [ai] 第%d批调用失败: %s" % (attempt + 1, type(e).__name__))
            # 不回显密钥或完整报错体
        if attempt < tries:
            time.sleep(2)
    return None


def ai_classify(items, verbose=False):
    """主入口。items: [{'title','text',...}] → {1-based 序号: 判定}，失败返回 None。

    结果带缓存：同标题+正文不重复调模型。部分条目失败时保留成功部分，
    其余由调用方（refresh_news.classify）自动回退关键词规则引擎。
    """
    global MODEL_NAME
    cfg = _load_env()
    if not cfg.get("key"):
        if verbose:
            print("    [ai] 未读到模型密钥，回退规则引擎")
        return None
    MODEL_NAME = cfg["model"]
    cache = _load_cache()
    out, todo = {}, []
    for idx, it in enumerate(items, 1):
        k = _key(it)
        hit = cache.get(k)
        if isinstance(hit, dict) and hit.get("dir") in DIRS:
            out[idx] = hit
        else:
            todo.append((idx, it, k))
    if todo:
        if verbose:
            print("    [ai] 缓存命中 %d 条，需研判 %d 条（模型 %s）" %
                  (len(out), len(todo), cfg["model"]))
        for b in range(0, len(todo), BATCH):
            chunk = todo[b:b + BATCH]
            res = _judge_batch(cfg, chunk, verbose)
            if res:
                for idx, _it, k in chunk:
                    if idx in res:
                        out[idx] = res[idx]
                        cache[k] = res[idx]
            time.sleep(0.6)
        # 第二轮：限流是瞬时的，把批次失败的条目拆成单条小请求补齐
        remain = [(idx, it, k) for idx, it, k in todo if idx not in out]
        if remain:
            if verbose:
                print("    [ai] 第二轮单条补齐 %d 条" % len(remain))
            time.sleep(12)
            for one in remain:
                res = _judge_batch(cfg, [one], verbose, retry=0)
                if res and one[0] in res:
                    out[one[0]] = res[one[0]]
                    cache[one[2]] = res[one[0]]
                time.sleep(1.2)
        _save_cache(cache)
    return out or None


if __name__ == "__main__":
    # 自测：不联网，只验证模块可加载与净化逻辑
    print("module ok |", _sanitize({"i": 1, "dir": "warm", "lv": 3,
                                   "why": "新品落地带动板块涨停，资金进场"}))
