#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
把云端当日信号（正式信号 + 低开高走 + 大盘状态）打包成统一 cloud_signals.json，
推送到 GitHub 仓库固定路径，供手机 APP 通过固定 URL 拉取，实现"手机与云端同步"。

信号来源优先级：
  1. 收盘绩效 today_perf_<date>.json（带触发后最高/收盘/达标状态）——收盘后用；
  2. 盘中兜底：signal_state.json 的 position（当日已推送持仓）+ day_signals.json 台账补全，
     绩效字段留空，不估算、不 0 填充。
大盘状态优先取自 signal_state.json 的 market 段（state/pullback/rebound/hsi/hstech/...）；
状态尚未刷成今日时，指数数值回退腾讯实时快照取值（对今日开盘口径），不再置空，
避免开盘首轮云端大盘显示「—」；实时也取不到才置空并标陈旧。
tag（暴跌/反弹启动/弱市/回落段/正常）由后端状态算好。

用法：
  python3 push_cloud_signals.py            # 默认今天
  python3 push_cloud_signals.py 20261124   # 指定日期
无变化则不产生提交。
"""
import json, os, sys, subprocess, datetime

try:
    import trend_push as _tp
    _US_CODES = _tp.US_CODES
except Exception:
    _US_CODES = set()

try:
    import sector_pref as _sp
except Exception:
    _sp = None


def _tag(name, scenario="diverge"):
    """给信号条目补板块 / 档位 / 板块标签；离线分层，不改触发闸门。"""
    if _sp is None:
        return "", 2, ""
    sec = _sp.sector(name or "")
    tier = _sp.tier(sec, scenario)
    return sec, tier, _sp.SECTOR_LABEL.get(sec, sec)

BT = '/home/user/.doubao/agent_mode/workspace/bt_data'
REPO = '/home/user/.doubao/agent_mode/workspace/gh_backup_repo'
OUT_DIR = os.path.join(REPO, 'signals')
OUT = os.path.join(OUT_DIR, 'cloud_signals.json')


def _load_json(fn, default=None):
    try:
        with open(fn, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return default


def name_map():
    """code(带前缀) -> name；同时建 code6 -> code 反查。"""
    m, m6 = {}, {}
    lst = _load_json(os.path.join(BT, 'hk_etf_list.json'), [])
    if isinstance(lst, list):
        for it in lst:
            if isinstance(it, list) and len(it) >= 2:
                code, name = it[0], it[1]
                m[code] = name
                m6[code[2:] if code[:2] in ('sh', 'sz') else code] = code
    return m, m6


def code6_of(code):
    return code[2:] if code[:2] in ('sh', 'sz') else code


def time_of(bt):
    bt = bt or ''
    return bt[8:10] + ':' + bt[10:12] if len(bt) >= 12 else ''


def market_tag(mk):
    if not mk:
        return '正常'
    if mk.get('state') == 'crash':
        return '暴跌'
    if mk.get('reslide'):
        return '回踩掉头'
    if mk.get('rebound'):
        return '反弹启动'
    if mk.get('state') == 'weak':
        return '弱市'
    if mk.get('pullback'):
        return '回落段'
    return '正常'


def fetch_live_index():
    """state 尚未刷新成今日（开盘首轮/跨日残留）时，回退腾讯指数快照实时取
    恒生指数、恒生科技涨跌幅。口径与后端一致：对今日开盘价，不按昨收。
    取不到/旧帧（now、open 非正）返回 None，不估算、不 0 填充。"""
    import urllib.request
    url = 'https://qt.gtimg.cn/q=r_hkHSI,r_hkHSTECH'
    req = urllib.request.Request(url, headers={
        'User-Agent': 'Mozilla/5.0', 'Referer': 'https://gu.qq.com/'})
    try:
        raw = urllib.request.urlopen(req, timeout=8).read()
        text = raw.decode('gbk', 'ignore')
        out = {}
        for line in text.split('\n'):
            if '~' not in line:
                continue
            p = line.split('~')
            if len(p) <= 5:
                continue
            try:
                now, op = float(p[3]), float(p[5])
            except Exception:
                continue
            if now <= 0 or op <= 0:
                continue
            pct = round((now / op - 1) * 100, 2)
            if 'r_hkHSTECH' in line:
                out['hstech'] = pct
            elif 'r_hkHSI' in line:
                out['hsi'] = pct
        return out or None
    except Exception:
        return None


def from_perf(rows, nm, m6, scenario="diverge"):
    out = []
    for r in rows or []:
        code6 = r.get('code') or ''
        code = m6.get(code6, code6)
        name = r.get('name') or nm.get(code) or ''
        sec, tier, slbl = _tag(name, scenario)
        out.append({
            'code': code, 'code6': code6,
            'name': name,
            'kind': r.get('kind', ''), 'time': r.get('time', ''),
            'trig': r.get('trig'), 'entry': r.get('trig'),
            'target': r.get('target'), 'stop': r.get('stop'),
            'high': r.get('high'), 'close': r.get('close'),
            'hi_pct': r.get('hi_pct'), 'cl_pct': r.get('cl_pct'),
            'dip_pct': r.get('dip_pct'), 'status': r.get('status', ''),
            'sector': sec, 'tier': tier, 'sector_label': slbl,
            'source': 'perf',
        })
    return out


def from_position(state, day_signals, nm, state_today, day_today, scenario="diverge"):
    """盘中兜底：position 为主，day_signals 台账补全未覆盖项。

    仅当日台账才取用：跨日开盘后、今日尚未出信号时，昨日残留不得带入云端。
    """
    pos = state.get('position', {}) if (isinstance(state, dict) and state_today) else {}
    day_list = day_signals if day_today else []
    out, seen = [], set()
    for code, p in pos.items():
        key = code + p.get('kind', '')
        seen.add(key)
        name = nm.get(code, '')
        sec, tier, slbl = _tag(name, scenario)
        out.append({
            'code': code, 'code6': code6_of(code),
            'name': name,
            'kind': p.get('kind', ''), 'time': time_of(p.get('trig_bt')),
            'trig': p.get('trig'), 'entry': p.get('entry'),
            'target': p.get('target'), 'stop': p.get('stop'),
            'high': None, 'close': None, 'hi_pct': None, 'cl_pct': None,
            'dip_pct': None, 'status': p.get('status', 'holding'),
            'sector': sec, 'tier': tier, 'sector_label': slbl,
            'source': 'live',
        })
    for p in (day_list or []):
        code = p.get('code', '')
        key = code + p.get('kind', '')
        if key in seen:
            continue
        seen.add(key)
        name = nm.get(code, '')
        sec, tier, slbl = _tag(name, scenario)
        out.append({
            'code': code, 'code6': code6_of(code),
            'name': name,
            'kind': p.get('kind', ''), 'time': time_of(p.get('confirm_bt')),
            'trig': p.get('trig_price'), 'entry': p.get('trig_price'),
            'target': None, 'stop': None,
            'high': None, 'close': None, 'hi_pct': None, 'cl_pct': None,
            'dip_pct': None, 'status': p.get('status', 'holding'),
            'sector': sec, 'tier': tier, 'sector_label': slbl,
            'source': 'live',
        })
    return out


def from_trend(trend_doc, today, scenario="diverge"):
    """主升浪台账（摸尖/站稳/翻红/爬坡）：只取当日，跨日残留不带入云端。"""
    if not isinstance(trend_doc, dict):
        return []
    if str(trend_doc.get('date', '')).replace('-', '') != today:
        return []
    out = []
    for p in trend_doc.get('signals', []) or []:
        if p.get('code') in _US_CODES:
            continue  # 美股 QDII 不进主升浪云端看板
        name = p.get('name', '')
        sec, tier, slbl = _tag(name, scenario)
        out.append({
            'code': p.get('code'), 'name': name,
            'events': p.get('events', []) or [], 'rt': p.get('rt'),
            'open': p.get('open'), 'trigTime': p.get('trigTime'),
            'strong': bool(p.get('strong')), 'firstAmt': p.get('firstAmt'),
            'prevAmt': p.get('prevAmt'), 'high': p.get('high'),
            'now': p.get('trig_now'), 'aboveOpen': p.get('aboveOpen'),
            'firstTs': p.get('firstTs', ''),
            'sector': sec, 'tier': tier, 'sector_label': slbl,
        })
    return out


def main():
    date = sys.argv[1] if len(sys.argv) > 1 else datetime.datetime.now().strftime('%Y%m%d')
    perf_f = os.path.join(BT, 'today_perf_%s.json' % date)
    lowup_f = os.path.join(BT, 'lowup_recalc.json')
    state_f = os.path.join(BT, 'signal_state.json')
    day_f = os.path.join(BT, 'day_signals.json')
    trend_f = os.path.join(BT, 'trend_signals.json')

    nm, m6 = name_map()
    perf = _load_json(perf_f)
    state = _load_json(state_f, {})
    day = _load_json(day_f, {})
    day_signals = day.get('signals', []) if isinstance(day, dict) else []
    trend_doc = _load_json(trend_f, {})

    # 台账日期是否为今日（兼容 2026-11-26 / 20261126 两种写法）
    def _is_today(v):
        return bool(v) and str(v).replace('-', '') == date
    state_today = _is_today(state.get('date')) if isinstance(state, dict) else False
    day_today = _is_today(day.get('date')) if isinstance(day, dict) else False

    # 大盘段：状态为今日时直接取 state.market（含状态/回落/反弹判断）；
    # 状态尚未刷新成今日（开盘首轮/跨日残留）时，状态判断按默认 normal，
    # 但指数数值回退实时快照取值，不再置空，避免开盘首轮云端大盘显示「—」；
    # 实时也取不到才置空并标陈旧。
    if state_today:
        mk = state.get('market', {}) if isinstance(state, dict) else {}
        market = {
            'state': mk.get('state', 'normal'),
            'pullback': mk.get('pullback', False),
            'rebound': mk.get('rebound', False),
            'reslide': mk.get('reslide', False),
            'hsi': mk.get('hsi'), 'hstech': mk.get('hstech'),
            'hsi_pull': mk.get('hsi_pull'), 'hstech_pull': mk.get('hstech_pull'),
            'pull_low': mk.get('pull_low'),
            'tag': market_tag(mk),
            'stale': False,
        }
    else:
        live = fetch_live_index()
        market = {
            'state': 'normal', 'pullback': False, 'rebound': False,
            'hsi': (live or {}).get('hsi'), 'hstech': (live or {}).get('hstech'),
            'hsi_pull': None, 'hstech_pull': None,
            'pull_low': None, 'tag': '正常',
            'stale': live is None,
        }

    # 情景分档（分化/普跌/普涨）：用于板块分层排序与卡片标注，不改触发闸门
    if _sp is not None:
        scenario = _sp.judge_scenario(market)
        scenario_label = _sp.SCENARIO_LABEL.get(scenario, '情景未定')
    else:
        scenario, scenario_label = 'unknown', '情景未定'
    trend_rows = from_trend(trend_doc, date, scenario)

    if perf and perf.get('rows'):
        signals = from_perf(perf['rows'], nm, m6, scenario)
        summary = perf.get('summary', {})
        source = 'perf'
        # 低开高走为收盘回算归档，仅收盘绩效阶段带出；盘中 live 不沿用历史残留
        lowup = []
        if os.path.exists(lowup_f):
            raw = _load_json(lowup_f, [])
            lowup = raw if isinstance(raw, list) else raw.get('rows', raw.get('records', []))
    else:
        signals = from_position(state, day_signals, nm, state_today, day_today, scenario)
        summary = {'total': len(signals), 'signal_count': len(signals)}
        source = 'live'
        lowup = []

    # 分层排序：档位 1 优先 → 4 压后；同档保持原台账顺序（稳定排序）
    signals.sort(key=lambda r: (r.get('tier', 2),))
    trend_rows.sort(key=lambda r: (r.get('tier', 2),))

    cloud = {
        'date': date,
        'generated_at': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'schema': 2,
        'source': source,
        'scenario': scenario,
        'scenario_label': scenario_label,
        'market': market,
        'summary': summary,
        'lowup_count': len(lowup),
        'signal_count': len(signals),
        'lowup': lowup,
        'signals': signals,
        'trend': trend_rows,
    }

    os.makedirs(OUT_DIR, exist_ok=True)
    old = None
    if os.path.exists(OUT):
        old = open(OUT, encoding='utf-8').read()
    new = json.dumps(cloud, ensure_ascii=False, indent=2)
    if old == new:
        print('内容无变化，跳过推送')
        return 0
    open(OUT, 'w', encoding='utf-8').write(new)
    print('已写出: %s  来源 %s  正式%d只 低开高走%d只 大盘[%s]' % (
        OUT, source, cloud['signal_count'], cloud['lowup_count'], market['tag']))

    subprocess.run(['git', 'add', 'signals/cloud_signals.json'], cwd=REPO, check=True)
    if subprocess.run(['git', 'diff', '--cached', '--quiet'], cwd=REPO).returncode == 0:
        print('无变化，跳过提交')
        return 0
    msg = '云端信号同步 %s %s' % (date, datetime.datetime.now().strftime('%H:%M'))
    subprocess.run(['git', 'commit', '-q', '-m', msg], cwd=REPO, check=True)
    r = subprocess.run(['git', 'push', 'origin', 'main'], cwd=REPO,
                       capture_output=True, text=True)
    if r.returncode != 0:
        print('推送失败:', r.stderr.strip()[:300])
        return 1
    print('推送成功')

    # 刷新 jsdelivr CDN 缓存，让手机端立即拿到最新
    import urllib.request
    purge_url = ('https://purge.jsdelivr.net/gh/LUJINlllwoa/etf-signal-backup@main'
                 '/signals/cloud_signals.json')
    try:
        with urllib.request.urlopen(purge_url, timeout=20) as resp:
            pr = json.loads(resp.read().decode('utf-8'))
        print('CDN刷新:', pr.get('status', 'unknown'))
    except Exception as e:
        print('CDN刷新失败(不影响raw通道):', str(e)[:120])
    return 0


if __name__ == '__main__':
    sys.exit(main())
