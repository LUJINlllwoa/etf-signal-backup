# -*- coding: utf-8 -*-
"""板块×情景偏好模块（离线可复用，供后续推送排序/卡片标签调用）。

口径：
- 涨幅/红率以开盘价为基准；情景由大盘指数判定，不依赖逐笔竞价。
- 板块分类：创新药/生物科技归医药，不再误归科技。
- 本模块只做分类与优先级标注，不在盘中改动线上推送门槛。
"""
import re

# 分化日板块优先级（回测：最像今日 25 天 + 分化日 48 天，2023-2026 稳定 红利>消费>科技）
# tier: 1 优先 / 2 中性 / 3 谨慎 / 4 降级
SECTOR_TIER_DIVERGE = {
    "红利价值": 1,
    "金融地产": 1,
    "宽基/其他": 2,
    "医药": 2,
    "消费": 3,
    "科技互联网": 4,
}

SECTOR_LABEL = {
    "红利价值": "红利",
    "金融地产": "金融",
    "宽基/其他": "宽基",
    "医药": "医药",
    "消费": "消费",
    "科技互联网": "科技",
}

def sector(name):
    n = name or ""
    if re.search("红利|高息|价值|股息|央企|国企", n): return "红利价值"
    if re.search("金融|银行|保险|地产|券商|非银", n): return "金融地产"
    if re.search("消费|食品|饮料|家电|零售|酒|美妆|服装", n): return "消费"
    if re.search("医药|医疗|生物|创新药|健康", n): return "医药"
    if re.search("科技|互联网|通信|芯片|半导体|软件|云|AI|智能|传媒|信息技术", n): return "科技互联网"
    return "宽基/其他"

def judge_scenario(market):
    """market: {'hsi':..,'hstech':..} 百分数。返回情景 key。"""
    if not market: return "unknown"
    hsi, hst = market.get("hsi"), market.get("hstech")
    if hsi is None or hst is None: return "unknown"
    if hsi > 0 and hst < 0: return "diverge"      # 恒指强恒科弱
    if hsi < 0 and hst > 0: return "diverge_rev"  # 反向分化
    if hsi <= 0 and hst <= 0: return "broad_down" # 普跌
    return "broad_up"

SCENARIO_LABEL = {
    "diverge": "分化日·红利占优",
    "diverge_rev": "反向分化·科技占优",
    "broad_down": "普跌偏弱·相对抗跌优先",
    "broad_up": "普涨·按现有门槛",
    "unknown": "情景未定",
}

def tier(sec, scenario="diverge"):
    if scenario in ("diverge", "unknown"):
        return SECTOR_TIER_DIVERGE.get(sec, 2)
    if scenario == "broad_down":
        # 普跌：红利/金融相对抗跌优先，其余中性，科技谨慎
        return {"红利价值": 1, "金融地产": 1, "宽基/其他": 2, "医药": 3, "消费": 3, "科技互联网": 4}.get(sec, 2)
    if scenario == "broad_up":
        return 2
    return SECTOR_TIER_DIVERGE.get(sec, 2)

# 回测锚点（最像今日 25 天，开→收 / 红率），用于卡片备注
SECTOR_ANCHOR_DIVERGE = {
    "红利价值": (0.51, 75.6),
    "金融地产": (0.49, 76.7),
    "宽基/其他": (0.04, 55.7),
    "医药": (-0.07, 32.9),
    "消费": (-0.05, 42.9),
    "科技互联网": (-0.47, 24.8),
}

if __name__ == "__main__":
    import json, os
    here = os.path.dirname(os.path.abspath(__file__))
    st = json.load(open(os.path.join(here, "signal_state.json")))
    mkt = st.get("market", {})
    sc = judge_scenario(mkt)
    print("今日大盘", mkt, "→", SCENARIO_LABEL[sc])
    for sec, t in SECTOR_TIER_DIVERGE.items():
        oc, red = SECTOR_ANCHOR_DIVERGE[sec]
        print(f"  档{t} {SECTOR_LABEL[sec]} 回测 {oc:+.2f}% 红率 {red:.1f}%")
