#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""主升浪云端常驻推送（对齐 APP「主升浪」栏目口径）。

只做云端自动推送：常驻 4 秒一轮，交易窗口内检测主升浪标的，命中即推微信(WxPusher)，
APP 关闭 / 手机锁屏也能收到。三类事件各自独立去重，同一只当日最多推三条：
  首根摸尖 firstRed  —— 09:31 第一根 1 分钟 K 最高冲到开盘 +0.6%（即时，不等收盘）
  首根站稳 firstHold —— 第一根收盘 ≥ 开盘 +0.3%（收盘定型）
  盘中翻红 stood     —— 首根收盘 ≤ 开盘（开盘没锁红），压到 09:35 以后某根收盘由下往上翻上开盘；
                        开盘前两根就翻上、全程在开盘上方的不算翻红

筛选 / 指标口径（与前端 computeTrend 一致）：
  剔除僵尸池；昨日成交 ≥0.5 亿（≥1 亿记为活跃强档 strong）；首根1分钟K成交 ≥100 万；
  截至昨日连续收盘站上 MA5 ≥3 天（不含今日）；近 10 日波段低点收盘到现价累计 ≥4.5%；今日涨幅基准 = 对开盘价（不用昨收）。

用法：
  python3 trend_push.py --loop    常驻循环（窗口内 4 秒一轮，非窗口安静等待）
  python3 trend_push.py --ensure   看门狗：常驻不在就后台拉起（供定时任务调用）
  python3 trend_push.py           单次扫描（手动跑一轮，打印命中与推送结果）
"""
import fcntl
import html
import json
import os
import signal
import sys
import time
import datetime
from concurrent.futures import ThreadPoolExecutor

import requests

BASE = os.path.dirname(os.path.abspath(__file__))
try:
    import notify_push
except Exception:
    notify_push = None

# —— 清单 / 僵尸池（对齐前端 ETF_LIST，228 只）——
with open(os.path.join(BASE, 'trend_etf_list.json'), encoding='utf-8') as f:
    ETF_LIST = json.load(f)
NAMES = {c: n for c, n in ETF_LIST}
ZOMBIES = {'sh513680', 'sh513790', 'sh513960', 'sz159799', 'sz159963'}
# 美股 QDII（与 scan_pm.US_ETF 同口径，25 只）：白天美股闭市、靠隔夜美股与溢价波动，
# 不适合港股盘中摸尖/站稳/翻红模式，主升浪整套信号全部剔除。
US_CODES = {
    'sh513500', 'sz159612', 'sz159655', 'sh513650', 'sz159501', 'sh513100',
    'sz159696', 'sz159941', 'sz159659', 'sh513300', 'sh513870', 'sh513390',
    'sz159660', 'sz159632', 'sh513110', 'sz159513', 'sz159509', 'sz159577',
    'sh513850', 'sh513290', 'sz159502', 'sz159529', 'sh513400', 'sh513350',
    'sz159518',
}

# —— 行情源 ——
KLINE_HOSTS = [
    'https://ifzq.gtimg.cn/appstock',
    'https://web.ifzq.gtimg.cn/appstock',
    'https://proxy.finance.qq.com/ifzqgtimg/appstock',
]
QT_HOSTS = ['https://qt.gtimg.cn', 'http://qt.gtimg.cn']
H = {'User-Agent': 'Mozilla/5.0'}

# —— 口径常量（%，与前端一致）——
AMT_MIN = 5e7          # 昨日成交额 ≥0.5 亿（元，流动性底线：低于 5000 万首根无量、易滑点，直接剔除）
STRONG_AMT = 1e8       # 昨日成交额 ≥1 亿为活跃强档，打 strong 标签，复盘单独对照强档 vs 普通档
FIRST_AMT_MIN = 1e6    # 站稳/翻红首根成交 ≥100 万元：有量但偏低剔除，取不到放行；摸尖不卡首根量
MA5_MIN = 3            # 截至昨日连续站上 MA5 天数（站稳/翻红/爬坡沿用；摸尖不再用此闸门）
CUM_MIN = 4.5          # 站稳：近 10 日波段累计涨幅 ≥4.5%
STOOD_CUM_MIN = 6.5   # 翻红：翻红那一刻累计波段 ≥6.5%（18 日回测最优档，上涨占比 91.5%）
FIRST_RED = 0.6        # 首根摸尖：最高 ≥ 开盘 +0.6%
FIRST_HOLD = 0.3       # 首根站稳：收盘 ≥ 开盘 +0.3%
# 成交额分两档：底线 ≥0.5 亿准入，≥1 亿打 strong 活跃强档；摸尖 / 站稳 / 翻红事件本身不再按首根成交额外拦截；
# 推送正文备注「首根成交(当前)」与「昨日全天成交」供观察，strong 仅作复盘对照分组。
STANDOUT_MIN = 9 * 60 + 35  # 翻上开盘的分钟须 ≥09:35
# 首根窗口：摸尖/站稳/爬坡都只认开盘后头一波那根。开盘后 32 分钟内（09:30~10:02）出现的首根才算；
# 窗外晚开盘/停牌复牌才冒头的根不认，过窗后也不再补发早盘摸尖。翻红(stood)是盘中信号，不受此窗限制。
FIRST_BAR_LIMIT_MIN = 32
# —— 爬坡（首根提前进场，T+0 只看进场后冲高空间）——
RAMP_CUM_MIN = 8.0        # 爬坡累计波段 ≥8%（比主升浪 4.5% 更严，核心强度闸门）
RAMP_FRET_MAX = 0.3       # 爬坡首根收盘对开盘 ≤0.3%（收平/低开/微涨，不追高）
# B 档收紧门槛（16 天回测拍板，剔除没利润的弱票）：
RAMP_MA5_MIN = 4          # 截至昨日连续站上 MA5 ≥4 天（比主体系 3 天更严）
RAMP_FRET_MIN = -1.5     # 首根收盘对开盘 ≥-1.5%（剔除大幅低开走弱）
RAMP_FRET_MAX_B = 0.2    # 首根收盘对开盘 ≤+0.2%（比 0.3 收紧，避免接近追高）
# —— 爬坡两档（18 日回测因子中位拍板，盘中冲高口径；止损纪律不进信号）——
# G3 标准档：首根不收红 + 下影承接足；G6 严选档：再加首根振幅足 + 昨日非巨振。
G3_FRET_MAX = 0.0        # 首根收盘对开盘 ≤0（不收红，低买）
G3_FLOW_MIN = 0.37       # 首根下影占开盘 ≥0.37%（低位有承接）
G6_FAMP_MIN = 0.55       # 首根振幅(高/低-1) ≥0.55%（分歧后有承接）
G6_YAMP_MAX = 2.45       # 昨日振幅(高/低-1) ≤2.45%（剔除昨日巨量波动的票）
# 两档历史回测风控统计（18 日，盘中口径；仅作风控备注，非实时回撤）
RAMP_TIER_STAT = {
    'G3': {'label': 'G3标准', 'dd_avg': -1.25, 'dd_max': -3.50, 'gain': 1.40, 'hit': 86.0, 'n': 14},
    'G6': {'label': 'G6严选', 'dd_avg': -0.32, 'dd_max': -0.54, 'gain': 2.37, 'hit': 100.0, 'n': 15},
}
BATCH = 60
MAX_PER_MSG = 15

POLL_SLEEP = 4         # 窗口内常驻轮询间隔（秒）
IDLE_SLEEP = 20        # 非窗口安静等待（秒）
AM_START, AM_CLOSE = 570, 690   # 9:30 - 11:30
PM_START, PM_END = 780, 890      # 13:00 - 14:50
FIRST_BAR_DEADLINE = AM_START + FIRST_BAR_LIMIT_MIN  # 602（10:02）：首根类信号只认这之前

# 事件分级：key / 文案 / 标签字段
EVENTS = [
    ('sharp', '首根摸尖', 'firstRed'),
    ('hold', '首根站稳', 'firstHold'),
    ('intraday', '盘中翻红', 'stood'),
    ('ramp', '爬坡', 'ramp'),
]
# 列表标题用的短标签（标题纯文本、空间有限）
SHORT_LABEL = {'首根摸尖': '摸尖', '首根站稳': '站稳', '盘中翻红': '翻红', '爬坡': '爬坡'}

STATE_FILE = os.path.join(BASE, 'trend_state.json')
SIGNAL_FILE = os.path.join(BASE, 'trend_signals.json')
DAY_CACHE = os.path.join(BASE, 'trend_day_cache.json')
# 9:20-9:25 不可撤单阶段竞价快照：只攒样本（竞价额/开盘 gap），不参与当轮信号闸门
AUCTION_START, AUCTION_END = 560, 566   # 9:20-9:26；快照定稿帧 565（9:25 撮合定价后）
PID_FILE = os.path.join(BASE, 'trend_push.pid')
LOCK_FILE = os.path.join(BASE, 'trend_push.loop.lock')
HB_FILE = os.path.join(BASE, 'trend_push.heartbeat')

# —— 竞价情绪分级（四年日K回测 auction_warn_dk，2022-09~2026-12）——
# 偏弱档：前日大涨/高开高走之后，今天低开落在 -1.5%~-0.5% 这段，首根摸尖容错低、套牢偏高；
# 该档摸尖首根不追，保留站稳/翻红/爬坡复核。超跌档 gap≤-1.5% 反抽概率高，不拉黑。
ENABLE_AUCTION_GUARD = True     # 偏弱档摸尖降权总开关；False 退回原口径
PREV_STRONG_RET = 2.0           # 前日收涨 ≥2%（昨收/前收-1）
PREV_STRONG_OC = 2.0            # 前日高开高走 ≥2%（昨收/昨开-1）
WEAK_GAP_LO, WEAK_GAP_HI = -1.5, -0.5   # 偏弱低开区间：-1.5% ≤ gap < -0.5%
OVERSOLD_GAP = -1.5             # 超跌深低开阈值（含）

TODAY = datetime.date.today().strftime('%Y-%m-%d')
AUCTION_FILE = os.path.join(BASE, 'auction_snap_%s.json' % TODAY.replace('-', ''))
AUCTION_ALERT_FILE = os.path.join(BASE, 'auction_alert_%s.json' % TODAY.replace('-', ''))


def now_min():
    d = datetime.datetime.now()
    return d.hour * 60 + d.minute


def in_window(t):
    return (AM_START <= t < AM_CLOSE) or (PM_START <= t <= PM_END)


def trig_min(ts):
    """ts(YYYYMMDDHHMM) 转当日分钟数；取不到返回 0。"""
    ts = str(ts)
    if len(ts) >= 12:
        return int(ts[8:10]) * 60 + int(ts[10:12])
    if ts.isdigit():
        return int(ts)
    return 0


def hhmm(ts):
    ts = str(ts)
    return ts[8:10] + ':' + ts[10:12] if len(ts) >= 12 else ts


def bar_closed(ts):
    """该分钟 K 是否已收盘：当前时刻 ≥ 该分钟结束时刻。取不到时间戳保守判未收盘。

    站稳类标签必须等根收盘定型；未收盘根的 close 只是瞬时快照，不能当收盘价。
    """
    try:
        y = int(ts[:4]); mo = int(ts[4:6]); d = int(ts[6:8])
        h = int(ts[8:10]); mi = int(ts[10:12])
        end = datetime.datetime(y, mo, d, h, mi) + datetime.timedelta(minutes=1)
        return datetime.datetime.now() >= end
    except Exception:
        return False


# —— 行情 ——
def _pull_batch(batch):
    """拉一批行情，返回 {code: quote}。"""
    res = {}
    for host in QT_HOSTS:
        try:
            r = requests.get(host + '/q=' + ','.join(batch), headers=H, timeout=8)
            r.encoding = 'gbk'
            for line in r.text.strip().split('\n'):
                if '=' not in line:
                    continue
                code = line.split('=')[0].split('_')[-1].strip()
                p = line.split('~')
                if len(p) <= 37:
                    continue
                try:
                    now = float(p[3]); prev = float(p[4]); op = float(p[5])
                    hi = float(p[33]); amt = float(p[37] or 0)
                except Exception:
                    continue
                if code[:2] in ('sh', 'sz'):
                    amt *= 10000  # 腾讯 A 股成交额 p[37] 单位万元 → 元
                if op > 0 and now > 0:
                    res[code] = {'name': p[1], 'now': now, 'prev': prev, 'open': op,
                                 'high': hi, 'amount': amt, 'rt': (now / op - 1) * 100}
            if res:
                return res
        except Exception:
            continue
    return res


def fetch_quotes(codes):
    """腾讯批量实时行情（批次并发）。返回 {code:{name,now,prev,open,high,amount,rt}}。"""
    batches = [codes[i:i + BATCH] for i in range(0, len(codes), BATCH)]
    out = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        for res in ex.map(_pull_batch, batches):
            out.update(res)
    return out


def _get_json(url):
    r = requests.get(url, headers=H, timeout=8)
    return r.json()


def fetch_day(code):
    """日K：返回 [[date, open, close, high, low, vol], ...]；失败返回 []。"""
    for pre in KLINE_HOSTS:
        try:
            j = _get_json(pre + '/app/kline/kline?param=%s,day,,,30' % code)
            d = j.get('data', {}).get(code)
            if d and d.get('day'):
                return d['day']
        except Exception:
            time.sleep(0.2)
    return []


def fetch_m1(code):
    """当日 1 分钟 K：返回 [ts, open, close, high, low, vol] 列表；失败返回 []。"""
    for pre in KLINE_HOSTS:
        try:
            j = _get_json(pre + '/app/kline/mkline?param=%s,m1,,320' % code)
            d = j.get('data', {}).get(code)
            if not d:
                continue
            k = d.get('m1') or d.get('qfqm1') or []
            if not k:
                continue
            # 只认当日根；当日无根直接留空，绝不回退昨日旧 K 去比今日开盘（盘前误报根因）
            day = TODAY.replace('-', '')
            bars = [b for b in k if b[0][:8] == day]
            return bars
        except Exception:
            time.sleep(0.2)
    return []


# —— 指标（对齐前端 closesOf / ma5UpStreak / bandCum）——
def closes_of(dk):
    out = []
    for b in dk:
        try:
            c = float(b[2])
            if c > 0:
                out.append(c)
        except Exception:
            pass
    return out


def ma5_up_streak(closes, idx):
    w = 5
    s = 0
    for i in range(idx, w - 2, -1):
        if i < w - 1:
            break
        ma = sum(closes[i - w + 1:i + 1]) / w
        if closes[i] > ma:
            s += 1
        else:
            break
    return s


def band_cum(closes, now):
    if not closes:
        return None
    w = min(10, len(closes))
    lo = min(closes[-w:])
    return (now / lo - 1) * 100 if lo > 0 else None


# —— 日K静态筛选缓存（日K盘中不变，按日缓存一次）——
def load_day_cache():
    try:
        d = json.load(open(DAY_CACHE, encoding='utf-8'))
        if d.get('date') == TODAY:
            d.setdefault('prev_amt', {})
            d.setdefault('prev_amt5', {})
            d.setdefault('yamp', {})
            d.setdefault('prev_ret', {})
            d.setdefault('prev_oc', {})
            return d
    except Exception:
        pass
    return {'date': TODAY, 'closes': {}, 'ma5': {}, 'prev_amt': {}, 'prev_amt5': {},
            'yamp': {}, 'prev_ret': {}, 'prev_oc': {}}


def prev_amount(dk):
    """昨日成交额（元）：昨日(不含今日)成交量(手)×100×昨收；取不到返回 None。

    流动性底线锚定昨日全天成交（昨日是否活跃），不用今日早盘累计成交——
    今日早盘成交天然偏小，用今日累计当门槛会把开盘信号一起压住。
    """
    if not dk:
        return None
    idx = len(dk) - 2 if str(dk[-1][0])[:10] == TODAY else len(dk) - 1
    if idx < 0:
        return None
    try:
        vol = float(dk[idx][5]); close = float(dk[idx][2])
        if vol > 0 and close > 0:
            return vol * 100 * close
    except Exception:
        pass
    return None


def prev_amount5(dk):
    """近5日平均成交额（元）：取不含今日的最后5根日K，vol(手)×100×收盘 再均。
    竞价量比基准；不足5根按可用根数均，取不到返回 None。"""
    hist = [b for b in dk if str(b[0])[:10] < TODAY]
    if not hist:
        return None
    amts = []
    for b in hist[-5:]:
        try:
            vol = float(b[5]); close = float(b[2])
            if vol > 0 and close > 0:
                amts.append(vol * 100 * close)
        except Exception:
            pass
    return sum(amts) / len(amts) if amts else None


def save_day_cache(d):
    try:
        json.dump(d, open(DAY_CACHE, 'w', encoding='utf-8'), ensure_ascii=False)
    except Exception:
        pass


def yamp_of(dk):
    """昨日振幅(高/低-1)，%；昨日=不含今日的最后一根日K。取不到返回 None。"""
    hist = [b for b in dk if str(b[0])[:10] < TODAY]
    if not hist:
        return None
    y = hist[-1]
    try:
        hi, lo = float(y[3]), float(y[4])
        return (hi / lo - 1) * 100 if lo > 0 else None
    except Exception:
        return None


def prev_ret_pct(dk):
    """前日收涨 % = 昨收/前收-1（不含今日）。取不到返回 None。"""
    hist = [b for b in dk if str(b[0])[:10] < TODAY]
    if len(hist) < 2:
        return None
    try:
        c1, c2 = float(hist[-1][2]), float(hist[-2][2])
        return (c1 / c2 - 1) * 100 if c1 > 0 and c2 > 0 else None
    except Exception:
        return None


def prev_oc_pct(dk):
    """前日高开高走 % = 昨收/昨开-1（不含今日）。取不到返回 None。"""
    hist = [b for b in dk if str(b[0])[:10] < TODAY]
    if not hist:
        return None
    try:
        o1, c1 = float(hist[-1][1]), float(hist[-1][2])
        return (c1 / o1 - 1) * 100 if o1 > 0 else None
    except Exception:
        return None


def mood_bucket(gap, prev_ret, prev_oc):
    """竞价情绪分档：oversold 超跌 / weak 偏弱 / normal 平稳 / unknown 取不到。

    偏弱 = 前日大涨或高开高走，且今天低开落在 -1.5%~-0.5%；
    超跌 = gap≤-1.5%（四年回测反抽概率高，不拉黑）。
    """
    if gap is None:
        return 'unknown'
    strong = ((prev_ret is not None and prev_ret >= PREV_STRONG_RET)
              or (prev_oc is not None and prev_oc >= PREV_STRONG_OC))
    if gap <= OVERSOLD_GAP:
        return 'oversold'
    if strong and WEAK_GAP_LO <= gap < WEAK_GAP_HI:
        return 'weak'
    return 'normal'


def ensure_day_baseline(codes):
    """返回 {code: ma5y}；日K按日缓存。"""
    cache = load_day_cache()
    need = [c for c in codes if c not in cache['ma5'] or c not in cache.get('prev_amt', {})
            or c not in cache.get('prev_amt5', {}) or c not in cache.get('prev_ret', {})]
    if need:
        def work(c):
            dk = fetch_day(c)
            cl = closes_of(dk)
            m = ma5_up_streak(cl, len(cl) - 2) if len(cl) >= 3 else None
            return c, cl, m, prev_amount(dk), prev_amount5(dk), yamp_of(dk), prev_ret_pct(dk), prev_oc_pct(dk)
        with ThreadPoolExecutor(max_workers=12) as ex:
            for c, cl, m, pa, p5, ya, pr, poc in ex.map(work, need):
                cache['closes'][c] = cl
                cache['ma5'][c] = m
                cache['prev_amt'][c] = pa
                cache['prev_amt5'][c] = p5
                cache['yamp'][c] = ya
                cache['prev_ret'][c] = pr
                cache['prev_oc'][c] = poc
        save_day_cache(cache)
    return cache


def active_codes():
    """主升浪活跃池：剔除清盘僵尸与美股 QDII。"""
    return [c for c, _ in ETF_LIST if c not in ZOMBIES and c not in US_CODES]


_auction_done = False


def snapshot_auction():
    """9:25 撮合定价后采一次竞价快照，落盘攒样本；不触发当轮信号。

    字段：prev/open/gap（跳空%）/amount（竞价撮合额，元）/amt5_avg（近5日均额，元）
    amt_ratio（竞价额占近5日均额 %）/vol_ratio（分钟折算量比=竞价额÷(近5日均额/240)，
    竞价一笔≈开盘首分钟）。基准或竞价额缺失置 None，不估算、不0填充。
    """
    global _auction_done
    codes = active_codes()
    baseline = ensure_day_baseline(codes)
    p5map = baseline.get('prev_amt5', {})
    quotes = fetch_quotes(codes)
    if not quotes:
        print('竞价快照行情为空，本轮跳过 @%d' % now_min())
        return
    snap = {}
    for c in codes:
        q = quotes.get(c)
        if not q or q['open'] <= 0:
            continue
        prev = q.get('prev')
        gap = round((q['open'] / prev - 1) * 100, 2) if prev and prev > 0 else None
        amt = q.get('amount')
        amt5 = p5map.get(c)
        amt_ratio = vol_ratio = None
        if amt and amt5 and amt5 > 0:
            amt_ratio = round(amt / amt5 * 100, 2)
            vol_ratio = round(amt / (amt5 / 240), 2)
        snap[c] = {'prev': prev, 'open': q['open'], 'amount': amt, 'gap': gap,
                   'amt5_avg': amt5, 'amt_ratio': amt_ratio, 'vol_ratio': vol_ratio}
    with open(AUCTION_FILE, 'w', encoding='utf-8') as f:
        json.dump({'date': TODAY, 'snap': snap}, f, ensure_ascii=False, indent=1)
    _auction_done = True
    print('竞价快照采集 %d 只 @%d' % (len(snap), now_min()))


def _auction_alert_sent():
    try:
        d = json.load(open(AUCTION_ALERT_FILE, encoding='utf-8'))
        return d.get('date') == TODAY and bool(d.get('sent'))
    except Exception:
        return False


def _save_auction_alert(meta):
    try:
        with open(AUCTION_ALERT_FILE, 'w', encoding='utf-8') as f:
            json.dump(meta, f, ensure_ascii=False, indent=1)
    except Exception:
        pass


def push_auction_alert():
    """9:25 竞价情绪预警：汇总低开/偏弱/超跌名单推一条微信，当日只推一次。

    前日状态（收涨/高开高走）来自日K缓存；竞价只判情绪档位，不预知盘中反抽。
    """
    if _auction_alert_sent():
        return False
    snap = {}
    if os.path.exists(AUCTION_FILE):
        try:
            snap = json.load(open(AUCTION_FILE, encoding='utf-8')).get('snap', {})
        except Exception:
            snap = {}
    if not snap:
        quotes = fetch_quotes(active_codes())
        for c, q in quotes.items():
            if q and q['open'] > 0:
                prev = q.get('prev')
                snap[c] = {'prev': prev, 'open': q['open'],
                           'gap': round((q['open'] / prev - 1) * 100, 2) if prev and prev > 0 else None}
    if not snap:
        print('竞价预警：快照为空，跳过 @%d' % now_min())
        return False

    day_cache = ensure_day_baseline(list(snap.keys()))
    pr_map = day_cache.get('prev_ret', {})
    poc_map = day_cache.get('prev_oc', {})

    weak, oversold, gaps = [], [], []
    for c, v in snap.items():
        g = v.get('gap')
        if g is not None:
            gaps.append(g)
        mood = mood_bucket(g, pr_map.get(c), poc_map.get(c))
        name = NAMES.get(c, c)
        if mood == 'weak':
            weak.append((c, name, g, pr_map.get(c), poc_map.get(c)))
        elif mood == 'oversold':
            oversold.append((c, name, g))

    n = len(gaps)
    low_cnt = sum(1 for g in gaps if g < 0)
    deep_cnt = sum(1 for g in gaps if g <= -1.0)
    avg_gap = round(sum(gaps) / n, 2) if n else None

    if len(weak) >= 5 or (n and deep_cnt / n >= 0.2):
        mood_txt = '盘面偏谨慎：前大涨后低开偏多，首根摸尖不追，等站稳/二次企稳'
        mood_col = '#059669'
    elif len(oversold) >= 5:
        mood_txt = '超跌反抽观察：深低开偏多，别恐慌割，也别急追首根'
        mood_col = '#2563EB'
    else:
        mood_txt = '盘面总体平稳，按常规信号口径'
        mood_col = '#2563EB'

    weak.sort(key=lambda x: (x[2] if x[2] is not None else 0))
    oversold.sort(key=lambda x: (x[2] if x[2] is not None else 0))

    def line(item, tag):
        c, name, g = item[0], item[1], item[2]
        g_txt = ('%+.2f%%' % g) if g is not None else '--'
        g_col = '#059669' if (g is not None and g < 0) else '#EA6668'
        return ('<div style="font-size:15px;margin:6px 0;">%s <span style="color:%s;font-weight:700;">%s</span>'
                '<span style="float:right;color:%s;">%s</span></div>'
                % (html.escape(name), g_col, g_txt, '#6B7280', tag))

    weak_html = ''.join(line(w, '偏弱·摸尖降权') for w in weak[:MAX_PER_MSG])
    os_html = ''.join(line(o, '超跌·观察反抽') for o in oversold[:MAX_PER_MSG])
    avg_txt = ('%+.2f%%' % avg_gap) if avg_gap is not None else '--'
    html_body = (
        '<div style="font-size:17px;line-height:1.7;color:#1A1B1C;">'
        '<div style="font-size:19px;font-weight:700;color:%s;margin-bottom:6px;">%s</div>'
        '<div style="font-size:14px;color:#6B7280;margin-bottom:8px;">在池 %d 只 · 低开 %d 只 · 深低开≤-1%% %d 只 · 平均竞价 %s</div>'
        '<div style="font-size:15px;font-weight:700;color:#2563EB;margin:8px 0 4px;">偏弱档（前大涨后低开 -0.5~-1.5）%d 只</div>%s'
        '<div style="font-size:15px;font-weight:700;color:#2563EB;margin:8px 0 4px;">超跌档（低开≤-1.5）%d 只</div>%s'
        '<div style="font-size:13px;color:#6B7280;margin-top:8px;">竞价只判情绪档位，不预知盘中反抽；仅作观察攒样本，不构成买入建议。</div>'
        '</div>'
        % (mood_col, html.escape(mood_txt), n, low_cnt, deep_cnt, avg_txt,
           len(weak), weak_html or '<div style="font-size:14px;color:#6B7280;">无</div>',
           len(oversold), os_html or '<div style="font-size:14px;color:#6B7280;">无</div>'))

    msg_lines = ['%s' % mood_txt, '在池 %d 只 · 低开 %d 只 · 深低开 %d 只 · 平均 %s' % (n, low_cnt, deep_cnt, avg_txt)]
    if weak:
        msg_lines.append('偏弱档 %d 只：%s' % (len(weak), '、'.join(w[1] for w in weak[:10])))
    if oversold:
        msg_lines.append('超跌档 %d 只：%s' % (len(oversold), '、'.join(o[1] for o in oversold[:10])))
    msg_lines.append('竞价只判情绪档位，不预知盘中反抽。')
    msg = '\n'.join(msg_lines)

    if notify_push is None:
        print('notify_push 未加载，竞价预警未推送：\n%s' % msg)
        _save_auction_alert({'date': TODAY, 'sent': False, 'reason': 'notify_push 未加载',
                             'n': n, 'low': low_cnt, 'deep': deep_cnt,
                             'weak': len(weak), 'oversold': len(oversold)})
        return False
    res = notify_push.push_wxpusher('【竞价情绪预警】%s' % mood_txt, msg, html=html_body)
    ok = bool(res and res.get('ok'))
    _save_auction_alert({'date': TODAY, 'sent': ok, 'result': res,
                         'n': n, 'low': low_cnt, 'deep': deep_cnt, 'avg_gap': avg_gap,
                         'weak': [w[0] for w in weak], 'oversold': [o[0] for o in oversold]})
    print('竞价预警推送 %s: %s' % ('ok' if ok else 'fail', json.dumps(res, ensure_ascii=False)))
    return ok


# —— 状态（事件分级去重，跨天清空）——
def load_state():
    default = {'date': TODAY, 'ev': {}}
    try:
        d = json.load(open(STATE_FILE, encoding='utf-8'))
        if d.get('date') == TODAY:
            d.setdefault('ev', {})
            return d
    except Exception:
        pass
    return default


def save_state(d):
    # 排他锁 + 临时文件原子替换：防多实例并发覆盖、防写一半崩溃丢失已推标记
    lf = open(STATE_FILE + '.lock', 'w')
    try:
        fcntl.flock(lf, fcntl.LOCK_EX)
        tmp = STATE_FILE + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
        os.replace(tmp, STATE_FILE)
    finally:
        try:
            fcntl.flock(lf, fcntl.LOCK_UN)
        except Exception:
            pass
        lf.close()


EV_LABEL = {'sharp': '首根摸尖', 'hold': '首根站稳', 'intraday': '盘中翻红', 'ramp': '爬坡'}


def load_signal_doc():
    """当日主升浪信号快照台账（按 code 合并多事件）。"""
    doc = {'date': TODAY, 'signals': []}
    try:
        old = json.load(open(SIGNAL_FILE, encoding='utf-8'))
        if old.get('date') == TODAY:
            doc = old
    except Exception:
        pass
    return doc


def _atomic_dump(doc, path):
    """临时文件 + 原子替换，避免写一半崩溃损坏台账。"""
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(doc, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def append_trend_signal(row, ev_key):
    """新事件推送成功后，把触发快照当场落台账，供收盘核对。

    硬性要求：触发价(trig_now)、触发时间(trigTime)、开盘、当时涨幅必须是触发当下的真实值，
    当场落库，不靠事后复算；必备快照缺失时不落库、不用开盘价冒充，返回 False 供下轮补推。
    同一只多事件合并时只增强 events/strong/firstAmt，绝不覆盖首次触发的价格/时间/快照。
    """
    now = row.get('now')
    op = row.get('open')
    tt = row.get('trigTime') or ''
    if not now or now <= 0 or not op or op <= 0 or not tt:
        print('快照字段不全，未落库（下轮补推）：%s now=%s open=%s trigTime=%s'
              % (row.get('code'), now, op, tt))
        return False

    # 读-改-写全程排他锁：防多实例并发下后写覆盖先写、批量漏落台账
    lf = open(SIGNAL_FILE + '.lock', 'w')
    try:
        fcntl.flock(lf, fcntl.LOCK_EX)
        doc = load_signal_doc()
        rec = next((x for x in doc['signals'] if x['code'] == row['code']), None)
        if rec is None:
            rec = {
                'code': row['code'], 'name': row['name'],
                'open': round(op, 3), 'trig_now': round(now, 3),
                'rt': round(row.get('rt') or 0, 2), 'trigTime': tt,
                'aboveOpen': bool(row.get('aboveOpen')),
                'strong': bool(row.get('strong')), 'firstAmt': row.get('firstAmt'),
                'prevAmt': row.get('prevAmt'),
                'high': round(row.get('high') or 0, 3),
                'firstTs': row.get('firstTs') or '',
                'rampTier': row.get('rampTier'),
                'gap': row.get('gap'),
                'snapAt': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                'events': [],
            }
            doc['signals'].append(rec)
        label = EV_LABEL.get(ev_key, ev_key)
        if label not in rec['events']:
            rec['events'].append(label)
        if row.get('rampTier'):
            rec['rampTier'] = row.get('rampTier')
        if row.get('gap') is not None and rec.get('gap') is None:
            rec['gap'] = row.get('gap')
        if row.get('strong'):
            rec['strong'] = True
        if row.get('firstAmt') and (not rec.get('firstAmt') or row['firstAmt'] > rec['firstAmt']):
            rec['firstAmt'] = row['firstAmt']
        try:
            _atomic_dump(doc, SIGNAL_FILE)
            return True
        except Exception as e:
            print('台账落库失败（下轮补推）：%s %s' % (row.get('code'), e))
            return False
    finally:
        try:
            fcntl.flock(lf, fcntl.LOCK_UN)
        except Exception:
            pass
        lf.close()


# —— 单只标签判定 ——
def eval_trend(code, qt, m1bars, prev_amt=None, ma5_days=None, cum=None, lo10=None, today=None, yamp=None):
    """返回 dict 标签 + 展示字段；标签至少一个为真才值得推送。"""
    op = qt['open']
    # 竞价 gap：开盘对昨收（9:25 撮合结果）。只作位置备注/台账攒样本，不参与剔除闸门。
    _prev = qt.get('prev')
    gap = round((op / _prev - 1) * 100, 2) if _prev and _prev > 0 else None
    # 首根 = 当日第一根成交 K 线（排除 09:30 集合竞价平根）；停牌复牌、晚开盘的票，
    # 复牌后出现的第一根成交即首根，按最早时间戳取，不限定 09:31。只认当日根。
    today = (today or TODAY).replace('-', '')
    pool = [b for b in m1bars if str(b[0])[:8] == today and str(b[0])[8:12] != '0930']
    if pool:
        pool.sort(key=lambda b: str(b[0]))
        first_b = pool[0]
    else:
        first_b = None
    first_known = bool(first_b)
    first_ts = str(first_b[0]) if first_b else ''
    # 首根必须落在开盘后 32 分钟窗口内；窗外晚开盘/复牌根不认摸尖/站稳/爬坡
    first_in_win = bool(first_b) and trig_min(first_ts) <= FIRST_BAR_DEADLINE

    # 摸尖：高点即时冲高，不等收盘（原口径保留）；站稳：必须等首根收盘定型，未收盘根不判
    first_red = bool(first_in_win and op > 0 and (float(first_b[3]) / op - 1) * 100 >= FIRST_RED)
    first_hold = bool(first_in_win and op > 0 and bar_closed(first_ts)
                      and (float(first_b[2]) / op - 1) * 100 >= FIRST_HOLD)

    # 翻红：首根收盘压在开盘价下，09:35 后某根收盘由下往上翻上开盘价。先判翻红，
    # 已翻上开盘的票归翻红分支，不再进爬坡，避免爬坡卡不过再丢回翻红拖延迟。
    stood = False
    stood_time = ''
    stood_price = None
    if op > 0 and first_b and float(first_b[2]) <= op:
        for b in m1bars:
            if float(b[2]) > op and trig_min(b[0]) >= STANDOUT_MIN:
                stood = True
                stood_time = str(b[0])
                stood_price = float(b[2])
                break
    # 爬坡：首根收盘定型、收平/微涨 ≤0.3%，不追高；与摸尖/站稳/翻红互斥（已冲高走强或已翻上开盘的不走爬坡）
    f_ret = None; f_amp = None; f_flow = None
    if first_b and op > 0:
        f_hi = float(first_b[3]); f_lo = float(first_b[4]); f_cl = float(first_b[2])
        f_ret = (f_cl / op - 1) * 100
        f_amp = (f_hi / f_lo - 1) * 100 if f_lo > 0 else None
        f_flow = (op - f_lo) / op * 100
    ramp = bool(first_in_win and op > 0 and bar_closed(first_ts)
                and f_ret is not None and f_ret <= RAMP_FRET_MAX
                and not first_red and not first_hold and not stood)

    # 爬坡两档：G6 严选 > G3 标准；都不满足则 tier=None（候选被优化剔除，不推）
    ramp_tier = None
    if ramp:
        g6 = (f_ret <= G3_FRET_MAX and f_amp is not None and f_amp >= G6_FAMP_MIN
              and yamp is not None and yamp <= G6_YAMP_MAX)
        g3 = (f_ret <= G3_FRET_MAX and f_flow is not None and f_flow >= G3_FLOW_MIN)
        if g6:
            ramp_tier = 'G6'
        elif g3:
            ramp_tier = 'G3'

    # 首根1分钟K成交额（元）：vol(手)×100×首根收盘；仅作推送备注，不做门槛分级
    first_amt = None
    if first_b:
        try:
            fv = float(first_b[5]); fc = float(first_b[2])
            if fv > 0 and fc > 0:
                first_amt = fv * 100 * fc
        except Exception:
            first_amt = None
    # 强档：昨日全天成交 ≥1 亿（流动性充裕、盘口不易滑点）；5000万~1亿为普通可推档
    strong = bool(prev_amt and prev_amt >= STRONG_AMT)

    # 翻红根那一刻的累计涨幅（相对近10日最低收盘）；纯翻红信号按此强度闸门，
    # 不等翻红后盘中再爬到 CUM_MIN，避免延迟到已涨一两个点才推、进场没肉。
    stood_cum = round((stood_price / lo10 - 1) * 100, 2) if stood_price and lo10 and lo10 > 0 else None
    # 触发时间=首个命中事件的时刻：摸尖/站稳发生在首根（取首根时间）；仅翻红时取翻上开盘那根时间
    first_event_ts = str(first_b[0]) if (first_red or first_hold) and first_b else ''
    trig_time = first_event_ts or stood_time
    above_open = qt['now'] > op  # 当前价仍在开盘价上方（未跌破开盘）
    return {
        'code': code, 'name': qt.get('name') or NAMES.get(code) or code,
        'open': op, 'high': qt.get('high'), 'now': qt['now'], 'rt': qt['rt'],
        'aboveOpen': above_open,
        'firstRed': first_red, 'firstHold': first_hold, 'stood': stood, 'ramp': ramp,
        'rampTier': ramp_tier,
        'gap': gap,
        'rampFactor': {'fRet': round(f_ret, 2) if f_ret is not None else None,
                       'famp': round(f_amp, 2) if f_amp is not None else None,
                       'flow': round(f_flow, 2) if f_flow is not None else None,
                       'yamp': round(yamp, 2) if yamp is not None else None,
                       'gap': gap},
        'fRet': round(f_ret, 2) if f_ret is not None else None,
        'strong': strong, 'firstAmt': first_amt, 'prevAmt': prev_amt,
        'firstKnown': first_known, 'ma5Days': ma5_days, 'cum': cum, 'stoodCum': stood_cum,
        'trigTime': trig_time, 'firstTs': first_ts,
    }


def compute_rows():
    """跑一轮筛选 + 标签判定，返回命中 rows（不推送、不碰状态）。"""
    all_codes = active_codes()
    quotes = fetch_quotes(all_codes)
    if not quotes:
        print('行情为空，本轮跳过 @%d' % now_min())
        return []

    day_cache = ensure_day_baseline(all_codes)
    ma5 = day_cache['ma5']
    closes_map = day_cache['closes']
    prev_amt = day_cache.get('prev_amt', {})
    yamp_map = day_cache.get('yamp', {})
    prev_ret_map = day_cache.get('prev_ret', {})
    prev_oc_map = day_cache.get('prev_oc', {})

    # 实时筛选：昨日成交额 / MA5 天数；累计涨幅闸门按事件类型分级，在拉 m1 判标签后判定。
    # 流动性底线锚定昨日全天成交，不用今日早盘累计。
    cands = []
    for code in all_codes:
        qt = quotes.get(code)
        if not qt or qt['open'] <= 0:
            continue
        pa = prev_amt.get(code)
        if pa is None or pa < AMT_MIN:
            continue
        # MA5 天数不再前置剔除：摸尖放宽后不靠 MA5 天数拦票；天数仍传入供展示与站稳/翻红/爬坡分级闸门使用
        m = ma5.get(code)
        closes = closes_map.get(code) or []
        lo10 = min(closes[-min(10, len(closes)):]) if closes else None
        cum = band_cum(closes, qt['now'])
        cands.append((code, qt, m, cum, lo10, yamp_map.get(code)))

    # 并发拉 m1 判标签
    with ThreadPoolExecutor(max_workers=20) as ex:
        m1map = dict(zip([c for c, _q, _m, _cu, _l, _y in cands],
                         ex.map(fetch_m1, [c for c, _q, _m, _cu, _l, _y in cands])))

    rows = []
    for code, qt, m, cum, lo10, ya in cands:
        bars = m1map.get(code, [])
        if not bars:
            continue
        row = eval_trend(code, qt, bars, prev_amt.get(code), ma5_days=m, cum=cum,
                         lo10=lo10, yamp=ya)
        # 竞价情绪分档：偏弱档（前大涨/高开高走 + 低开 -1.5~-0.5）摸尖首根不追，
        # 保留站稳/翻红/爬坡复核；超跌档不拉黑。前日状态取不到不拦。
        mood = mood_bucket(row.get('gap'), prev_ret_map.get(code), prev_oc_map.get(code))
        row['mood'] = mood
        if ENABLE_AUCTION_GUARD and mood == 'weak' and row['firstRed']:
            print('偏弱档摸尖降权：%s gap=%s 前收涨=%s 前开收=%s'
                  % (code, row.get('gap'), prev_ret_map.get(code), prev_oc_map.get(code)))
            row['firstRed'] = False
        red = row['firstRed']; hold = row['firstHold']; stood = row['stood']; ramp = row['ramp']
        if not (red or hold or stood or ramp):
            continue
        famt = row.get('firstAmt')
        # 摸尖（服务端独立实时推）：只守昨日成交流动性底线；摸尖不卡首根成交、
        # 不再卡累计波段 ≥4.5%、不再卡 MA5 天数——刚摸尖的票先推，趋势强度由站稳/翻红分支复核。
        if red:
            # 摸尖放行后，同一只票的站稳/翻红仍按各自闸门复核；不达标清标签，避免绕过站稳累计闸门
            if row['firstHold'] and (cum is None or cum < CUM_MIN
                                     or (famt is not None and famt < FIRST_AMT_MIN)):
                row['firstHold'] = False
            if row['stood'] and (row['stoodCum'] is None or row['stoodCum'] < STOOD_CUM_MIN
                                 or (famt is not None and famt < FIRST_AMT_MIN)):
                row['stood'] = False
            rows.append(row)
            continue
        # 站稳 / 翻红（先于爬坡）：首根成交 ≥100 万（取不到放行）；累计强度闸门沿用原口径。
        # 已翻上开盘的票在此分支按翻红标准复核，不再落入爬坡被更严标准误杀。
        if famt is not None and famt < FIRST_AMT_MIN:
            continue
        if hold:
            if cum is None or cum < CUM_MIN:
                continue
            rows.append(row)
            continue
        elif stood:
            if row['stoodCum'] is None or row['stoodCum'] < STOOD_CUM_MIN:
                continue
            rows.append(row)
            continue
        # 爬坡：只剩没摸尖、没站稳、没翻红的平盘票。首根成交 ≥100 万兜底；
        # 累计波段 ≥8%；MA5 连涨 ≥4 天；首根涨幅区间
        if ramp:
            if famt is not None and famt < FIRST_AMT_MIN:
                continue
            if cum is None or cum < RAMP_CUM_MIN:
                continue
            if m is None or m < RAMP_MA5_MIN:
                continue
            f_ret_b = row.get('fRet')
            if f_ret_b is None or f_ret_b < RAMP_FRET_MIN or f_ret_b > RAMP_FRET_MAX_B:
                continue
            # 两档优化：G3/G6 之外的预埋候选一律不推（tier=None）
            if not row.get('rampTier'):
                continue
            rows.append(row)
            continue
    return rows


def scan_once():
    # 单次入口同样走时间窗闸：盘前/午休/盘后不扫描，防止手动或旧入口在盘前放出假信号
    if not in_window(now_min()):
        print('非交易窗口，本轮跳过 @%d' % now_min())
        return 0
    state = load_state()
    rows = compute_rows()
    if not rows:
        save_state(state)
        print('本轮命中 0 只 @%d' % now_min())
        return 0

    # 收集新事件（按事件分级去重）
    new_by_ev = {k: [] for k, _, _ in EVENTS}
    ev_state = state.setdefault('ev', {})
    FIRST_BAR_EVENTS = {'sharp', 'hold', 'ramp'}
    cur = now_min()
    for row in rows:
        per = ev_state.setdefault(row['code'], {})
        for key, _label, field in EVENTS:
            if not row[field] or per.get(key):
                continue
            # 首根类信号：只有当前仍在开盘 32 分钟窗内（≤10:02）才允许出。
            # 一旦过窗（下午轮次 / 重启补发），哪怕首根发生在 09:31，也一律不推、不落库。
            if key in FIRST_BAR_EVENTS and (cur > FIRST_BAR_DEADLINE
                                           or trig_min(row.get('trigTime')) > FIRST_BAR_DEADLINE):
                print('过期首根信号丢弃：%s %s @%s (cur=%d)' % (key, row['code'], row.get('trigTime'), cur))
                continue
            new_by_ev[key].append(row)

    pushed = 0
    for key, label, _field in EVENTS:
        items = new_by_ev[key]
        if not items:
            continue
        # 实体涨幅降序（与前端实体组一致）
        items.sort(key=lambda r: (r['rt'] or 0), reverse=True)
        # 每只票单独一条推送：标题带该只名字+代码，消息列表外面即可见
        for row in items:
            ok = push_one(label, row)
            if ok and append_trend_signal(row, key):
                ev_state[row['code']][key] = 1
                pushed += 1
                # 即时落盘去重标记 + 刷新心跳：长推送中途即便进程被重启/强杀，
                # 已推的票也不会在重启后被重扫重推；心跳持续新鲜，避免被 watcher 误判卡死。
                save_state(state)
                write_heartbeat()
            else:
                if not ok:
                    print('推送失败，下轮补推：%s %s' % (label, row['code']))
                else:
                    print('快照落库失败，下轮补落：%s %s' % (label, row['code']))

    save_state(state)
    print('本轮命中 %d 只，新推 %d 条事件 @%d' % (len(rows), pushed, now_min()))
    return pushed


def _rt_color(rt):
    """涨红 #EA6668 / 跌绿 #059669 / 平灰；色弱友好，禁用黄色。"""
    if rt is None:
        return '#6B7280'
    if rt > 0:
        return '#EA6668'
    if rt < 0:
        return '#059669'
    return '#6B7280'


def _amt_card(label_txt, val, primary=True):
    """成交额卡片：浅蓝底蓝字；主卡（首根放量）24px，次卡（昨日流动性）22px。"""
    bg = '#EFF4FF'
    col = '#2563EB'
    fs = '24px' if primary else '22px'
    val_col = '#6B7280' if str(val) == '暂缺' else col
    return (
        '<div style="background:%s;border-radius:12px;padding:14px 15px;margin:10px 0;'
        'display:flex;justify-content:space-between;align-items:center;">'
        '<span style="font-size:14px;color:#6B7280;">%s</span>'
        '<span style="font-size:%s;font-weight:700;color:%s;">%s</span></div>'
        % (bg, html.escape(str(label_txt)), fs, val_col, html.escape(str(val))))


def build_trend_html(row, label, pc, famt_v, pamt_v):
    """WxPusher HTML：成交额做成醒目大卡片；代码走原生 copy 按钮。"""
    name = html.escape(str(row['name']))
    rt = row['rt']
    rt_txt = ('%.2f%%' % rt) if rt is not None else '--'
    rt_col = _rt_color(rt)
    now_txt = ('%.3f' % row['now']) if row.get('now') is not None else '--'
    op_txt = ('%.3f' % row['open']) if row.get('open') is not None else '--'
    above = bool(row.get('aboveOpen'))
    state = '开盘上方' if above else '开盘下方'
    state_bg = '#E7F4EE' if above else '#F3F4F6'
    state_col = '#059669' if above else '#6B7280'
    tm = hhmm(row['trigTime']) if row.get('trigTime') else ''
    ma5 = row.get('ma5Days')
    cum = row.get('cum')
    info_bits = []
    if ma5 is not None:
        info_bits.append('MA5 连涨 %d 天' % ma5)
    if cum is not None:
        info_bits.append('累计 %+.2f%%' % cum)
    if row.get('fRet') is not None:
        info_bits.append('首根 %+.2f%%' % row['fRet'])
    _gap = gap_label(row.get('gap'))
    if _gap:
        info_bits.append(_gap)
    info_line = ('<div style="font-size:13px;color:#6B7280;margin:2px 0 6px;">%s</div>'
                 % ' · '.join(info_bits)) if info_bits else ''
    tstat = RAMP_TIER_STAT.get(row.get('rampTier')) if row.get('rampTier') else None
    risk_line = ''
    if tstat:
        risk_line = ('<div style="font-size:13px;color:#2563EB;background:#EFF4FF;'
            'border-radius:10px;padding:8px 12px;margin:4px 0 8px;">风控[%s] 平均回撤 %.2f%% · 最大回撤 %.2f%%（18日回测）</div>'
            % (tstat['label'], abs(tstat['dd_avg']), abs(tstat['dd_max'])))
    copy_btn = ('<copy data-clipboard-text="%s" '
        'style="background:#2563EB;color:#ffffff;border:none;border-radius:10px;'
        'padding:14px 22px;font-size:19px;margin-bottom:12px;display:block;">点我复制代码 %s</copy>'
        % (html.escape(pc), html.escape(pc)))
    return (
        '<div style="font-size:17px;line-height:1.7;color:#1A1B1C;">'
        '%s'
        '<div style="font-size:19px;font-weight:700;margin-bottom:6px;">%s</div>'
        '<div style="margin-bottom:6px;">现 <span style="font-size:21px;font-weight:700;">%s</span> '
        '<span style="color:%s;font-weight:700;font-size:18px;">%s</span>'
        '<span style="margin-left:10px;font-size:14px;color:#6B7280;">开 %s</span>'
        '<span style="margin-left:8px;font-size:13px;color:%s;background:%s;border-radius:8px;'
        'padding:2px 9px;">%s</span></div>'
        '%s%s%s%s'
        '<div style="font-size:13px;color:#6B7280;margin-top:6px;">触发 %s</div>'
        '<div style="font-size:13px;color:#6B7280;margin-top:2px;">仅作观察攒样本，不构成买入建议。</div>'
        '</div>'
        % (copy_btn, name, now_txt, rt_col, rt_txt, op_txt, state_col, state_bg, state, info_line, risk_line,
           _amt_card('首根成交·当前放量', famt_v, primary=True),
           _amt_card('昨日成交·流动性', pamt_v, primary=False),
           html.escape(tm)))


def gap_label(gap):
    """竞价 gap 位置备注：≥+0.3% 高开、≤-0.3% 低开、之间平开；取不到返回 None。"""
    if gap is None:
        return None
    if gap >= 0.3:
        return '竞价高开 %+.2f%%' % gap
    if gap <= -0.3:
        return '竞价低开 %+.2f%%' % gap
    return '竞价平开 %+.2f%%' % gap


def fmt_amt(v):
    """成交额（元）→ 亿/万 文案；取不到返回 暂缺。"""
    if not v or v <= 0:
        return '暂缺'
    if v >= 1e8:
        return '%.2f亿' % (v / 1e8)
    return '%d万' % round(v / 1e4)


def push_one(label, row):
    """单只票单独一条微信推送；列表标题只放名字+昨日成交，代码留在详情正文与复制按钮。返回是否发送成功。"""
    famt_v = fmt_amt(row.get('firstAmt'))
    pamt_v = fmt_amt(row.get('prevAmt'))
    famt = '首根成交 ' + famt_v
    pamt = '昨日成交 ' + pamt_v
    tm = (' ｜ 触发 ' + hhmm(row['trigTime'])) if row['trigTime'] else ''
    state = ' ｜ 开盘上方' if row.get('aboveOpen') else ''
    rt_txt = ('%.2f%%' % row['rt']) if row.get('rt') is not None else '--'
    now_txt = ('%.3f' % row['now']) if row.get('now') is not None else '--'
    op_txt = ('%.3f' % row['open']) if row.get('open') is not None else '--'
    pc = pure_code(row['code'])
    # 爬坡两档：档位标签 + 历史回测风控备注（平均回撤/最大回撤）
    tstat = RAMP_TIER_STAT.get(row.get('rampTier')) if row.get('rampTier') else None
    if tstat:
        label = '爬坡·' + tstat['label']
    short = tstat['label'] if tstat else SHORT_LABEL.get(label, label)
    # 摸尖标题挂首根瞬间放量（用户主战场，首根无量不推）；站稳/翻红标题挂昨日流动性；首根暂缺回退昨日成交
    if label == '首根摸尖' and famt_v != '暂缺':
        amt_tag = famt_v
    else:
        amt_tag = pamt_v if pamt_v != '暂缺' else '成交暂缺'
    title = '【%s·%s】%s' % (amt_tag, short, row['name'])
    info_bits = []
    if row.get('ma5Days') is not None:
        info_bits.append('MA5 连涨 %d 天' % row['ma5Days'])
    if row.get('cum') is not None:
        info_bits.append('累计 %+.2f%%' % row['cum'])
    if row.get('fRet') is not None:
        info_bits.append('首根 %+.2f%%' % row['fRet'])
    _gap = gap_label(row.get('gap'))
    if _gap:
        info_bits.append(_gap)
    info_txt = ('\n' + ' · '.join(info_bits)) if info_bits else ''
    risk_txt = ''
    if tstat:
        risk_txt = ('\n风控[%s] 平均回撤 %.2f%% · 最大回撤 %.2f%%（18日回测）'
                    % (tstat['label'], abs(tstat['dd_avg']), abs(tstat['dd_max'])))
    msg = '代码：%s\n%s 现 %s(%s) 开 %s%s%s\n%s ｜ %s%s%s' % (
        pc, row['name'], now_txt, rt_txt, op_txt, state, info_txt, famt, pamt, tm, risk_txt)
    msg += '\n仅作观察攒样本，不构成买入建议。'

    if notify_push is None:
        print('notify_push 未加载，无法推送：\n%s' % msg)
        return False
    # 不挂网页行情跳转：微信/鸿蒙内点整卡会跳到浏览器网页或下载推广，到不了交易买入；只留复制代码按钮。
    res = notify_push.push_wxpusher('%s %s' % (title, pc), msg, html=build_trend_html(row, label, pc, famt_v, pamt_v))
    print('推送 %s: %s' % (title, json.dumps(res, ensure_ascii=False)))
    return bool(res and res.get('ok'))


def pure_code(code):
    return code[2:] if len(code) > 2 and code[:2] in ('sh', 'sz') else code


def write_heartbeat():
    with open(HB_FILE, 'w') as f:
        f.write(str(round(time.time())))


def _sigterm(signum, frame):
    raise SystemExit('收到 SIGTERM，优雅退出')


def loop_forever():
    lock = open(LOCK_FILE, 'w')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print('已有 trend_push --loop 常驻在跑，本实例退出（防双开）', flush=True)
        return
    signal.signal(signal.SIGTERM, _sigterm)
    with open(PID_FILE, 'w') as f:
        f.write(str(os.getpid()))
    print('主升浪常驻进程启动 pid=%d（窗口内 %d 秒一轮）' % (os.getpid(), POLL_SLEEP), flush=True)
    write_heartbeat()
    start_day = datetime.date.today()
    try:
        while True:
            if datetime.date.today() != start_day:
                print('跨天，重新执行自身', flush=True)
                os.execv(sys.executable, [sys.executable] + sys.argv)
            t = now_min()
            try:
                if AUCTION_START <= t <= AUCTION_END:
                    if t >= 565 and not _auction_done:
                        snapshot_auction()
                    if not _auction_alert_sent():
                        push_auction_alert()
                if in_window(t):
                    scan_once()
                    time.sleep(POLL_SLEEP)
                else:
                    time.sleep(IDLE_SLEEP)
            except Exception as e:
                print('本轮异常不退出: %s' % e, flush=True)
                time.sleep(POLL_SLEEP)
            write_heartbeat()
    finally:
        try:
            os.remove(PID_FILE)
        except OSError:
            pass
    print('常驻进程结束', flush=True)


def loop_running():
    try:
        pid = int(open(PID_FILE).read().strip())
        os.kill(pid, 0)
    except Exception:
        return False
    try:
        hb = float(open(HB_FILE).read().strip())
    except Exception:
        return False
    return time.time() - hb < 180


def ensure():
    """看门狗：常驻不在则后台拉起。"""
    if loop_running():
        print('常驻在跑，无需拉起')
        return
    import subprocess
    log_fp = open(os.path.join(BASE, 'trend_push.log'), 'a', buffering=1)
    subprocess.Popen([sys.executable, os.path.join(BASE, 'trend_push.py'), '--loop'],
                     cwd=BASE, stdout=log_fp, stderr=subprocess.STDOUT,
                     start_new_session=True)
    print('已拉起常驻进程')


if __name__ == '__main__':
    if '--loop' in sys.argv:
        loop_forever()
    elif '--ensure' in sys.argv:
        ensure()
    else:
        scan_once()
