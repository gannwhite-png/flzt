# -*- coding: utf-8 -*-
"""中证 4 个股指期货「日线基差率」日档 → Upstash `basis:hist`。

行格式：[日期, IF, IH, IC, IM]，值 =（期货收盘 ÷ 现货收盘 − 1）× 100，保留 3 位小数。
配对：IF↔000300、IH↔000016、IC↔000905、IM↔000852。

口径与页面 basisLoad('day') 完全一致：同一天两边都有收盘价才落一行，对不上就丢，不插值。
期货走新浪 InnerFuturesNewService.getDailyKLine（主连），现货走新浪 CN_MarketDataService.getKLineData（scale=240）。

它是**缓存**不是唯一数据源：页面每次仍会自己抓 260 天日线，云端这份只是让「首屏」和
「另一台设备」不用等 8 个接口。所以缺一天不影响任何读数，不必追着补。

用法：
  python tools/gen_basis_hist.py --dry        只抓最近 5 个交易日打印，不写云端
  python tools/gen_basis_hist.py              抓 260 天并合并写入云端
  python tools/gen_basis_hist.py --back 120   回补最近 120 个交易日
"""
import io
import json
import math
import os
import re
import sys
import urllib.request

KEY = 'basis:hist'
SRC = os.path.join(os.path.dirname(__file__), '..', 'index.html')
HDR = {'User-Agent': 'Mozilla/5.0', 'Referer': 'https://finance.sina.com.cn/'}
PAIRS = [('IF', 'IF0', 'sh000300'), ('IH', 'IH0', 'sh000016'),
         ('IC', 'IC0', 'sh000905'), ('IM', 'IM0', 'sh000852')]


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
    # _FL_LOCAL_CRED (green build)：优先本机服务，没有才回退读 index.html
    _u = (os.environ.get('UPSTASH_REDIS_REST_URL') or os.environ.get('UPSTASH_URL') or '').strip()
    _t = (os.environ.get('UPSTASH_REDIS_REST_TOKEN') or os.environ.get('UPSTASH_TOKEN') or '').strip()
    if _u and _t:
        return _u.rstrip('/'), _t
    s = io.open(SRC, 'r', encoding='utf-8', newline='').read()
    m = re.search(r'const SYNC = \{[\s\S]{0,400}?\};', s)
    if not m:
        raise SystemExit('index.html 里找不到 SYNC 配置')
    blk = m.group(0)
    return (re.search(r"url:\s*'([^']+)'", blk).group(1).rstrip('/'),
            re.search(r"(?:token|tok[a-zA-Z]*):\s*'([^']+)'", blk).group(1))


def r3(x):
    """四舍五入到 3 位：用 floor(x*1000+0.5) 绕开 Python 的银行家舍入，
    与页面 toFixed(3)（半数向 +∞）对齐。"""
    return math.floor(x * 1000 + 0.5) / 1000


def fut_daily(sym):
    cb = 'x' + str(abs(hash(sym)) % 99999)
    u = ('https://stock2.finance.sina.com.cn/futures/api/jsonp.php/' + cb +
         '=/InnerFuturesNewService.getDailyKLine?symbol=' + sym)
    out = {}
    for r in jsonp_arr(http(u)):
        d, c = str(r.get('d') or ''), r.get('c')
        try:
            c = float(c)
        except (TypeError, ValueError):
            continue
        if len(d) == 10 and c > 0:
            out[d] = c
    return out


def spot_daily(sym, n=280):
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
    series = {}
    for key, fsym, ssym in PAIRS:
        f = fut_daily(fsym)
        s = spot_daily(ssym)
        row = {}
        for d, fc in f.items():
            sc = s.get(d)
            if not sc:
                continue
            row[d] = r3((fc / sc - 1) * 100)
        series[key] = row
        print('  %-2s 期货 %3d 天 / 现货 %3d 天 → 对齐 %3d 天'
              % (key, len(f), len(s), len(row)))
    days = sorted(set().union(*[set(v.keys()) for v in series.values()]))[-back:]
    rows = []
    for d in days:
        rows.append([d] + [series[k].get(d) for k, _, _ in PAIRS])
    return rows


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
    print('抓取日线（主连 + 现货指数）…')
    rows = build(back)
    print('对齐 %d 个交易日：%s ~ %s' % (len(rows), rows[0][0], rows[-1][0]))
    for r in rows[-5:]:
        print('  ' + '  '.join('—' if x is None else (x if isinstance(x, str) else '%+.3f' % x) for x in r))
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
    if old and isinstance(old.get('days'), list):
        for r in old['days']:
            if isinstance(r, list) and r and len(str(r[0])) == 10:
                hist[str(r[0])] = r
    before = len(hist)
    for r in rows:
        hist[r[0]] = r                      # 新算的覆盖同日旧值
    merged = [hist[k] for k in sorted(hist)][-500:]
    payload = json.dumps({'v': 1, 'days': merged}, ensure_ascii=False)
    upstash(url, token, '/set/' + KEY, 'POST', payload)
    print('已写入 %s：%d 行（原有 %d，本次 %d，合并后 %d）'
          % (KEY, len(merged), before, len(rows), len(merged)))
    return 0


if __name__ == '__main__':
    sys.exit(main())
