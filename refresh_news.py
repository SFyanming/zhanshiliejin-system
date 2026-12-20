#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
斩势猎金作战系统 · 重大消息面 每日自动刷新（v2）
================================================
v2 变更：
- 不再截断消息文本，保留完整内容。
- 每条消息附规则化「点评」（确定性主题规则，不依赖 AI、不虚构结论）。
- 关键内容自动涂红加粗：命中关键词、公司主体名、关键数值（%/基点/亿/欧元等）。
- JSON 结构：warm/cold 由字符串数组升级为 [{"t": 富文本, "c": 点评}]（前端已做兼容）。

数据源：东方财富「财经早餐」（稳定、无需 JS 渲染）
分类：确定性关键词规则引擎（固定短语优先 + 利好/利空词库 + 否定/利好前缀反转）
产物：/data/qingxu/news_briefing.json  （引擎 load_news() 直接读取）

设计要点：
- 当天财经早餐优先；若当日尚未发布，回退到最近一期并显式标注。
- 正文提取失败时【保留旧 JSON、不覆盖】，避免看板出现空壳。
- 非工作日（周六/周日）直接跳过（cron 已限定 1-5，双保险）。
- 不依赖任何外部 LLM / API key，纯 requests + 正则，服务器 24h 在线即可。

cron（周一至周五 08:30）：
30 8 * * 1-5 /usr/bin/python3 /data/qingxu/refresh_news.py >> /data/qingxu/refresh_news.log 2>&1
"""
import os
import re
import sys
import json
import datetime
import requests

HDR = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
BASE = "/data/qingxu"
OUT = os.path.join(BASE, "news_briefing.json")

# ---------------------------------------------------------------------------
# 1) 固定短语（高权重，优先匹配，避免被单字/双字词库拆错）
# ---------------------------------------------------------------------------
PHRASE_WARM = [
    "降低关税", "减免关税", "取消关税", "下调关税", "调降关税",
    "放宽准入", "放宽限制", "松绑", "政策利好", "业绩预增",
    "净利润增长", "营收增长", "订单饱满", "大额中标", "回购股份",
    "增持计划", "并购重组", "降准降息", "稳经济", "促消费", "稳增长",
]
PHRASE_COLD = [
    "加征关税", "提高关税", "关税壁垒", "贸易摩擦", "贸易战",
    "地缘冲突", "地缘紧张", "收紧货币", "货币收紧", "监管处罚",
    "业绩变脸", "业绩亏损", "大幅减值", "商誉减值", "立案调查",
    "退市风险", "评级下调", "风险警示", "制裁升级", "出口管制",
]

# 2) 利好 / 利空 关键词库（词组优先；命中 +2 / -2）
WARM_WORDS = [
    "降准", "降息", "宽松", "放水", "增持", "回购", "利好", "超预期", "大幅增长", "大增",
    "上调", "上调评级", "获批", "中标", "大单", "大额订单", "订单", "扩产", "政策扶持",
    "政策支持", "注入", "扭亏", "高分红", "举牌", "并购", "重组", "签约",
    "重大突破", "创新高", "历史新高", "净流入", "放量上涨", "加码", "提速", "复苏", "回暖",
    "扩容", "正式落地", "开工", "投产", "盈利", "机构看好", "北上资金", "加仓",
    "减免", "补贴", "规划落地", "纲要", "实施方案",
    # 2026-11-09 补：抗跌/防御/政策呵护类正面词（此前全部缺失，导致正面选题被打成利空）
    "抗跌", "韧性", "稳市", "提振", "低估值", "性价比", "绩优",
]
COLD_WORDS = [
    "加息", "收紧", "减持", "利空", "暴雷", "爆雷", "立案", "退市", "制裁", "关税",
    "下滑", "亏损", "违约", "诉讼", "停产", "召回", "做空",
    "沽空", "评级下调", "风险警示", "警示", "冻结", "查封", "处罚", "暂停", "推迟",
    "裁员", "破产", "不及预期", "踩雷", "黑天鹅", "冲突升级", "脱钩", "下调评级",
    "下调盈利预测", "调查", "问询", "监管", "限购", "限价", "风险提示", "承压",
    "净流出", "放量下跌", "破发", "破净", "资金撤离", "撤离", "抛售",
]
# 强利空词（高权重 -3，确保进入偏冷列表）
STRONG_COLD = ["暴跌", "大跌", "重挫", "重跌", "跳水", "崩盘", "闪崩", "跌停"]

# 3) 弱信号词（权重 ±1，只微调，不单独成条）
WEAK_WARM = ["明确", "兑现", "落地", "确认", "达成"]
WEAK_COLD = ["不确定性", "尚不确定", "存疑", "谨慎", "待观察", "隐忧", "压力"]

# 3.4) 大盘指数播报（强冷 -5 固定修正）：指数下跌是全天方向，
#      局部板块"逆势走强"只是结构现象，不允许翻转整体判向
IDX_DOWN_RE = re.compile(
    r"(沪指|深成指|创业板指|科创综指|北证50|三大指数|大盘|沪深两市|两市)[^。；]{0,8}"
    r"(下跌|下挫|走低|跌超|大跌|重挫)")

# 3.5) 标题专用强信号词（权重 ±3，只作用于标题，纠正摘要负面词淹没标题方向）
TITLE_WARM = ["积极信号", "绝地反击", "逆势", "反弹", "拉升", "回应", "未变", "经营正常",
              "获资金", "加仓", "净申购", "看好", "看多", "企稳", "走强",
              # 2026-11-09 补：防御/政策类标题暖词
              "抗跌", "低估值", "性价比", "稳市", "绩优"]
TITLE_COLD = ["暴跌", "重挫", "大跌", "抛售", "熊市", "回调", "领跌", "下挫", "蒸发",
              "恐慌", "低开", "亏损", "警示",
              # 2026-11-09 补：个股实质利空的标题词（标题出现即定冷，防正文单词不够档）
              "减持", "预亏", "退市", "立案", "处罚", "问询", "质押", "违约", "解禁", "利空"]

# 3.6) 冷词语境防护（2026-11-09）：冷词命中附近出现"制度性描述"搭配时不计分——
#      如"资本市场监管部门""完善监管体系"是机构/制度描述而非处罚事件
COLD_GUARD_RE = re.compile(r"(部门|制度|体系|机制|框架|完善|构建|加强|推进|改革|建设)")

# ── 2026-11-11 v4：只收典型方向 + 增设中性档 ──────────────────────────
# 用户指出：头版头条摘要、投资日历这类"汇编/日程"消息拼了多条不同新闻，
# 冷暖词密集命中纯属统计假象，不能定方向；"没必要开展军事行动"是降温不是利空。
# 规则引擎只配做粗筛，故改为：类型豁免 + 语义反转 + 标题方向硬门槛，三层收敛，
# 证据不足的一律进黄色中性榜，宁可少收也不武断。
COMPILATION_RE = re.compile(
    r"(头版头条|精华摘要|内容精华|投资日历|财经早餐|每日早报|早报|晚报|复盘|"
    r"要闻精选|公告精选|早知道|一览|速览|必读|集锦|汇总|盘点|日程|日历|十大)")
# 结构化条目（（9）（10）（11））也是日程/清单类特征
STRUCT_ITEM_RE = re.compile(r"[（(]\s*\d{1,2}\s*[)）]")
# 冲突降级语义：不/没必要/暂缓 + 军事行动类 → 说的是"不打仗"
DEESCALATION_RE = re.compile(
    r"(没必要|无需|不必|不打算|暂缓|暂不|不恢复|无意|不立即|避免|停止|放弃|不发动)"
    r"[^。；]{0,24}(军事|战争|开战|打击|冲突|动武|武力)")
# 经贸降级（摩擦缓和）特例，仍属典型偏暖
TRADE_EASE_RE = re.compile(r"暂停[^。；]{0,16}(加征关税|港务费)")
# 标题方向证据词（比打分词库更全，只用于"是不是典型方向消息"的准入判断）
TITLE_DIR_WARM = [
    "涨停","暴涨","大涨","拉升","反弹","突破","中标","获批","签约","增持","回购",
    "分红","超预期","创新高","新高","减税","降准","降息","稳市","提振","扶持",
    "支持","政策利好","落地","量产","订单","预增","扭亏","净申购","加仓","看好",
    "看多","企稳","走强","抗跌","低估值","性价比","绩优","韧性","逆势","回暖",
    "松绑","放宽","取消","大礼包","涨价","扩产","获批上市","获批注册","业绩预增",
    # 2026-11-11 全量明细补：指数/板块动作的正面表达
    "收涨","涨超","爆发","暴走","走高","翻红","利好","转强","抢筹","高增","倍增",
    "业绩倍增","上调指引","上调全年","转机","回来了","深V","集体拉升","需求爆棚",
    "重要突破","延续高增长","净流入","封板","涨逾","涨超3%","创新高",
]
TITLE_DIR_COLD = [
    "暴跌","大跌","重挫","跳水","闪崩","崩盘","跌停","抛售","熊市","回调","领跌",
    "下挫","蒸发","恐慌","低开","亏损","预亏","警示","风险警示","减持","解禁",
    "退市","立案","处罚","问询","质押","违约","利空","暴雷","爆雷","破产","被查",
    "调查","下滑","不及预期","下调","砍单","价格战","开战","军事打击","加征关税",
    "冲突升级","停牌","召回","事故","黑天鹅","净流出","资金撤离","承压","失守",
    "破发","破净","裁员","停产","冻结","查封","评级下调","变脸","退市风险",
    # 2026-11-11 全量明细补：货币/市场动作的负面表达
    "加息","放鹰","三连加","跌逾","跌超","收跌","跌逾百点","放跌","必跌","魔咒",
    "加征","制裁升级","下滑","走弱","转弱","回吐","杀跌","失守",
]
GENERIC_NEUTRAL = "中性信息，暂无明确利好或利空方向，仅作盘面备忘"
# 2026-11-11 v5：AI 研判未覆盖某条时才启用的「事实证据」放宽。
# 只认已发生的事实（涨停/吸筹/订单/营收大增…），不认情绪词；须命中≥2项、
# 且标题无冷方向词、无警惕/疑问语气，避免退回"单词频定方向"的老毛病。
FACT_WARM = ["涨停", "大涨", "涨超", "集体拉升", "拉升", "集体暴走", "需求爆棚",
             "营收大增", "业绩倍增", "订单旺盛", "主力吸筹", "抢筹", "涨价",
             "重要突破", "转强", "净申购", "上调全年指引", "获批", "两大利好", "走强"]
NEG_TONE_RE = re.compile(r"魔咒|必跌|能否|警惕|风险|退潮|回落|杀跌|迷雾|质疑|调查|为何")
COMPILE_COMMENT = "资讯汇总 / 日程提示，仅作信息备忘，不作为方向判断"
DEESC_COMMENT = "冲突未升级，避险情绪暂缓，暂按中性观察"

# 4) 否定词 / 利好前缀（作用在利空词前的 5 字窗口内）
NEG_RE = re.compile(r"(未|不|无|没|否|暂缓|暂不|尚未)")
BULL_RE = re.compile(r"(降低|下调|取消|放宽|放开|缩减|减少|减免|松绑|暂停|缓和)")

# ---------------------------------------------------------------------------
# 5) 主题点评规则（确定性，不依赖 AI；按顺序命中，最多叠加 2 条）
# ---------------------------------------------------------------------------
THEME_COMMENTS = [
    (["沪指下跌", "深成指下跌", "创业板指下跌", "创业板跌", "沪指跌", "大盘普跌", "全线下跌", "下跌个股"],
     "大盘普跌，防守为先：控仓位、不追高，逆势板块仅观察"),
    # 2026-11-09 补：政策呵护 / 防御蓝筹主题（此前缺规则，国常会稳市、抗跌蓝筹类只能落通用模板）
    # 负向规则置顶：负向新闻标题常含"证监会/资本市场/业绩"等中性词，必须先拦截
    (["立案", "调查", "问询函", "警示函", "处罚", "警示"], "监管风险落地前先回避，等靴子落地再研判"),
    (["减持", "解禁"], "股东减持/解禁带来抛压，短期回避相关标的"),
    (["预亏", "亏损", "业绩变脸", "业绩下滑", "净利润下滑"], "业绩雷风险，此类标的先回避，等利空落地再研判"),
    (["国常会", "稳市", "资本市场", "多部门", "政策部署"],
     "政策端呵护市场信号明确，制度利好风险偏好修复"),
    (["抗跌", "蓝筹", "低估值", "绩优", "防御"],
     "防御属性获资金关注，低位蓝筹可作组合压舱石"),
    (["净申购", "ETF净申购", "股票型ETF"],
     "增量资金借道ETF入场，跟踪资金持续性与板块联动"),
    (["抢筹", "主力吸筹", "融资客", "资金加仓"],
     "资金抢筹迹象明显，留意板块联动与量能延续"),
    (["并购重组", "并购", "重组", "专题会"], "并购重组题材获政策端背书，利好券商与重组预期标的"),
    (["签约", "供货", "订单", "中标", "大单", "采购"], "订单落地业绩确定性增强，可沿供应链同环节挖掘"),
    (["锂", "电池", "储能"], "锂电产业链催化，关注材料环节量价兑现"),
    (["燃料电池", "碳捕集", "氢能"], "新能源项目落地，出海逻辑强化"),
    (["暂停加征", "暂停实施", "港务费", "经贸磋商", "关税豁免", "缓和"],
     "中美经贸摩擦降级，利好出口链与航运板块情绪修复"),
    (["关税", "降税", "贸易", "准入"], "关税与贸易博弈仍是核心变量，出口链情绪随消息波动"),
    (["加息", "收紧", "基点", "利率"], "海外货币收紧压制风险偏好，留意资金面传导"),
    (["纳指", "美股", "道琼斯", "标普", "亚太", "KOSPI", "日经", "韩国", "恐慌"],
     "海外市场巨震，关注情绪面对A股开盘的传导"),
    (["AI", "半导体", "芯片", "英伟达", "算力", "费城"], "AI产业链波动放大，高位分支注意情绪传导节奏"),
    (["美债", "收益率", "国债"], "美债收益率牵动全球估值，成长股分母端承压"),
    (["反倾销", "反补贴"], "反倾销延续保护国内产能，利好相关品种价格修复"),
    (["业绩", "预增", "净利润", "扭亏", "增长", "盈利"], "业绩边际改善，基本面驱动资金或提前布局"),
    (["降准", "降息", "宽松"], "流动性宽松预期升温，利好成长风格"),
    (["回购", "增持", "举牌"], "产业资本真金白银表态，底部信号参考价值高"),
]
# 负向点评命中后不再叠加其他主题点评（防"业绩雷风险；业绩边际改善"自相矛盾）
NEG_COMMENTS = {
    "大盘普跌，防守为先：控仓位、不追高，逆势板块仅观察",
    "股东减持/解禁带来抛压，短期回避相关标的",
    "业绩雷风险，此类标的先回避，等利空落地再研判",
    "监管风险落地前先回避，等靴子落地再研判",
}
GENERIC_WARM = "消息面偏暖，留意相关板块联动效应"
GENERIC_COLD = "利空扰动，留意相关板块短期承压"
# 2026-11-11：标题压倒性规则可能把正文负分的消息判进偏暖榜，
# 点评不能再按原始 sc 套冷模板。按档位过滤相反语气的主题规则。
COLD_TONED = NEG_COMMENTS | {
    "海外货币收紧压制风险偏好，留意资金面传导",
    "海外市场巨震，关注情绪面对A股开盘的传导",
    "AI产业链波动放大，高位分支注意情绪传导节奏",
    "美债收益率牵动全球估值，成长股分母端承压",
    "关税与贸易博弈仍是核心变量，出口链情绪随消息波动",
    GENERIC_COLD,
}
WARM_TONED = {
    "政策端呵护市场信号明确，制度利好风险偏好修复",
    "防御属性获资金关注，低位蓝筹可作组合压舱石",
    "并购重组题材获政策端背书，利好券商与重组预期标的",
    "订单落地业绩确定性增强，可沿供应链同环节挖掘",
    "锂电产业链催化，关注材料环节量价兑现",
    "新能源项目落地，出海逻辑强化",
    "中美经贸摩擦降级，利好出口链与航运板块情绪修复",
    "反倾销延续保护国内产能，利好相关品种价格修复",
    "业绩边际改善，基本面驱动资金或提前布局",
    "流动性宽松预期升温，利好成长风格",
    "产业资本真金白银表态，底部信号参考价值高",
    "增量资金借道ETF入场，跟踪资金持续性与板块联动",
    "资金抢筹迹象明显，留意板块联动与量能延续",
    GENERIC_WARM,
}
# 经贸降级命中即止，不再叠加"关税博弈仍是核心变量"这类冲淡结论的规则
EXCLUSIVE_COMMENTS = {"中美经贸摩擦降级，利好出口链与航运板块情绪修复"}

# 关键数值高亮正则（%/基点/亿/万/欧元/兆瓦等）
NUM_RE = re.compile(r"[\d,.]+(?:%|个基点|基点|亿美元|亿元|亿|万美元|万元|万|欧元|美元|兆瓦|千瓦|元)")

ART_RE = re.compile(r'/a/(\d{8})(\d{6,})\.html')
BK_KW = ("财经早餐", "财经早", "早餐", "早报")
LIST_PAGES = [
    "https://finance.eastmoney.com/a/cjbd.html",
    "https://finance.eastmoney.com/a/cyqdcg.html",
    "https://finance.eastmoney.com/",
]

# 主数据源：东方财富新闻列表 API（旧早餐列表页 2026-11 起已 404，API 稳定且自带完整摘要）
HDR2 = {"User-Agent": HDR["User-Agent"], "Referer": "https://finance.eastmoney.com/"}
LIST_API = ("https://np-listapi.eastmoney.com/comm/web/getNewsByColumns"
            "?client=web&biz=web_news_col&column=345&order=1&needInteractData=0"
            "&page_index=1&page_size=30"
            "&fields=code,showTime,title,mediaName,summary,url&types=1,20&req_trace=")


def fetch_article_text(code, summary="", limit=1500):
    """2026-11-09 补全：按文章 code 抓东财详情页全文（快讯类 API 摘要常只有一两句话）。
    非贪婪截取 ContentBody（干净）；<300字再用贪婪截取+页尾标记清理（防内嵌 div 截断）。
    摘要锚点校验：部分研报页 ContentBody 前挂"当日行情播报"模板内容（抓到串文），
    用摘要片段在全文里定位锚点——找不到锚点说明串文/模板页，弃用保摘要；
    锚点靠前（≤60字）说明正文开头即摘要内容，直接用；靠后则剥掉无关前置。
    失败返回 None（best-effort，不阻断主流程）。"""
    try:
        r = requests.get("https://finance.eastmoney.com/a/%s.html" % code,
                         headers=HDR, timeout=8)
        r.encoding = "utf-8"
        html = re.sub(r"<script.*?</script>|<style.*?</style>", "", r.text, flags=re.S)
        m = re.search(r'<div[^>]*id="ContentBody"[^>]*>(.*?)</div>\s*<div', html, re.S)

        def _clean(t):
            t = re.sub(r"<[^>]+>", "", t)
            t = re.sub(r"&[a-z]+;", " ", t)
            return re.sub(r"\s+", "", t)

        txt = _clean(m.group(1)) if m else ""
        if len(txt) < 300:
            m2 = re.search(r'<div[^>]*id="ContentBody"[^>]*>(.*)', html, re.S)
            if m2:
                t2 = _clean(m2.group(1))
                for endmark in ["（责任编辑", "【免责声明", "免责声明", "郑重声明", "原标题："]:
                    i = t2.find(endmark)
                    if i > 100:
                        t2 = t2[:i]
                        break
                if len(t2) > len(txt):
                    txt = t2
        if len(txt) < 60:
            return None
        # ── 摘要锚点校验：防串文/模板前置 ──
        if summary:
            core = re.sub(r"[，。！？；：、\s“”\"']", "", summary)
            anchor = None
            for L in (24, 16, 10):
                for i in range(0, max(1, min(len(core) - L, 120)), 8):
                    p = txt.find(core[i:i + L])
                    if p >= 0:
                        anchor = p
                        break
                if anchor is not None:
                    break
            if anchor is None:
                return None          # 全文与摘要对不上：串文/模板页，弃用
            if anchor > 60:
                txt = txt[anchor:]   # 剥掉挂载在正文前的无关内容
        return txt[:limit]
    except Exception:
        return None


def fetch_api_items(now):
    """主路径：东财要闻 API，取当日新闻。返回 dict 列表 {"title","text"}。"""
    ds = now.strftime("%Y-%m-%d")
    r = requests.get(LIST_API + str(int(now.timestamp() * 1000)),
                     headers=HDR2, timeout=10)
    j = r.json()
    arts = j.get("data", {}).get("list", [])
    items = []
    for a in arts:
        if not str(a.get("showTime", "")).startswith(ds):
            continue
        t = (a.get("title") or "").strip()
        s = (a.get("summary") or "").strip()
        # 2026-11-09：摘要过薄（<150字）→ 抓详情页全文补全，否则正文薄得"不知道
        # 在讲什么"。实测阈值90会漏掉132字的快讯（正文其实有1000+字）。
        # 仅对薄摘要发请求，控制对东财的请求量（每轮刷新约20~30次，低频可接受）
        if s and len(s) < 150 and a.get("code"):
            full = fetch_article_text(a["code"], summary=s)
            if full:
                s = full
        if s and t and t[:15] in s[:80]:
            text = s                     # 摘要已含标题，直接用摘要，避免重复
        elif s:
            text = t + "：" + s          # 标题 + 摘要 = 完整内容
        else:
            text = t
        text = re.sub(r"\s+", " ", text).strip()
        if len(text) >= 10:
            items.append({"title": t, "text": text})
    return items


def get_html(url, timeout=10):
    r = requests.get(url, headers=HDR, timeout=timeout)
    r.encoding = "utf-8"
    return r.text


def discover_article(now):
    ds = now.strftime("%Y%m%d")
    ym = now.strftime("%Y%m")
    min_ds = (now.date() - datetime.timedelta(days=14)).strftime("%Y%m%d")
    for lu in LIST_PAGES:
        try:
            html = get_html(lu)
        except Exception as e:
            print("  列表页失败 %s: %s" % (lu, e), file=sys.stderr)
            continue
        cands = []
        for a in re.finditer(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', html, re.S):
            href, txt = a.group(1), re.sub(r"<[^>]+>", "", a.group(2))
            if any(k in (txt + href) for k in BK_KW):
                m = ART_RE.search(href)
                if m:
                    absu = href if href.startswith("http") else "https://finance.eastmoney.com" + href
                    cands.append((m.group(1), absu))
        exact = [u for d, u in cands if d == ds]
        if exact:
            return exact[0], "当日"
        month = [u for d, u in cands if d.startswith(ym) and d != ds]
        if month:
            return month[0], "当月(非当日)"
        recent = [(d, u) for d, u in cands if d >= min_ds]
        if recent:
            recent.sort(key=lambda x: x[0], reverse=True)
            return recent[0][1], "最近窗口(%s)" % recent[0][0]
    return None, "未找到"


def extract_items(url):
    html = get_html(url)
    html = re.sub(r"<script.*?</script>", "", html, flags=re.S)
    html = re.sub(r"<style.*?</style>", "", html, flags=re.S)
    html = re.sub(r"<a\b[^>]*>(.*?)</a>",
                  lambda m: re.sub(r"<[^>]+>", "", m.group(1)), html, flags=re.S)
    body = None
    for pat in [r'<div[^>]*id="ContentBody"[^>]*>(.*?)</div>',
                r'<div[^>]*class="[^"]*article-content[^"]*"[^>]*>(.*?)</div>',
                r'<div[^>]*id="newsContent"[^>]*>(.*?)</div>']:
        m = re.search(pat, html, re.S)
        if m:
            body = m.group(1)
            break
    if not body:
        body = html
    txt = re.sub(r"<[^>]+>", "\n", body)
    txt = re.sub(r"&[a-z]+;", " ", txt)
    txt = re.sub(r"\s+", "\n", txt).strip()
    lines = [l.strip() for l in txt.split("\n") if l.strip()]
    merged = []
    for l in lines:
        if merged and len(l) <= 12 and not re.search(r"[。！？；：，、]$", l):
            merged[-1] += l
        else:
            merged.append(l)
    text = " ".join(merged)
    items = re.split(r"[。；\n]", text)
    items = [i.strip() for i in items if len(i.strip()) >= 10]
    return items


def score_item(s):
    """返回 (总分, 冷信号命中数, 含强冷/短语冷)。冷信号数与强冷标志供冷榜准入使用——
    2026-11-09 起：单个普通冷词不再足以入冷榜（防"赔付到破产"类语境误伤）。"""
    # 冲突降级语境（2026-11-11）："没必要/暂缓 + 军事行动"说的是不打仗，
    # 全文"制裁/封锁/军事打击/冲突"都是背景描述，一律屏蔽不再扣分
    if DEESCALATION_RE.search(s[:160] or s):
        s = re.sub(r"制裁|封锁|军事打击|军事行动|军事|战争|开战|动武|武力|冲突升级|冲突|经济痛苦|打击",
                   "对峙举措", s)
    # 经贸降级语境（2026-11-09）：标题/导语出现"暂停…加征关税/港务费"时，
    # 全文其他"关税/制裁"等均为背景描述（如"此前美方加征"），全部屏蔽不再扣分，降级动作本身+3
    if re.search(r"暂停[^。；]{0,16}(加征关税|港务费)", s[:120] or s):
        s = re.sub(r"加征关税|港务费|关税|制裁|贸易摩擦|贸易战", "经贸举措", s)
        s = s + "经贸降级利好"
        sc_pre = 3
    else:
        sc_pre = 0
    sc = sc_pre
    cold_hits = 0
    has_strong = False
    for p in PHRASE_WARM:
        if p in s:
            sc += 3
    for p in PHRASE_COLD:
        i = s.find(p)
        while i != -1:
            # 短语冷词同样支持利好前缀反转（窗口扩到16字）：
            # "暂停实施24%的对美加征关税"是摩擦降级利好，不是利空
            if BULL_RE.search(s[max(0, i - 16):i]) or NEG_RE.search(s[max(0, i - 5):i]):
                sc += 3
            else:
                sc -= 3
                has_strong = True
            i = s.find(p, i + 1)
    for w in WARM_WORDS:
        for m in re.finditer(re.escape(w), s):
            neg = bool(NEG_RE.search(s[max(0, m.start() - 5):m.start()]))
            sc += (-2 if neg else 2)
    for w in COLD_WORDS:
        for m in re.finditer(re.escape(w), s):
            # "暂停"特例：暂停+加征/收取/制裁 = 摩擦降级利好，不扣分
            if w == "暂停" and re.search(r"(加征|港务费|制裁|收取)", s[m.end():m.end() + 16]):
                sc += 2
                continue
            # 利好/否定前缀窗口扩到16字："继续暂停对美…港务费"中"暂停"
            # 距"港务费"约10字，5字窗口够不着会漏反转
            ctx = s[max(0, m.start() - 16):m.start()]
            if BULL_RE.search(ctx):
                sc += 2          # 利空词被利好前缀反转（如"降低关税"）
            elif NEG_RE.search(ctx):
                sc += 2          # 否定反转（如"未减持"）
            else:
                sc -= 2
                # 冷词语境防护：命中点 ±6 字内出现制度性描述搭配 → 不计分、不计冷信号
                window = s[max(0, m.start() - 6):m.end() + 6]
                if COLD_GUARD_RE.search(window):
                    sc += 2
                    continue
                cold_hits += 1
    for w in WEAK_WARM:
        if w in s:
            sc += 1
    for w in WEAK_COLD:
        if w in s:
            sc -= 1
    for w in STRONG_COLD:
        if w in s:
            sc -= 3
            has_strong = True
    return sc, cold_hits, has_strong


def classify(items, debug=False, ai=None):
    """v5（2026-11-11）三档分类：偏暖 / 偏冷 / 中性。

    ai 为 news_ai.ai_classify() 的语义研判结果（照妖镜内核：三层传导链 +
    五级证据强度）。有 AI 判定的条目以 AI 方向与结论为准；AI 缺项或整体
    失败时，自动回退 v4 关键词规则（粗筛 + 类型豁免 + 标题方向硬证据）。
    返回 (overall, warm, cold, neutral)。
    """
    norm = []
    for it in items:
        if isinstance(it, dict):
            norm.append((it["title"], it["text"]))
        else:
            norm.append(("", it))
    buckets = {"warm": [], "cold": [], "neutral": []}
    for pos, (title, text) in enumerate(norm):
        sc, cold_hits, has_strong = score_item(text)
        # 大盘指数播报强冷修正：整体跌就是冷，"逆势走强"不许翻转
        idx_down = bool(IDX_DOWN_RE.search(title) or IDX_DOWN_RE.search(text[:100]))
        if idx_down:
            sc -= 5
        if not idx_down:
            for w in TITLE_WARM:
                if w in title:
                    sc += 3
        for w in TITLE_COLD:
            if w in title:
                sc -= 3

        # ── 第一层：类型豁免（汇编 / 日程 / 清单，不定方向）──
        is_compile = bool(COMPILATION_RE.search(title)) or bool(STRUCT_ITEM_RE.search(text))
        # ── 第二层：语义反转（"没必要/暂缓军事行动"说的是不打仗）──
        deesc = bool(DEESCALATION_RE.search(text[:160]) or DEESCALATION_RE.search(title))
        # 经贸摩擦降级（暂停加征关税/港务费）是典型偏暖
        trade_ease = bool(TRADE_EASE_RE.search(text[:120]))
        # ── 第三层：标题方向硬证据 ──
        w_hits = sum(1 for w in TITLE_DIR_WARM if w in title)
        c_hits = sum(1 for w in TITLE_DIR_COLD if w in title)
        dir_warm, dir_cold = w_hits > 0, c_hits > 0

        if is_compile or deesc:
            bucket = "neutral"                     # 汇编/日程/降温，一律中性
        elif trade_ease and sc >= 2:
            bucket = "warm"
        elif w_hits >= 2 and c_hits == 0:
            bucket = "warm"                        # 标题压倒性偏暖，正文杂讯不否决
        elif c_hits >= 2 and w_hits == 0 and sc <= -3:
            bucket = "cold"                        # 标题压倒性偏冷
        elif dir_warm and dir_cold:
            bucket = "neutral"                     # 标题自相矛盾，宁可不定方向
        elif idx_down and sc <= -5:
            bucket = "cold"                        # 指数整体下跌＝典型利空
        elif dir_warm and sc >= 2:
            bucket = "warm"
        elif dir_cold and sc <= -3 and (cold_hits >= 1 or has_strong or sc <= -7):
            bucket = "cold"                        # 标题利空＋正文至少一条冷证据
        else:
            bucket = "neutral"

        # ── AI 语义研判覆盖（2026-11-11 移植照妖镜内核）──
        # 规则只做兜底粗筛：AI 判了方向就用 AI 的档位 + 带证据强度的结论
        comment = None
        ai_hit = False
        ai_lv = 0
        if ai:
            r = ai.get(pos + 1)
            if isinstance(r, dict) and r.get("dir") in ("warm", "cold", "neutral"):
                bucket = r["dir"]
                why = (r.get("why") or "").strip()
                lv = r.get("lv")
                ai_lv = int(lv or 0)
                lname = r.get("lv_name") or ""
                if why:
                    comment = ("%s（证据第%d级·%s）" % (why, int(lv), lname)) \
                        if lv and lname else why
                ai_hit = True

        # AI 没覆盖这条（限流/失败）时，规则兜底也不能把"明显利好"塞进中性：
        # 标题≥2 个已发生的事实型暖证据、且无冷向/警惕语气 → 归偏暖
        if (not ai_hit and bucket == "neutral" and not (is_compile or deesc)
                and not dir_cold and not NEG_TONE_RE.search(title)
                and sum(1 for w in FACT_WARM if w in title) >= 2):
            bucket = "warm"
            comment = make_comment(title, text, sc, "warm")

        buckets[bucket].append((sc, title, text, pos, comment, ai_lv))
        if debug:
            print("    [%+d %-7s%s] %s" % (sc, bucket, "·AI" if ai_hit else "", title[:46]))

    warm, cold, neutral = buckets["warm"], buckets["cold"], buckets["neutral"]
    # 2026-11-11 v5：AI 研判后不再用关键词分数排序，改按「证据强度五级」，
    # 硬逻辑/政策驱动优先，同级按新闻原序（新→旧）——与照妖镜内核一致
    warm.sort(key=lambda x: (-x[5], x[3]))
    cold.sort(key=lambda x: (-x[5], x[3]))
    neutral.sort(key=lambda x: x[3])
    cw, cc = len(warm), len(cold)
    if cw - cc >= 2:
        overall = "偏暖"
    elif cc - cw >= 2:
        overall = "偏冷"
    else:
        overall = "中性"

    # 暖榜放宽到 10 条：AI 覆盖后偏暖消息变多，避免刚归位的利好被前 8 截断
    warm_list = [make_entry(x, t, s, c, bucket="warm")
                 for s, t, x, _, c, _lv in warm[:10]]
    cold_list = [make_entry(x, t, s, c, bucket="cold")
                 for s, t, x, _, c, _lv in cold[:8]]
    neu_list = [make_entry(x, t, s, c or make_neutral_comment(t, x), bucket="neutral")
                for s, t, x, _, c, _lv in neutral[:8]]
    return overall, warm_list, cold_list, neu_list


def make_comment(title, text, sc, bucket=None):
    """确定性主题点评：标题优先命中，正文只取前 60 字导语兜底；最多 2 条，不虚构。
    2026-11-11：bucket 为最终档位，点评语气必须与档位一致（红榜不出现利空话术，
    绿榜不出现利好话术），避免"判偏暖却写利空扰动"这类口径打架。"""
    lede = text[:60]
    hits = []
    for kws, c in THEME_COMMENTS:
        if bucket == "warm" and c in COLD_TONED:
            continue
        if bucket == "cold" and c in WARM_TONED:
            continue
        if any(k in title for k in kws) or (not hits and any(k in lede for k in kws)):
            if c not in hits:
                hits.append(c)
        if len(hits) >= 2:
            break
        if hits and (hits[-1] in NEG_COMMENTS or hits[-1] in EXCLUSIVE_COMMENTS):
            break   # 负向/降级结论命中即止，不叠加其他规则冲淡结论
    if not hits:
        if bucket == "neutral":
            hits = [GENERIC_NEUTRAL]
        elif bucket == "warm":
            hits = [GENERIC_WARM]
        elif bucket == "cold":
            hits = [GENERIC_COLD]
        else:
            hits = [GENERIC_WARM if sc >= 2 else GENERIC_COLD]
    return "；".join(hits)


HILITE = '<font color="red"><b>%s</b></font>'


def highlight(s):
    """关键词 / 主体名 / 关键数值 涂红加粗。先转义防 HTML 注入，再统一回填。"""
    s = s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    s = s.replace("`", "'").replace("${", "＄{")   # 防 JS 模板注入
    frags = set()
    # 1) 公司/主体名（首个"："前的短前缀，如「天赐材料」「英国央行加息」去尾）
    m = re.match(r"^([^：]{2,14})：", s)
    if m:
        subj = m.group(1)
        # 去掉尾部动词性成分（如「英国央行加息」→ 高亮整段也无妨，保留原文即可）
        frags.add(subj)
    # 2) 评分命中的关键词（利好利空词库全部扫一遍，命中即为重点）
    for w in PHRASE_WARM + PHRASE_COLD + WARM_WORDS + COLD_WORDS + STRONG_COLD:
        if w in s:
            frags.add(w)
    # 3) 关键数值
    for m in NUM_RE.finditer(s):
        frags.add(m.group(0))
    # 4) 最长优先占位替换，避免嵌套高亮
    frags = sorted([f for f in frags if f], key=len, reverse=True)
    out = s
    for i, f in enumerate(frags):
        if f in out:
            out = out.replace(f, "\x00%d\x01" % i)
    for i, f in enumerate(frags):
        out = out.replace("\x00%d\x01" % i, HILITE % f)
    return out


def split_hb(t):
    """拆标题/正文：【…】包头的在】处切；否则在首个"："处切；太短不拆。"""
    if t.startswith("【") and "】" in t:
        i = t.index("】")
        if 8 <= i <= 55:
            return t[:i + 1], t[i + 1:]
    i = t.find("：")
    if 6 <= i <= 40:
        return t[:i], t[i + 1:]
    if len(t) <= 55:
        return t, ""
    return t[:40], t[40:]


def make_entry(text, title, sc, comment=None, bucket=None):
    t = re.sub(r"\s+", "", text)
    h, b = split_hb(t)
    return {"h": h, "b": highlight(b) if b else "",
            "t": highlight(t), "c": comment or make_comment(title, t, sc, bucket)}


def make_neutral_comment(title, text):
    """中性档专属点评：说清为什么不定方向，不给学员模棱两可的"利空/利好"暗示。"""
    if COMPILATION_RE.search(title) or STRUCT_ITEM_RE.search(text):
        return COMPILE_COMMENT
    if DEESCALATION_RE.search(text[:160]) or DEESCALATION_RE.search(title):
        return DEESC_COMMENT
    return GENERIC_NEUTRAL


def main():
    debug = "--debug" in sys.argv
    now = datetime.datetime.now()
    wd = now.weekday()
    if wd >= 5:
        print("[skip] 非工作日，跳过刷新")
        return

    print("[run] %s 重大消息面刷新" % now.strftime("%Y-%m-%d"))

    # 主路径：东财要闻 API
    items, src_label = [], ""
    try:
        items = fetch_api_items(now)
        if items:
            src_label = "东方财富·财经要闻（实时API）"
    except Exception as e:
        print("  [warn] API 主路径失败: %s" % e, file=sys.stderr)

    # 兜底：财经早餐文章抓取（旧路径）
    how = "当日"
    art_ds = now.strftime("%Y-%m-%d")
    if not items:
        url, how = discover_article(now)
        if not url:
            print("[warn] 未定位到任何新闻源，保留旧 JSON", file=sys.stderr)
            return
        print("  文章: %s (定位方式: %s)" % (url, how))
        try:
            items = extract_items(url)
        except Exception as e:
            print("[warn] 正文提取失败，保留旧 JSON: %s" % e, file=sys.stderr)
            return
        m = ART_RE.search(url)
        art_date = m.group(1) if m else now.strftime("%Y%m%d")
        art_ds = "%s-%s-%s" % (art_date[:4], art_date[4:6], art_date[6:8])
        src_label = "东方财富·财经早餐 %s" % art_ds
    print("  来源: %s | 提取要点 %d 条" % (src_label, len(items)))
    if debug:
        print("  --- scored (|s|>=1) ---")

    # ── AI 语义研判（照妖镜内核，离线批量跑，不增加学员端等待）──
    # 失败/无密钥/返回不全 → ai=None，classify 自动回退关键词规则引擎
    ai, ai_model = None, ""
    try:
        import news_ai
        ai = news_ai.ai_classify(items, verbose=debug)
        ai_model = getattr(news_ai, "MODEL_NAME", "") if ai else ""
        if ai:
            print("  AI 语义研判: 覆盖 %d/%d 条（模型 %s）" %
                  (len(ai), len(items), ai_model))
        else:
            print("  AI 研判未生效，使用关键词规则引擎兜底")
    except Exception as e:
        print("  [warn] AI 研判不可用，回退规则引擎: %s" % type(e).__name__,
              file=sys.stderr)

    overall, warm, cold, neutral = classify(items, debug, ai=ai)
    note = ""
    if "财经早餐" in src_label and how != "当日":
        note = "（盘前未发布当日财经早餐，沿用%s期，次日自动覆盖）" % art_ds

    out = {
        "date": now.strftime("%Y-%m-%d"),
        "source": "%s%s" % (src_label, note),
        "ok": True,
        "overall": overall,
        "warm": warm,
        "cold": cold,
        "neutral": neutral,
        "ai": bool(ai),                 # 前端据此标注"AI 语义研判"
        "ai_model": ai_model,
    }

    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    os.replace(tmp, OUT)
    print("  写入 %s | 基调=%s 偏暖%d条 偏冷%d条 中性%d条 | %s" %
          (OUT, overall, len(warm), len(cold), len(neutral),
           ("AI研判(%s)" % ai_model) if ai else "规则兜底"))


if __name__ == "__main__":
    main()
