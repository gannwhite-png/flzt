# -*- coding: utf-8 -*-
"""中证 4 个股指期货「当月滚动合约」基差率日档 → Upstash `basis:hist`。

行格式：
  [日期, IF率, IH率, IC率, IM率, IF点, IH点, IC点, IM点, IF合约, IH合约, IC合约, IM合约]
  率 =（期货收盘 ÷ 现货收盘 − 1）× 100，保留 3 位小数；
  点 = 期货收盘 − 现货收盘（点），保留 2 位；合约 = 当日所用合约代码（如 IF2701）。
配对：IF↔000300、IH↔000016、IC↔000905、IM↔000852。

为什么不再用新浪「主力连续」（IF0/IH0/IC0/IM0）：
  主连按持仓量在季月合约间切换（2026-12-15 IF/IC/IM 切到 2703、IH 滞后一天），
  远季月天然多两三个月贴水，换月当天基差率会凭空跳 2~3 个百分点，序列不可比。
  这里改成固定「当月合约」：该月合约到期前 5 个自然日起，改用下月合约。
  换月当天仍会有 ~1 个点的期限结构台阶（当月收敛到 0、下月贴水最深），
  页面用换月标记说明；除此之外不再有季月跳变。

用法：
  python tools/gen_basis_hist.py --dry        只抓最近 5 个交易日打印，不写云端
  python tools/gen_basis_hist.py              抓 260 天并合并写入云端
  python tools/gen_basis_hist.py --back 120   回补最近 120 个交易日
"""
import datetime
import io
import json
import math
import os
import re
import sys
import urllib.request

KEY = 'basis:hist'
SCHEMA = 2
SRC = os.path.join(os.path.dirname(__file__), '..', 'index.html')
HDR = {'User-Agent': 'Mozilla/5.0', 'Referer': 'https://finance.sina.com.cn/'}
PAIRS = [('IF', 'sh000300'), ('IH', 'sh000016'),
         ('IC', 'sh000905'), ('IM', 'sh000852')]
ROLL_BEFORE_DAYS = 5          # 到期前 5 个自然日起改用下月合约


def http(u, timeout=25):
    req = urllib.request.Request(u, headers=HDR)
    return urllib.request.urlopen(req, timeout=timeout).read().decode('utf-8', 'replace')


def jsonp_arr(txt):
    m = re.search(r'\[[\s\S]*\]', txt)
    if not m:
        return []
    try:
        return json.loads(m.group(0))
    except ValueError:
        return []


def cred():
    s = io.open(SRC, 'r', encoding='utf-8', newline='').read()
    m = re.search(r'const SYNC = \{[\s\S]{0,500}?\};', s)
    if not m:
        raise SystemExit('index.html 里找不到 SYNC 配置')
    blk = m.group(0)
    return (re.search(r"url:\s*'([^']+)'", blk).group(1).rstrip('/'),
            re.search(r"(?:token|tok[a-zA-Z]*):\s*'([^']+)'", blk).group(1))


def rnd(x, nd):
    """四舍五入：用 floor(x*10^nd+0.5) 绕开 Python 的银行家舍入，
    与页面 toFixed 对齐。"""
    p = 10 ** nd
    return math.floor(x * p + 0.5) / p


def third_friday(y, m):
    d = datetime.date(y, m, 1)
    off = (4 - d.weekday()) % 7
    return d + datetime.timedelta(days=off + 14)


def pick_contract(prefix, d):
    """d 当天的当月/下月合约代码：当月合约剩余自然日 >= 5 用当月，否则用下月。"""
    exp = third_friday(d.year, d.month)
    if (exp - d).days >= ROLL_BEFORE_DAYS:
        y, m = d.year, d.month
    else:
        y, m = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
    return '%s%02d%02d' % (prefix, y % 100, m)


def fut_daily(sym):
    cb = 'x' + str(abs(hash(sym)) % 99999)
    u = ('https://stock2.finance.sina.com.cn/futures/api/jsonp.php/' + cb +
         '=/InnerFuturesNewService.getDailyKLine?symbol=' + sym)
    out = {}
    try:
        raw = jsonp_arr(http(u))
    except Exception:
        return out
    for r in raw:
        d, c = str(r.get('d') or ''), r.get('c')
        try:
            c = float(c)
        except (TypeError, ValueError):
            continue
        if len(d) == 10 and c > 0:
            out[d] = c
    return out


def spot_daily(sym, n=420):
    cb = 'y' + str(abs(hash(sym)) % 99999)
    u = ('https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20' + cb +
         '=/CN_MarketDataService.getKLineData?symbol=' + sym +
         '&scale=240&ma=no&datalen=' + str(n))
    out = {}
    for r in jsonp_arr(http(u)):
        d, c = str(r.get('day') or ''), r.get('close')
        try:
            c = float(c)
        except (TypeError, ValueError):
            continue
        if len(d) == 10 and c > 0:
            out[d] = c
    return out


def build(back=260):
    spots = {p: spot_daily(sym) for p, sym in PAIRS}
    dates = sorted(spots['IF'].keys())
    if not dates:
        raise SystemExit('现货日线为空')
    series = {}
    for p, _ in PAIRS:
        need = set()
        for ds in dates:
            d = datetime.date.fromisoformat(ds)
            need.add(pick_contract(p, d))
        fut = {}
        for sym in sorted(need):
            fut[sym] = fut_daily(sym)
        rows = {}
        miss = 0
        for ds in dates:
            d = datetime.date.fromisoformat(ds)
            sym = pick_contract(p, d)
            fc = fut.get(sym, {}).get(ds)
            sc = spots[p].get(ds)
            if not fc or not sc:
                miss += 1
                continue
            rows[ds] = (rnd((fc / sc - 1) * 100, 3), rnd(fc - sc, 2), sym)
        series[p] = rows
        print('  %-2s 合约 %2d 个 → 对齐 %3d 天（缺 %d）' % (p, len(need), len(rows), miss))
    days = dates[-back:]
    out = []
    for ds in days:
        if not all(ds in series[p] for p, _ in PAIRS):
            continue
        row = [ds] + [series[p][ds][0] for p, _ in PAIRS] + \
              [series[p][ds][1] for p, _ in PAIRS] + \
              [series[p][ds][2] for p, _ in PAIRS]
        out.append(row)
    return out


def upstash(url, token, path, method='GET', body=None):
    req = urllib.request.Request(url + path, method=method,
                                 data=(body.encode('utf-8') if body else None))
    req.add_header('Authorization', 'Bearer ' + token)
    if body:
        req.add_header('Content-Type', 'text/plain')
    with urllib.request.urlopen(req, timeout=25) as r:
        return r.read().decode('utf-8', 'replace')


def main():
    dry = '--dry' in sys.argv
    back = 260
    if '--back' in sys.argv:
        back = int(sys.argv[sys.argv.index('--back') + 1])
    print('抓取日线（当月/下月单合约 + 现货指数）…')
    rows = build(back)
    print('对齐 %d 个交易日：%s ~ %s' % (len(rows), rows[0][0], rows[-1][0]))
    for r in rows[-5:]:
        print('  %s  IF %+7.3f%%(%+7.1fpt %s)  IH %+7.3f%%(%+7.1fpt %s)  '
              'IC %+7.3f%%(%+7.1fpt %s)  IM %+7.3f%%(%+7.1fpt %s)'
              % (r[0], r[1], r[5], r[9], r[2], r[6], r[10],
                 r[3], r[7], r[11], r[4], r[8], r[12]))
    # 换月日（合约变化）
    rolls = []
    for i in range(1, len(rows)):
        if len(rows[i]) >= 13 and len(rows[i - 1]) >= 13 and rows[i][9] != rows[i - 1][9]:
            rolls.append(rows[i][0] + ' ' + rows[i - 1][9][2:] + '→' + rows[i][9][2:])
    print('最近换月：' + ('、'.join(rolls[-6:]) if rolls else '无'))
    if dry:
        print('--dry：不写云端')
        return 0
    url, token = cred()
    raw = upstash(url, token, '/get/' + KEY)
    old = None
    if raw:
        o = json.loads(raw)
        # Upstash 的 /get 返回 {"result": "<值>"} 信封，值是字符串，还要再解一层
        if isinstance(o, dict) and 'result' in o:
            o = json.loads(o['result']) if isinstance(o['result'], str) and o['result'] else None
        old = o if isinstance(o, dict) else None
    hist = {}
    # 口径升级（v2）：旧行是主力连续，含季月跳变，不能和新行混在一起，整表重建
    if old and old.get('v') == SCHEMA and isinstance(old.get('days'), list):
        for r in old['days']:
            if isinstance(r, list) and r and len(str(r[0])) == 10:
                hist[str(r[0])] = r
    before = len(hist)
    for r in rows:
        hist[r[0]] = r                      # 新算的覆盖同日旧值
    merged = [hist[k] for k in sorted(hist)][-500:]
    payload = json.dumps({'v': SCHEMA, 'days': merged}, ensure_ascii=False)
    upstash(url, token, '/set/' + KEY, 'POST', payload)
    print('已写入 %s：%d 行（原有同口径 %d，本次 %d，合并后 %d）'
          % (KEY, len(merged), before, len(rows), len(merged)))
    return 0


if __name__ == '__main__':
    sys.exit(main())
