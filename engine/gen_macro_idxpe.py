# -*- coding: utf-8 -*-
"""12 个指数的 PE-TTM 全量历史 → Upstash `macro:idxpe`（V2.33 慢变量「指数PE」档）。

数据源分工（都是实测出来的，不是照抄文档）：
  · 中证指数官网 index-perf 的 `peg`（官方滚动市盈率，日频）→ 9 只
      000001 上证指数 2011-06-28 起 3689 点 / 000016 上证50 2011-06-28 起
      000300 沪深300 / 000905 中证500 / 000852 中证1000 2012-06-29 起
      000680 科创综指 2024-10-23 起（指数本身就这么新，已是全量）
      000688 科创50 2020-07-06 起 / 000698 科创100 2023-07-07 起
      899050 北证50 2022-11-21 起（北证50 也在中证官网，不必去北交所）
  · 蛋卷 djapi pe_history（周频）→ 3 只深证系
      399001 深证成指 / 399330 深证100 / 399006 创业板指
      中证官网对 399xxx 返回 0 行（深证系由国证编制，不归中证），
      国证官网 www.cnindex.com.cn 是 require.js 打包的 SPA、接口逆向不出来，
      所以只能用蛋卷 —— **代价是这三只只有 2016-12 起**（蛋卷十年档上限）。

口径提醒（页面必须写明）：中证官方 peg 与蛋卷 PE 对同一指数差 2~7%
（沪深300 实测：2016–2021 中证高 5~7%，2023 后≈0，现 13.02 vs 13.37），
所以 9 只走中证、3 只走蛋卷时，**跨线比绝对值要留这个误差**，看形态与相对高低没问题。

输出（周频，避免 12×4200 个日频点把 payload 撑到 400KB）：
  {v:1, ts, day, n:周数, d:[日期...],
   s:{'000001':[PE|null,...], ...}     与 d 等长，null = 该周无值
   meta:{'000001':{n:'上证指数', src:'csindex', f:'2011-06-28'}, ...}}

用法：
  python tools/gen_macro_idxpe.py --dry
  python tools/gen_macro_idxpe.py
  python tools/gen_macro_idxpe.py --strict
"""
import io
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime

KEY = 'macro:idxpe'
CS_URL = 'https://www.csindex.com.cn/csindex-home/perf/index-perf'
DJ_BASE = 'https://danjuanfunds.com/djapi/index_eva/pe_history/'
HDR = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                     'Chrome/120 Safari/537.36',
       'Referer': 'https://www.csindex.com.cn/'}
DJ_HDR = {'User-Agent': HDR['User-Agent'], 'Referer': 'https://danjuanfunds.com/'}
SRC = os.path.join(os.path.dirname(__file__), '..', 'index.html')

CS_START = '20000101'       # 各指数真实首日由接口决定（最早的 2011-06-28）
MIN_PTS = 60                # 单只少于 60 周视为抓取异常 → 该只不写（沿用云端旧值）
MIN_TOTAL = 8               # 少于 8 只有效，整批拒绝覆盖

# (代码, 名称, 源, 蛋卷符号)
IDX = [
    ('000001', '上证指数', 'cs', ''),
    ('000016', '上证50', 'cs', ''),
    ('000300', '沪深300', 'cs', ''),
    ('000905', '中证500', 'cs', ''),
    ('000852', '中证1000', 'cs', ''),
    ('000680', '科创综指', 'cs', ''),
    ('000688', '科创50', 'cs', ''),
    ('000698', '科创100', 'cs', ''),
    ('899050', '北证50', 'cs', ''),
    ('399001', '深证成指', 'dj', 'SZ399001'),
    ('399330', '深证100', 'dj', 'SZ399330'),
    ('399006', '创业板指', 'dj', 'SZ399006'),
]


def http(u, timeout=60, hdr=None):
    req = urllib.request.Request(u, headers=hdr or HDR)
    return urllib.request.urlopen(req, timeout=timeout).read()


def cred():
    u = (os.environ.get('UPSTASH_REDIS_REST_URL') or os.environ.get('UPSTASH_URL') or '').strip()
    t = (os.environ.get('UPSTASH_REDIS_REST_TOKEN') or os.environ.get('UPSTASH_TOKEN') or '').strip()
    if u and t:
        return u.rstrip('/'), t
    if not os.path.exists(SRC):
        raise SystemExit('缺少凭据：没有 UPSTASH_REDIS_REST_URL/TOKEN，且找不到 index.html')
    s = io.open(SRC, 'r', encoding='utf-8', newline='').read()
    m = re.search(r'const SYNC = \{[\s\S]{0,400}?\};', s)
    if not m:
        raise SystemExit('index.html 里找不到 SYNC 配置')
    blk = m.group(0)
    return (re.search(r"url:\s*'([^']+)'", blk).group(1).rstrip('/'),
            re.search(r"(?:token|tok[a-zA-Z]*):\s*'([^']+)'", blk).group(1))


def kv_get(url, tok, key=KEY):
    u = url + '/get/' + urllib.parse.quote(key, safe='')
    r = urllib.request.Request(u, headers={'Authorization': 'Bearer ' + tok})
    j = json.loads(urllib.request.urlopen(r, timeout=25).read().decode('utf-8'))
    res = j.get('result')
    if res is None or res == '':
        return None
    if isinstance(res, str):
        return json.loads(res)
    return res


def kv_set(url, tok, payload, key=KEY):
    u = url + '/set/' + urllib.parse.quote(key, safe='')
    body = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    r = urllib.request.Request(u, data=body, method='POST',
                               headers={'Authorization': 'Bearer ' + tok,
                                        'Content-Type': 'text/plain'})
    return urllib.request.urlopen(r, timeout=45).read().decode('utf-8')


def wk(d):
    iso = datetime.strptime(d, '%Y-%m-%d').isocalendar()
    return (iso[0], iso[1])


def fetch_cs(code):
    """中证 index-perf：日频 peg → {(年,周): (日期, 值)}"""
    u = CS_URL + '?' + urllib.parse.urlencode({'indexCode': code,
                                               'startDate': CS_START,
                                               'endDate': time.strftime('%Y%m%d')})
    j = json.loads(http(u).decode('utf-8', 'replace'))
    arr = (j or {}).get('data') or []
    daily = {}
    for x in arr:
        d = str(x.get('tradeDate') or '').strip()
        try:
            pe = round(float(x.get('peg')), 2)
        except (TypeError, ValueError):
            continue
        if len(d) != 8 or pe <= 0:
            continue
        daily['%s-%s-%s' % (d[:4], d[4:6], d[6:])] = pe
    out = {}
    for d in sorted(daily):
        out[wk(d)] = (d, daily[d])       # 同一周后面的日期覆盖前面的 → 留周五
    return out, len(daily)


def fetch_dj(sym):
    """蛋卷：周频 → {(年,周): (日期, 值)}"""
    u = DJ_BASE + sym + '?day=all'
    j = json.loads(http(u, hdr=DJ_HDR).decode('utf-8', 'replace'))
    arr = ((j or {}).get('data') or {}).get('index_eva_pe_growths') or []
    out = {}
    for x in arr:
        try:
            ts = int(x.get('ts'))
            pe = round(float(x.get('pe')), 2)
        except (TypeError, ValueError):
            continue
        d = time.strftime('%Y-%m-%d', time.gmtime(ts / 1000 + 8 * 3600))
        if pe <= 0:
            continue
        out[wk(d)] = (d, pe)
    return out, len(arr)


def main():
    dry = '--dry' in sys.argv
    strict = '--strict' in sys.argv
    data = {}
    meta = {}
    bad = []
    for code, name, src, sym in IDX:
        try:
            if src == 'cs':
                rows, raw = fetch_cs(code)
                srctag = '中证官方 peg'
            else:
                rows, raw = fetch_dj(sym)
                srctag = '蛋卷 PE'
        except Exception as e:
            print('  ! %s %s 抓取失败：%s' % (code, name, e), flush=True)
            bad.append(code)
            rows, raw = {}, 0
            srctag = ''
        if len(rows) < MIN_PTS:
            print('  ! %s %s 只有 %d 周（原始 %d 行），跳过' % (code, name, len(rows), raw), flush=True)
            bad.append(code)
            continue
        ks = sorted(rows)
        data[code] = rows
        meta[code] = {'n': name, 'src': srctag,
                      'f': rows[ks[0]][0], 'l': rows[ks[-1]][0], 'n_': len(rows)}
        print('  %-7s %-6s %-12s %4d 周  %s → %s  末值 %s'
              % (code, name, srctag, len(rows), rows[ks[0]][0], rows[ks[-1]][0],
                 rows[ks[-1]][1]), flush=True)
        time.sleep(0.35)

    if len(data) < MIN_TOTAL:
        msg = '只有 %d 只有效（%s），拒绝覆盖云端' % (len(data), ','.join(bad))
        print(json.dumps({'ok': False, 'err': msg}, ensure_ascii=False))
        if strict:
            sys.exit(1)
        return

    # 周并集（各源同一交易日历，但起点不同 → 取并集，缺的填 null）
    buckets = sorted({k for rows in data.values() for k in rows})
    dates = []
    for b in buckets:
        cand = [rows[b][0] for rows in data.values() if b in rows]
        dates.append(max(cand))

    ser = {}
    for code, rows in data.items():
        arr = []
        for b in buckets:
            arr.append(rows[b][1] if b in rows else None)
        ser[code] = arr

    day = max(m['l'] for m in meta.values())
    print('周并集 %d 周：%s → %s ｜ 有效 %d 只 ｜ 缺 %d 只（%s）'
          % (len(dates), dates[0], dates[-1], len(data), len(bad), ','.join(bad) or '无'),
          flush=True)

    if dry:
        print(json.dumps({'ok': True, 'dry': True, 'weeks': len(dates),
                          'series': len(data), 'day': day}, ensure_ascii=False))
        return

    payload = {'v': 1, 'ts': int(time.time() * 1000), 'day': day,
               'n': len(dates), 'd': dates, 's': ser, 'meta': meta}
    raw_len = len(json.dumps(payload, ensure_ascii=False, separators=(',', ':')))
    print('payload %d 字符' % raw_len, flush=True)

    try:
        url, tok = cred()
        cur = kv_get(url, tok)
    except Exception as e:
        print(json.dumps({'ok': False, 'err': 'cloud read failed, abort write: %s' % e},
                         ensure_ascii=False))
        if strict:
            sys.exit(1)
        return

    # 先读后合并：本次抓不到的档，沿用云端旧序列（只补不删）
    if cur and isinstance(cur.get('s'), dict):
        cd = cur.get('d') or []
        for code, arr in (cur['s'] or {}).items():
            if code in ser:
                continue
            idx = {d: i for i, d in enumerate(cd)}
            fixed = [None] * len(dates)
            for i, d in enumerate(dates):
                j = idx.get(d)
                if j is not None and j < len(arr):
                    fixed[i] = arr[j]
            if any(v is not None for v in fixed):
                ser[code] = fixed
                meta.setdefault(code, (cur.get('meta') or {}).get(code) or {'n': code, 'src': '沿用'})
                print('  沿用云端旧序列 %s（%d 点）' % (code, sum(1 for v in fixed if v is not None)),
                      flush=True)

    kv_set(url, tok, payload)
    try:
        back = kv_get(url, tok) or {}
    except Exception:
        back = {}
    bd, bs = back.get('d') or [], back.get('s') or {}
    cnt = {k: sum(1 for v in (bs.get(k) or []) if v is not None) for k in (bs or {})}
    print(json.dumps({'ok': True, 'weeks': len(bd), 'series': len(bs),
                      'first': bd[0] if bd else None, 'last': bd[-1] if bd else None,
                      'pts': cnt}, ensure_ascii=False))


if __name__ == '__main__':
    main()
