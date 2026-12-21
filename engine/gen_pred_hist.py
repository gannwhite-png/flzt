# -*- coding: utf-8 -*-
"""三指数（上证50 / 沪深300 / 中证1000）多因子综合信号 + T+1~T+5 条件分布
→ Upstash `pred:hist`（V2.44 页面「预测」区块只读云端）。

数据来源（全部公开接口，页面零第三方直连）：
  · 指数日线：新浪 CN_MarketData.getKLineData（sh000016 / sh000300 / sh000852，不复权，620 根）
  · 两融余额：东财 datacenter RPTA_RZRQ_LSHJ（约 700 个交易日，分页 500）
  · 标普500：新浪美股 US_MinKService.getDailyK（.INX 日线）
  · 国债 / 中美利差：云端 rate:hist（[日期, cn10, cn30, us10, ...]）
  · 股指期货基差率：云端 basis:hist（[日期, IF, IH, IC, IM]）

六个因子（统一成「越高越偏多」的近 252 日分位 0–100，等权平均为综合信号）：
  1 基差率（贴水越浅越高；上证50 用 IH、沪深300 用 IF、中证1000 用 IM）
  2 两融动量（融资余额 20 日变化率）
  3 量能（近 5 日均量 ÷ 近 60 日均量）
  4 10Y 国债（20 日变化反向：收益率下行 = 偏多）
  5 中美 10Y 利差（水平）
  6 标普500 20 日动量（取 A 股日前最近一个已收盘的美股交易日）

条件分布（页面右端 T+1~T+5 预测区）：
  找出历史综合分与当前相差 ≤ ±10 分（样本不足依次放宽 10/15/20/25/30）的交易日，
  统计其后 h=1..5 日指数涨跌的中位数路径与 25%/75% 分位，并给出 5 日胜率与全样本秩相关 IC。
  v2.70：中位数 / 分位数统一走 quant() 线性插值（偶数样本取中间两数平均），
  摘要与曲线同一口径；样本不足 15 天时 insufficient=true，胜率 / 中位 / 路径全部 null。
  **这是历史条件分布，不是价格预测**；窗口只有约 260 天（受 basis:hist 深度限制）。

用法：
  python tools/gen_pred_hist.py --dry
  python tools/gen_pred_hist.py
"""
import io
import json
import math
import os
import re
import sys
import time
import urllib.parse
import urllib.request

KEY = 'pred:hist'
SRC = os.path.join(os.path.dirname(__file__), '..', 'index.html')
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/120.0 Safari/537.36')


def http(u, timeout=35, hdr=None):
    h = {'User-Agent': UA}
    if hdr:
        h.update(hdr)
    req = urllib.request.Request(u, headers=h)
    return urllib.request.urlopen(req, timeout=timeout).read().decode('utf-8', 'replace')


def fetch_json(u, hdr=None, tries=3):
    last = None
    for t in range(tries):
        try:
            return json.loads(http(u, hdr=hdr))
        except Exception as e:
            last = e
            time.sleep(0.8 * (t + 1))
    raise last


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


def kv_get(url, tok, key):
    u = url + '/get/' + urllib.parse.quote(key, safe='')
    r = urllib.request.Request(u, headers={'Authorization': 'Bearer ' + tok})
    j = json.loads(urllib.request.urlopen(r, timeout=30).read().decode('utf-8'))
    res = j.get('result')
    if res is None or res == '':
        return None
    return json.loads(res) if isinstance(res, str) else res


def kv_set(url, tok, payload, key=KEY):
    u = url + '/set/' + urllib.parse.quote(key, safe='')
    body = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    r = urllib.request.Request(u, data=body, method='POST',
                               headers={'Authorization': 'Bearer ' + tok,
                                        'Content-Type': 'text/plain'})
    return urllib.request.urlopen(r, timeout=45).read().decode('utf-8')


def sina_kline(sym, lmt=620):
    u = ('https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/'
         'CN_MarketData.getKLineData?symbol=' + sym + '&scale=240&ma=no&datalen=%d' % lmt)
    j = fetch_json(u, hdr={'Referer': 'https://finance.sina.com.cn'})
    return [{'d': str(o['day'])[:10], 'close': float(o['close']),
             'vol': float(o['volume'])} for o in j]


def rzrq(n=700):
    out = []
    page = 1
    while len(out) < n:
        u = ('https://datacenter-web.eastmoney.com/api/data/v1/get?reportName=RPTA_RZRQ_LSHJ'
             '&columns=ALL&sortColumns=DIM_DATE&sortTypes=-1&pageNumber=%d&pageSize=500'
             '&source=WEB&client=WEB' % page)
        j = fetch_json(u, hdr={'Referer': 'https://data.eastmoney.com/'})
        rows = ((j.get('result') or {}).get('data')) or []
        if not rows:
            break
        for x in rows:
            out.append({'d': str(x.get('DIM_DATE') or '')[:10], 'rzye': float(x.get('RZYE') or 0)})
        if len(rows) < 500:
            break
        page += 1
    out.reverse()
    return out


def spx_daily():
    u = ('https://stock.finance.sina.com.cn/usstock/api/jsonp_v2.php/'
         'var%20x=/US_MinKService.getDailyK?symbol=.INX')
    body = http(u, hdr={'Referer': 'https://finance.sina.com.cn'})
    i0 = body.find('[{')
    i1 = body.rfind(']')
    if i0 < 0 or i1 < 0:
        raise ValueError('spx body 解析失败')
    arr = json.loads(body[i0:i1 + 1])
    return [{'d': str(o['d'])[:10], 'c': float(o['c'])} for o in arr]


def pct(arr, x, win):
    if x is None or not isinstance(x, (int, float)) or not math.isfinite(x):
        return None
    seg = [v for v in arr[-win:] if v is not None and isinstance(v, (int, float)) and math.isfinite(v)]
    if len(seg) < 30:
        return None
    le = sum(1 for v in seg if v <= x)
    return le / len(seg) * 100.0


def ff(arr):
    out = []
    last = None
    for v in arr:
        if v is not None and isinstance(v, (int, float)) and math.isfinite(v):
            last = v
        out.append(last)
    return out


def rnd(v, n):
    if v is None or (isinstance(v, float) and not math.isfinite(v)):
        return None
    p = 10 ** n
    neg = v < 0
    x = math.floor(abs(v) * p + 0.5) / p
    return -x if neg else x


def quant(a, p):
    """线性插值分位数（numpy 默认口径）：偶数样本中位数取中间两数平均。
    摘要（med5/q25/q75）与曲线（path/lo/hi）必须全部走同一套算法，
    否则同一批样本会出现「摘要显示 -1%、曲线显示 +1%」的分歧。"""
    if not a:
        return None
    s = sorted(a)
    if len(s) == 1:
        return s[0]
    pos = p * (len(s) - 1)
    lo = int(math.floor(pos))
    hi = min(len(s) - 1, lo + 1)
    f = pos - lo
    return s[lo] * (1 - f) + s[hi] * f


def med(a):
    return quant(a, 0.5)


def rank(a):
    idx = sorted([(v, i) for i, v in enumerate(a) if v is not None], key=lambda x: x[0])
    r = [None] * len(a)
    for k, (_, i) in enumerate(idx):
        r[i] = k + 1
    return r


def cond_stats(comp, px, n):
    """按当前综合分 comp[n-1] 找相似历史情景，统计 T+1..T+5 条件分布。
    中位数 / 分位数统一走 quant()；样本不足 15 天时 insufficient=True，
    胜率 / 中位 / 25–75% / 路径全部 None（前端据此显示「暂无可靠统计」，
    不画看起来精确的预测曲线）。"""
    fwd5 = [((px[i + 5] / px[i] - 1) * 100) if (i + 5 < n and px[i] and px[i + 5]) else None
            for i in range(n)]
    s_now = comp[n - 1]
    win = 10
    sel = []
    if s_now is not None:
        for w in [10, 15, 20, 25, 30]:
            sel = [i for i in range(120, n - 5) if comp[i] is not None and abs(comp[i] - s_now) <= w]
            if len(sel) >= 15:
                win = w
                break
            win = w
    fr = sorted([fwd5[i] for i in sel if fwd5[i] is not None])
    insufficient = len(fr) < 15
    path, lo, hi = [], [], []
    if not insufficient:
        for h in range(1, 6):
            arr = [((px[i + h] / px[i] - 1) * 100)
                   for i in sel if (i + h < n and px[i] and px[i + h])]
            path.append(quant(arr, 0.5))
            lo.append(quant(arr, 0.25))
            hi.append(quant(arr, 0.75))
    else:
        path, lo, hi = [None] * 5, [None] * 5, [None] * 5
    win_rate = (sum(1 for v in fr if v > 0) / len(fr) * 100) if (fr and not insufficient) else None
    return {
        's_now': s_now, 'win': win, 'n': len(fr), 'fr': fr, 'insufficient': insufficient,
        'winRate': win_rate,
        'med5': quant(fr, 0.5) if not insufficient else None,
        'q25': quant(fr, 0.25) if not insufficient else None,
        'q75': quant(fr, 0.75) if not insufficient else None,
        'path': path, 'lo': lo, 'hi': hi, 'fwd5': fwd5,
    }


def build():
    idx50 = sina_kline('sh000016', 620)
    idx300 = sina_kline('sh000300', 620)
    idx1000 = sina_kline('sh000852', 620)
    url, tok = cred()
    b = kv_get(url, tok, 'basis:hist')
    rate = kv_get(url, tok, 'rate:hist')
    rzz = rzrq(700)
    sx = spx_daily()
    if not (idx50 and idx300 and idx1000):
        raise SystemExit('指数日线为空')
    if not (b and b.get('days')) or not (rate and rate.get('days')):
        raise SystemExit('云端 basis:hist / rate:hist 缺失')
    print('idx', len(idx50), idx50[0]['d'], idx50[-1]['d'],
          '|', len(idx300), '|', len(idx1000))
    print('basis', len(b['days']), b['days'][0][0], b['days'][-1][0])
    print('rate', len(rate['days']), rate['days'][0][0], rate['days'][-1][0])
    print('rzrq', len(rzz), rzz[0]['d'], rzz[-1]['d'])
    print('spx', len(sx), sx[0]['d'], sx[-1]['d'])

    bmap = {str(r[0])[:10]: r for r in b['days']}
    rate_map = {str(r[0])[:10]: r for r in rate['days']}
    rzz_map = {r['d']: r for r in rzz}
    spx_sorted = sorted(sx, key=lambda x: x['d'])
    spxD = [x['d'] for x in spx_sorted]
    spxClose = {x['d']: x['c'] for x in spx_sorted}

    import bisect

    def last_spx(d):
        pos = bisect.bisect_left(spxD, d) - 1
        return spxClose[spxD[pos]] if pos >= 0 else None

    def spx_chg20(d):
        pos = bisect.bisect_left(spxD, d) - 1
        if pos < 20:
            return None
        cur = spxClose[spxD[pos]]
        old = spxClose[spxD[pos - 20]]
        return (cur / old - 1) * 100 if old else None

    dates = [x['d'] for x in idx300 if x['d'] in bmap and x['d'] in rate_map]
    if len(dates) < 150:
        raise SystemExit('对齐后的交易日太少：%d' % len(dates))
    m50 = {x['d']: x for x in idx50}
    m300 = {x['d']: x for x in idx300}
    m1000 = {x['d']: x for x in idx1000}

    raw = []
    for d in dates:
        r = rate_map[d]
        bb = bmap[d]
        z = rzz_map.get(d)
        us10 = r[3] if len(r) > 3 else None
        raw.append({
            'd': d,
            'c50': m50[d]['close'] if d in m50 else None,
            'c300': m300[d]['close'] if d in m300 else None,
            'c1000': m1000[d]['close'] if d in m1000 else None,
            'a50': m50[d]['vol'] if d in m50 else None,
            'a300': m300[d]['vol'] if d in m300 else None,
            'a1000': m1000[d]['vol'] if d in m1000 else None,
            'cn10': r[1], 'cn30': r[2] if len(r) > 2 else None, 'us10': us10,
            'bIF': bb[1] if len(bb) > 1 else None,
            'bIH': bb[2] if len(bb) > 2 else None,
            'bIC': bb[3] if len(bb) > 3 else None,
            'bIM': bb[4] if len(bb) > 4 else None,
            'rzye': z['rzye'] if z else None,
            'spx': last_spx(d),
        })

    n = len(raw)

    def ser(k):
        return [x[k] for x in raw]

    cn10 = ser('cn10')
    us10 = ser('us10')
    rzye = ser('rzye')
    cn10f = ff(cn10)
    us10f = ff(us10)
    rzyef = ff(rzye)

    def m20(i):
        if i >= 20 and rzyef[i] is not None and rzyef[i - 20]:
            return (rzyef[i] / rzyef[i - 20] - 1) * 100
        return None

    def chg20(arr, i):
        if i >= 20 and arr[i] is not None and arr[i - 20] is not None:
            return arr[i] - arr[i - 20]
        return None

    def amt_ratio(arr, i):
        if i < 60:
            return None
        a5 = arr[i - 4:i + 1]
        a60 = arr[i - 59:i + 1]
        if any(v is None or v == 0 for v in a5) or any(v is None or v == 0 for v in a60):
            return None
        m5 = sum(a5) / 5.0
        m60 = sum(a60) / 60.0
        return m5 / m60 if m60 else None

    rzm = [m20(i) for i in range(n)]
    d10 = [chg20(cn10f, i) for i in range(n)]
    spx20 = [spx_chg20(x['d']) for x in raw]
    spread = [(cn10f[i] - us10f[i]) if (cn10f[i] is not None and us10f[i] is not None) else None
              for i in range(n)]

    defs = [
        {'key': 'sse50', 'name': '上证50', 'code': '000016', 'ck': 'c50', 'ak': 'a50', 'bk': 'bIH'},
        {'key': 'csi300', 'name': '沪深300', 'code': '000300', 'ck': 'c300', 'ak': 'a300', 'bk': 'bIF'},
        {'key': 'csi1000', 'name': '中证1000', 'code': '000852', 'ck': 'c1000', 'ak': 'a1000', 'bk': 'bIM'},
    ]

    out = {'v': 1, 'builtAt': time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime()) + '.000Z',
           'window': [dates[0], dates[-1]], 'dates': dates, 'series': {}}
    for df in defs:
        px = [x[df['ck']] for x in raw]
        basis = [x[df['bk']] for x in raw]
        amt = [amt_ratio(ser(df['ak']), i) for i in range(n)]

        def p_at(series, i):
            return pct(series[:i + 1], series[i], 252)

        pBasis = [p_at(basis, i) for i in range(n)]
        pMargin = [p_at(rzm, i) for i in range(n)]
        pAmt = [p_at(amt, i) for i in range(n)]
        p10 = [None if p_at(d10, i) is None else 100 - p_at(d10, i) for i in range(n)]
        pSpread = [p_at(spread, i) for i in range(n)]
        pUs = [p_at(spx20, i) for i in range(n)]

        comp = []
        for i in range(n):
            vals = [pBasis[i], pMargin[i], pAmt[i], p10[i], pSpread[i], pUs[i]]
            if any(v is None for v in vals):
                comp.append(None)
            else:
                comp.append(sum(vals) / 6.0)

        cs = cond_stats(comp, px, n)
        s_now = cs['s_now']
        win = cs['win']
        fr = cs['fr']
        insufficient = cs['insufficient']
        win_rate = cs['winRate']
        path, lo, hi = cs['path'], cs['lo'], cs['hi']
        fwd5 = cs['fwd5']

        xs, ys = [], []
        for i in range(130, n - 5):
            if comp[i] is not None and fwd5[i] is not None:
                xs.append(comp[i])
                ys.append(fwd5[i])
        ic = None
        if len(xs) > 2:
            rx = rank(xs)
            ry = rank(ys)
            m = len(xs)
            mx = sum(rx) / m
            my = sum(ry) / m
            num = sum((rx[i] - mx) * (ry[i] - my) for i in range(m))
            dx = sum((rx[i] - mx) ** 2 for i in range(m))
            dy = sum((ry[i] - my) ** 2 for i in range(m))
            if dx > 0 and dy > 0:
                ic = num / math.sqrt(dx * dy)

        out['series'][df['key']] = {
            'name': df['name'], 'code': df['code'],
            'px': [rnd(v, 2) for v in px],
            'pct': {
                'basis': [rnd(v, 1) for v in pBasis],
                'margin': [rnd(v, 1) for v in pMargin],
                'amount': [rnd(v, 1) for v in pAmt],
                'cn10': [rnd(v, 1) for v in p10],
                'spread': [rnd(v, 1) for v in pSpread],
                'us': [rnd(v, 1) for v in pUs],
            },
            'comp': [rnd(v, 1) for v in comp],
            'now': {
                'comp': rnd(s_now, 1), 'win': win, 'n': len(fr),
                'insufficient': insufficient,
                'winRate': rnd(win_rate, 1),
                'med5': rnd(cs['med5'], 2), 'q25': rnd(cs['q25'], 2), 'q75': rnd(cs['q75'], 2),
                'path': [rnd(v, 2) for v in path],
                'lo': [rnd(v, 2) for v in lo],
                'hi': [rnd(v, 2) for v in hi],
                'ic': rnd(ic, 3),
            },
            'lastPct': {
                'basis': rnd(pBasis[n - 1], 1), 'margin': rnd(pMargin[n - 1], 1),
                'amount': rnd(pAmt[n - 1], 1), 'cn10': rnd(p10[n - 1], 1),
                'spread': rnd(pSpread[n - 1], 1), 'us': rnd(pUs[n - 1], 1),
            },
        }
    return out


def main():
    dry = '--dry' in sys.argv
    out = build()
    for k, s in out['series'].items():
        print(k, 'last px', s['px'][-1], 'comp', s['comp'][-1],
              'stats', json.dumps(s['now'], ensure_ascii=False))
        print('  lastPct', json.dumps(s['lastPct'], ensure_ascii=False))
    body = json.dumps(out, ensure_ascii=False, separators=(',', ':'))
    print('payload chars', len(body), 'dates', len(out['dates']), out['window'])
    if dry:
        print('dry run: not written')
        return
    url, tok = cred()
    r = kv_set(url, tok, out, KEY)
    print('set', KEY, '->', str(r)[:80])
    back = kv_get(url, tok, KEY)
    if not back or len(back.get('dates') or []) != len(out['dates']):
        raise SystemExit('回读校验失败')
    print('回读 OK: dates', len(back['dates']), 'window', back['window'])


if __name__ == '__main__':
    main()
