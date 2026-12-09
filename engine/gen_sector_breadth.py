# -*- coding: utf-8 -*-
"""申万行业宽度日档（一级 / 二级）→ Upstash `sector:hist` + `sector:base` + `sector:stk:{code}`。

口径：某个行业在某一天的宽度 = 该行业成分股中「当日收盘价 > 当日 MAk」的只数 ÷ 有 MAk 的只数 × 100。
  · MA 共五档 **10 / 20 / 30 / 60 / 120**，都用**不复权**日 K 的收盘价算（与涨跌停日档同一套取数通道，避免复权造成的假穿越）
  · 上市不满 k 个交易日的票没有 MAk，不进该档分母（与参考口径一致：元件 61 只 / 站上 60 只 = 100%）
  · 剔除北交所（新浪 hs_a 不含），与涨跌停、市场广度口径统一

行业分类来自东财数据中心 RPT_F10_CORETHEME_BOARDTYPE（BOARD_TYPE='行业'），
它给的是**申万分类**：一级 31 个、二级 128 个、三级 337 个，名称带「Ⅱ」后缀。
只取一二级，缓存 7 天（分类一年才调一次），用 --refresh-tree 强制刷新。

四个键的定位都是**缓存**，不是唯一数据源：
  sector:hist        {v,ma:[10,20,30,60,120],days:[60],
                      l1:[[名,w10,n10,w20,n20,w30,n30,w60,n60,w120,n120]],
                      l2:[[代码,名,父,w10,n10,w20,n20,w30,n30,w60,n60,w120,n120]]}
                     约 380KB（五档，近 60 天全量含只数）
  sector:histx       {v,ma:[10,20,30,60,120],days:[240],l1:[[名,w10,w20,w30,w60,w120]]}   约 190KB
                     长窗（近 120 / 240 天）只存**一级宽度**：二级热力图本来就只画 20 列，
                     存长窗是白占 400KB 和带宽，所以故意不给
  sector:base        {v,ma:[10,20,30,60,120],day,
                      s:[[代码,前9日和,前19日和,前29日和,前59日和,前119日和,二级代码]]}
                     盘中算实时宽度用（MAk 站上 ⟺ 现价×(k−1) > 前 (k−1) 日和，各档同理）
  sector:stk:{c2}    {v,d:[363],s:[[代码,名,[收盘×100 ..]]]}  二级个股明细，点开才拉
                     （363 根 = 240 天长窗 + MA120 的 119 根预热 + 冗余）

用法：
  python tools/gen_sector_breadth.py --dry              只抓 30 只看口径，不写云端
  python tools/gen_sector_breadth.py                    全量并写入
  python tools/gen_sector_breadth.py --dump x.json      全量跑完只落本地 JSON（不写云端，用于离线预览 / 先看体积）
  python tools/gen_sector_breadth.py --no-stk           不写 128 个个股明细键（只写 hist/base）
  python tools/gen_sector_breadth.py --refresh-tree     强制刷新行业分类缓存
  python tools/gen_sector_breadth.py --days 60 --workers 6
"""
import concurrent.futures as cf
import io
import json
import math
import os
import re
import sys
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
TREE = os.path.join(HERE, 'sector_tree.json')
SRC = os.path.join(HERE, '..', 'index.html')

KURL = ('https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20t_{s}=/'
        'CN_MarketDataService.getKLineData?symbol={s}&scale=240&ma=no&datalen={n}')
EM = ('https://datacenter-web.eastmoney.com/api/data/v1/get?reportName=RPT_F10_CORETHEME_BOARDTYPE'
      '&columns=SECURITY_CODE,SECURITY_NAME_ABBR,BOARD_NAME,BOARD_CODE,BOARD_LEVEL&pageSize=5000&pageNumber={p}'
      '&filter=(BOARD_TYPE%3D%22%E8%A1%8C%E4%B8%9A%22)')
HDR = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0 Safari/537.36',
       'Referer': 'https://finance.sina.com.cn/'}


def http(u, timeout=25):
    req = urllib.request.Request(u, headers=HDR)
    return urllib.request.urlopen(req, timeout=timeout).read()


def jsonp_arr(raw):
    txt = raw.decode('utf-8', 'replace')
    i, j = txt.find('['), txt.rfind(']')
    if i < 0 or j < 0:
        return []
    try:
        return json.loads(txt[i:j + 1])
    except ValueError:
        return []


def cred():
    # CI（GitHub Actions）走环境变量 —— 仓库里既没有 index.html，也不该放密钥；
    # 本机没有这两个变量时才回退读 index.html 的 SYNC 块。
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


def upstash(url, token, path, body=None):
    req = urllib.request.Request(url + path, method=('POST' if body is not None else 'GET'),
                                 data=(body.encode('utf-8') if body is not None else None))
    req.add_header('Authorization', 'Bearer ' + token)
    if body is not None:
        req.add_header('Content-Type', 'text/plain')
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode('utf-8', 'replace')


def sym_of(code):
    """沪深代码 → 新浪 symbol；北交所（4/8 开头）返回 None（按既定口径剔除）"""
    c = str(code)
    if len(c) != 6:
        return None
    if c[0] == '6':
        return 'sh' + c
    if c[0] in ('0', '3'):
        return 'sz' + c
    return None


# ---------------- 申万分类（东财数据中心，缓存 7 天） ----------------
def build_tree(force=False):
    if not force and os.path.exists(TREE):
        age = time.time() - os.path.getmtime(TREE)
        if age < 7 * 86400:
            try:
                o = json.load(io.open(TREE, 'r', encoding='utf-8'))
                if o.get('stocks'):
                    print('分类缓存 %s（%.1f 天前，%d 只）'
                          % (o.get('at', '?'), age / 86400.0, len(o['stocks'])), flush=True)
                    return o
            except (ValueError, IOError):
                pass

    rows, p = [], 1
    while True:
        j = json.loads(http(EM.format(p=p)).decode('utf-8', 'replace'))
        r = j.get('result')
        if not r:
            break
        rows.extend(r['data'])
        if p >= r.get('pages', 1):
            break
        p += 1
    lv = {}
    nm = {}
    for x in rows:
        lv.setdefault(x['SECURITY_CODE'], {})[str(x['BOARD_LEVEL'])] = (x['BOARD_NAME'], x['BOARD_CODE'])
        nm[x['SECURITY_CODE']] = x.get('SECURITY_NAME_ABBR') or ''

    stocks = []
    # 先建「二级 → 一级」的主流归属：东财这张表里有 200 多只（多为次新股）只有二三级行、
    # 缺一级行，直接按 '1' not in d 丢掉会把它们从宽度分母里漏掉，用二级的父级回填。
    pair = {}
    for code, d in lv.items():
        if '1' in d and '2' in d:
            pair.setdefault(d['2'][0], {}).setdefault(d['1'][0], 0)
            pair[d['2'][0]][d['1'][0]] += 1
    par = dict((k, sorted(v.items(), key=lambda kv: -kv[1])[0][0]) for k, v in pair.items())

    filled = 0
    for code, d in lv.items():
        if '2' not in d:
            continue
        s = sym_of(code)
        if not s:
            continue
        if '1' in d:
            l1, c1 = d['1']
        elif d['2'][0] in par:
            l1, c1 = par[d['2'][0]], ''
            filled += 1
        else:
            continue
        stocks.append({'c': code, 's': s, 'nm': nm.get(code, ''),
                       'l1': l1, 'l2': d['2'][0], 'c1': c1, 'c2': d['2'][1]})
    if filled:
        print('  一级缺失回填 %d 只' % filled, flush=True)
    # 二级归属再校一次：同一二级若挂到多个一级（分类调整期的过渡态），统一到出现最多的那个
    pair = {}
    for s in stocks:
        pair.setdefault(s['l2'], {}).setdefault(s['l1'], 0)
        pair[s['l2']][s['l1']] += 1
    fix = {}
    for l2, m in pair.items():
        if len(m) > 1:
            fix[l2] = sorted(m.items(), key=lambda kv: -kv[1])[0][0]
    for s in stocks:
        if s['l2'] in fix:
            s['l1'] = fix[s['l2']]

    o = {'at': time.strftime('%Y-%m-%d'), 'stocks': stocks}
    io.open(TREE, 'w', encoding='utf-8', newline='').write(
        json.dumps(o, ensure_ascii=False, separators=(',', ':')))
    n1 = len(set(s['l1'] for s in stocks))
    n2 = len(set(s['l2'] for s in stocks))
    print('分类已刷新：%d 只 · 一级 %d · 二级 %d%s'
          % (len(stocks), n1, n2, ('（%d 个二级改了父级）' % len(fix)) if fix else ''), flush=True)
    return o


# ---------------- 个股日 K ----------------
def one(sym, n):
    for attempt in range(3):
        try:
            raw = http(KURL.format(s=sym, n=n))
            out = []
            for r in jsonp_arr(raw):
                try:
                    out.append((str(r['day'])[:10], float(r['close'])))
                except (KeyError, TypeError, ValueError):
                    pass
            return out
        except Exception:
            time.sleep(0.5 * (attempt + 1))
    return None


def r1(x):
    return math.floor(x * 10 + 0.5) / 10.0


def main():
    dry = '--dry' in sys.argv
    no_stk = '--no-stk' in sys.argv
    dump = None
    if '--dump' in sys.argv:
        dump = sys.argv[sys.argv.index('--dump') + 1]
    want = 240
    if '--days' in sys.argv:
        want = int(sys.argv[sys.argv.index('--days') + 1])
    workers = 6
    if '--workers' in sys.argv:
        workers = int(sys.argv[sys.argv.index('--workers') + 1])

    tree = build_tree('--refresh-tree' in sys.argv)
    stocks = tree['stocks']
    if dry:
        stocks = stocks[:30]
    # 五档均线：10 / 20 / 30 / 60 / 120（最长仍是 120，预热根数与三档时相同，抓取不变慢）
    MAS = (10, 20, 30, 60, 120)
    nbar = want + max(MAS) - 1 + 4   # 最长一条要往前多看 119 根，再留 4 根冗余（五档共用一次抓取）

    print('抓 %d 只个股日 K（%d 根，并发 %d）…' % (len(stocks), nbar, workers), flush=True)
    closes = {}
    got = fail = 0
    t0 = time.time()
    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(one, s['s'], nbar): s for s in stocks}
        for k, f in enumerate(cf.as_completed(futs), 1):
            s = futs[f]
            bars = f.result()
            if not bars:
                fail += 1
            else:
                got += 1
                closes[s['c']] = bars
            if k % 500 == 0:
                print('  %d/%d 成功 %d 失败 %d %.0fs'
                      % (k, len(stocks), got, fail, time.time() - t0), flush=True)

    # 交易日轴：所有股票出现过的日期取并集，取最后 want 天
    alld = sorted(set(d for b in closes.values() for d, _ in b))
    if not alld:
        raise SystemExit('一只都没抓到，检查网络')
    days = alld[-want:]
    dset = {d: i for i, d in enumerate(days)}
    print('交易日轴 %s ~ %s（%d 天），成功 %d 失败 %d，%.0fs'
          % (days[0], days[-1], len(days), got, fail, time.time() - t0), flush=True)

    # 逐股算「站上 MA10 / MA20 / MA30 / MA60 / MA120」的布尔序列（只记 want 天窗口内的位置）
    # 五条均线共用同一次抓取：nbar 已经按最长那条预热，短周期只是顺便算出来
    NT = len(MAS)
    def zero():
        return [[[0, 0] for _ in range(NT)] for _ in days]
    l1w = dict((k, zero()) for k in set(s['l1'] for s in stocks))
    l2w = dict((k, zero()) for k in set(s['l2'] for s in stocks))
    base = []
    for s in stocks:
        bars = closes.get(s['c'])
        if not bars or len(bars) < min(MAS):
            continue
        cs = [c for _, c in bars]
        pre = [0.0]
        for c in cs:
            pre.append(pre[-1] + c)
        a1 = l1w[s['l1']]
        a2 = l2w[s['l2']]
        for i in range(min(MAS) - 1, len(bars)):
            j = dset.get(bars[i][0])
            if j is None:
                continue
            px = cs[i]
            for t, k in enumerate(MAS):
                if i + 1 < k:            # 上市不满 k 根：该周期不投票、也不进分母
                    continue
                up = 1 if px * k > pre[i + 1] - pre[i + 1 - k] else 0
                a1[j][t][0] += up
                a1[j][t][1] += 1
                a2[j][t][0] += up
                a2[j][t][1] += 1
        # 盘中实时用：末日前 (k−1) 日收盘和（五档各一份）+ 所属二级代码（页面据此现场聚合）
        n = len(cs)
        def ssum(k):
            return round(pre[n] - pre[n - k], 2) if n >= k else None
        base.append([s['c']] + [ssum(k - 1) for k in MAS] + [s['c2']])

    def wser(pairs, t):
        return [r1(p[t][0] * 100.0 / p[t][1]) if p[t][1] else None for p in pairs]
    def nser(pairs, t):
        return [p[t][1] for p in pairs]
    def alive(pairs):
        return any(p[t][1] for p in pairs for t in range(NT))

    # 行格式：[名, w10,n10, w20,n20, w30,n30, w60,n60, w120,n120]
    l1 = [[k] + [x for t in range(NT) for x in (wser(pairs, t), nser(pairs, t))]
          for k, pairs in sorted(l1w.items()) if alive(pairs)]
    l2code = {}
    for s in stocks:
        l2code.setdefault(s['l2'], s['c2'])
    # 行格式：[二级代码, 名, 父, w10,n10, w20,n20, w30,n30, w60,n60, w120,n120]
    l2 = [[l2code.get(k, ''), k, next(s['l1'] for s in stocks if s['l2'] == k)]
          + [x for t in range(NT) for x in (wser(pairs, t), nser(pairs, t))]
          for k, pairs in sorted(l2w.items()) if alive(pairs)]

    print('一级 %d 个 · 二级 %d 个 · 个股 %d 只 · 末行 %s'
          % (len(l1), len(l2), len(base), days[-1]), flush=True)
    if l1:
        # 末日前 3 个一级（按 MA20 排序，索引 1 + 2*1 = 3 就是 w20）
        print('  末日前 3 个一级（MA20）：' + '，'.join(
            '%s %.1f%%' % (x[0], x[3][-1]) for x in sorted(l1, key=lambda z: -(z[3][-1] or 0))[:3]))
        print('  末日弱 3 个一级（MA20）：' + '，'.join(
            '%s %.1f%%' % (x[0], x[3][-1]) for x in sorted(l1, key=lambda z: (z[3][-1] or 0))[:3]))

    # 近 60 天全量档（含只数）；长窗只留一级宽度，见文件头注释
    KEEP = 60
    k = min(KEEP, len(days))
    def cut(row, skip):
        return row[:skip] + [a[-k:] for a in row[skip:]]
    hist = {'v': 1, 'ma': list(MAS), 'days': days[-k:],
            'l1': [cut(r, 1) for r in l1], 'l2': [cut(r, 3) for r in l2]}
    histx = {'v': 1, 'ma': list(MAS), 'days': days,
             'l1': [[r[0]] + [r[1 + 2 * t] for t in range(NT)] for r in l1]}
    baseo = {'v': 1, 'ma': list(MAS), 'day': days[-1], 'n': len(base), 's': base}
    if dry:
        print('--dry：不写云端。hist=%d 字节（%d 天）histx=%d 字节（%d 天）base=%d 字节'
              % (len(json.dumps(hist, ensure_ascii=False)), len(hist['days']),
                 len(json.dumps(histx, ensure_ascii=False)), len(histx['days']),
                 len(json.dumps(baseo, ensure_ascii=False))))
        io.open(os.path.join(HERE, '_sector_dry.json'), 'w', encoding='utf-8', newline='').write(
            json.dumps(hist, ensure_ascii=False, indent=1))
        io.open(os.path.join(HERE, '_sector_dryx.json'), 'w', encoding='utf-8', newline='').write(
            json.dumps(histx, ensure_ascii=False, indent=1))
        return
    # --dump：全量跑一遍但只在本地落一份三个键的 payload（页面离线预览 / 先看体积再决定写不写云端）
    if dump:
        blob = {'sector:hist': hist, 'sector:histx': histx, 'sector:base': baseo}
        txt = json.dumps(blob, ensure_ascii=False, separators=(',', ':'))
        io.open(dump, 'w', encoding='utf-8', newline='').write(txt)
        print('--dump：未写云端。hist=%d / histx=%d / base=%d 字节，合计 %d → %s'
              % (len(json.dumps(hist, ensure_ascii=False, separators=(',', ':'))),
                 len(json.dumps(histx, ensure_ascii=False, separators=(',', ':'))),
                 len(json.dumps(baseo, ensure_ascii=False, separators=(',', ':'))),
                 len(txt), dump), flush=True)
        return

    url, tok = cred()
    upstash(url, tok, '/set/sector:hist', json.dumps(hist, ensure_ascii=False, separators=(',', ':')))
    upstash(url, tok, '/set/sector:histx', json.dumps(histx, ensure_ascii=False, separators=(',', ':')))
    upstash(url, tok, '/set/sector:base', json.dumps(baseo, ensure_ascii=False, separators=(',', ':')))
    print('已写 sector:hist（%d 天）/ sector:histx（%d 天）/ sector:base'
          % (len(hist['days']), len(histx['days'])), flush=True)

    if no_stk:
        return
    # 每个二级一份个股明细：want+119+4 根收盘价（分）+ 名称，页面点开才拉
    # 根数要够算 MA120（119 根预热），否则下钻表在 MA120 口径下会全是空；
    # 也够支撑「长窗 240 天」时把日期下拉拉到 240 天前再算 MA120
    byc2 = {}
    for s in stocks:
        byc2.setdefault(s['c2'], []).append(s)
    # 横轴用「出现最多的根数」，停牌导致根数不齐的票不进明细（否则横轴错位）
    from collections import Counter
    cnt = Counter(len(b) for b in closes.values())
    nb = cnt.most_common(1)[0][0] if cnt else 0
    nk = nkrow = 0
    for c2, arr in sorted(byc2.items()):
        rows, dd = [], None
        for s in arr:
            b = closes.get(s['c'])
            if not b or len(b) != nb or nb < 20:
                continue
            if dd is None:
                dd = [d for d, _ in b]
            rows.append([s['c'], s['nm'], [int(round(c * 100)) for _, c in b]])
        if not rows or not dd:
            continue
        body = {'v': 1, 'd': dd, 's': rows}
        upstash(url, tok, '/set/sector:stk:' + str(c2),
                json.dumps(body, ensure_ascii=False, separators=(',', ':')))
        nk += 1
        nkrow += len(rows)
    print('已写 %d 个二级个股明细键（合计 %d 行）' % (nk, nkrow), flush=True)


if __name__ == '__main__':
    main()
