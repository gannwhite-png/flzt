# -*- coding: utf-8 -*-
"""概念板块宽度日档（腾讯概念板块）→ Upstash concept:* 键。

口径与行业宽度（gen_sector_breadth.py）一致：
  某概念在某天的宽度 = 该概念成分股中「当日收盘价 > 当日 MAk」的只数 ÷ 有 MAk 的只数 × 100
  · 五档均线 10 / 20 / 30 / 60 / 120，都用**不复权**日 K 收盘价（新浪 CN_MarketDataService.getKLineData）
  · 上市不满 k 根：该档不进分母
  · 剔除北交所（只收 sh/sz 代码，与行业口径统一）

概念分类来自腾讯财经「概念板块」：
  · 列表 board_type=gn（全量 811 个，只取 stock_type=BK-GN 的题材概念 730 个；BK-GN-FG 81 个是风格 / 属性类不取）
  · 成分 board_code=pt02xxxxxx，getBoardRankList 每页 200
  · 成分 < 10 只的微概念不入档（约 649 个入档）
  · 一只股票可属多个概念（与行业一级/二级互斥不同），所以合计宽度会重复计成分股，页面有口径说明
  · 概念只保留近 60 个交易日（649 个概念的长窗体积过大，不做 histx）
缓存 concept_tree.json 7 天（--refresh-tree 强制刷新）。

云端键：
  concept:hm         {v,ma,days[60],day,parts,n}            hist 分片元信息
  concept:hist:{i}   {v,c:[[code,name,w10[60],w20[60],w30[60],w60[60],w120[60]],...]}  宽（0.1 精度）
  concept:n          {v,ma,day,c:[[code,n10,n20,n30,n60,n120],...]}                    末日各档分母
  concept:bm         {v,ma,day,parts}                       base 分片元信息
  concept:base:{i}   {v,s:[[code,前9日和,前19日和,前29日和,前59日和,前119日和,[概念下标...]],...]}
  concept:stk:{code} {v,ma,day,s:[[code,name,close×10000,[ma10×10000,...,ma120×10000]],...]}  下钻末日快照
                       （精度 0.0001：收盘 2 位小数 × 10000 正好；均线是均值最多 4 位小数，
                        用 ×100 四舍五入到分会让临界个股的「收盘 > 均线」翻转，和日档宽度差 0.1~0.3 个点）

用法：
  python tools/gen_concept_breadth.py --dry          只抓 40 只股票看口径 / 体积，不写云端
  python tools/gen_concept_breadth.py               全量并写云端
  python tools/gen_concept_breadth.py --dump x.json 全量跑完只落本地 JSON（不写云端，看体积）
  python tools/gen_concept_breadth.py --refresh-tree 强制刷新概念分类缓存
  python tools/gen_concept_breadth.py --workers 8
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
TREE = os.path.join(HERE, 'concept_tree.json')
SRC = os.path.join(HERE, '..', 'index.html')

KURL = ('https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20t_{s}=/'
        'CN_MarketDataService.getKLineData?symbol={s}&scale=240&ma=no&datalen={n}')
TXL = ('https://proxy.finance.qq.com/cgi/cgi-bin/rank/pt/getRank?board_type=gn'
       '&sort_type=price&direct=down&offset={o}&count=100')
TXM = ('https://proxy.finance.qq.com/cgi/cgi-bin/rank/hs/getBoardRankList?board_code={c}'
       '&sort_type=price&direct=down&offset={o}&count=200')
HDR = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                     '(KHTML, like Gecko) Chrome/120.0 Safari/537.36',
       'Referer': 'https://finance.sina.com.cn/'}
HDR_TX = {'User-Agent': HDR['User-Agent'], 'Referer': 'https://gu.qq.com/'}
MAS = (10, 20, 30, 60, 120)
KEEP = 60          # 概念日档只留近 60 个交易日
MIN_STOCKS = 10    # 概念成分少于 10 只不入档


def http(u, timeout=25, hdr=None):
    req = urllib.request.Request(u, headers=(hdr or HDR))
    return urllib.request.urlopen(req, timeout=timeout).read()


def jget(u, hdr=None, retry=3):
    for a in range(retry):
        try:
            return json.loads(http(u, hdr=hdr).decode('utf-8', 'replace'))
        except Exception:
            if a == retry - 1:
                raise
            time.sleep(0.6 * (a + 1))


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
    # CI 走环境变量；本机回退读 index.html 的 SYNC 块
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


def setk(url, tok, key, obj):
    upstash(url, tok, '/set/' + urllib.parse.quote(key, safe=''),
            json.dumps(obj, ensure_ascii=False, separators=(',', ':')))


def sym_of(code):
    c = str(code)
    if len(c) != 6:
        return None
    if c[0] == '6':
        return 'sh' + c
    if c[0] in ('0', '3'):
        return 'sz' + c
    return None


# ---------------- 概念分类（腾讯财经，缓存 7 天） ----------------
def _concepts():
    out, off = [], 0
    while off < 2000:
        j = jget(TXL.format(o=off), hdr=HDR_TX)
        L = ((j.get('data') or {}).get('rank_list')) or []
        out.extend(L)
        if len(L) < 100:
            break
        off += 100
        time.sleep(0.12)
    res, seen = [], set()
    for x in out:
        c = x.get('code')
        if not c or c in seen:
            continue
        seen.add(c)
        if x.get('stock_type') == 'BK-GN':
            res.append((c, x.get('name') or c))
    return res


def _members(code):
    rows, off = [], 0
    for _ in range(25):
        j = jget(TXM.format(c=code, o=off), hdr=HDR_TX)
        d = j.get('data') or {}
        L = d.get('rank_list') or []
        for x in L:
            rows.append((str(x.get('code') or ''), str(x.get('name') or '')))
        total = d.get('total') or 0
        off += len(L)
        if not L or (total and off >= total):
            break
        if len(L) < 200 and not total:
            break
        time.sleep(0.06)
    return rows


def build_tree(force=False, workers=8):
    if not force and os.path.exists(TREE):
        try:
            o = json.load(io.open(TREE, 'r', encoding='utf-8'))
            age = time.time() - os.path.getmtime(TREE)
            if o.get('concepts') and age < 7 * 86400:
                print('概念分类缓存 %s（%.1f 天前，%d 个概念 / %d 只）'
                      % (o.get('at', '?'), age / 86400.0, len(o['concepts']), len(o['stocks'])), flush=True)
                return o
        except (ValueError, IOError):
            pass
    cons = _concepts()
    print('腾讯概念列表：BK-GN %d 个' % len(cons), flush=True)
    mem = {}
    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(_members, c): c for c, _ in cons}
        for k, f in enumerate(cf.as_completed(futs), 1):
            c = futs[f]
            try:
                mem[c] = f.result()
            except Exception:
                mem[c] = []
            if k % 120 == 0:
                print('  成分 %d/%d' % (k, len(cons)), flush=True)
    concepts, stocks = [], {}
    for c, nm in cons:
        seen = set()
        rows = []
        for sc, snm in mem.get(c, []):
            m = re.match(r'^(sh|sz)(\d{6})$', sc.lower())
            if not m:
                continue
            c6 = m.group(2)
            if sym_of(c6) != m.group(1) + c6 or c6 in seen:
                continue
            seen.add(c6)
            rows.append((c6, snm or c6))
        if len(rows) < MIN_STOCKS:
            continue
        idx = len(concepts)
        concepts.append({'code': c, 'name': nm, 'm': [r[0] for r in rows]})
        for c6, snm in rows:
            st = stocks.get(c6)
            if st is None:
                st = stocks[c6] = {'c': c6, 's': sym_of(c6), 'nm': snm, 'ci': []}
            elif (not st['nm'] or st['nm'] == c6) and snm:
                st['nm'] = snm
            st['ci'].append(idx)
    arr = sorted(stocks.values(), key=lambda x: x['c'])
    o = {'at': time.strftime('%Y-%m-%d'), 'concepts': concepts, 'stocks': arr}
    io.open(TREE, 'w', encoding='utf-8', newline='').write(
        json.dumps(o, ensure_ascii=False, separators=(',', ':')))
    print('概念分类已刷新：%d 个概念（成分 ≥ %d 只）· %d 只成分股'
          % (len(concepts), MIN_STOCKS, len(arr)), flush=True)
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
            out.sort(key=lambda x: x[0])
            return out
        except Exception:
            time.sleep(0.5 * (attempt + 1))
    return None


def r1(x):
    return math.floor(x * 10 + 0.5) / 10.0


def main():
    dry = '--dry' in sys.argv
    dump = sys.argv[sys.argv.index('--dump') + 1] if '--dump' in sys.argv else None
    workers = int(sys.argv[sys.argv.index('--workers') + 1]) if '--workers' in sys.argv else 8
    tree = build_tree('--refresh-tree' in sys.argv, workers=min(workers, 10))
    concepts, stocks = tree['concepts'], tree['stocks']
    if dry:
        stocks = stocks[:40]
    NC, NT = len(concepts), len(MAS)
    want = KEEP
    nbar = want + max(MAS) - 1 + 4
    print('抓 %d 只个股日 K（%d 根，并发 %d）…' % (len(stocks), nbar, workers), flush=True)
    closes = {}
    got = fail = 0
    t0 = time.time()
    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(one, s['s'], nbar): s for s in stocks}
        for k, f in enumerate(cf.as_completed(futs), 1):
            s = futs[f]
            b = f.result()
            if not b:
                fail += 1
            else:
                got += 1
                closes[s['c']] = b
            if k % 500 == 0:
                print('  %d/%d 成功 %d 失败 %d %.0fs' % (k, len(stocks), got, fail, time.time() - t0), flush=True)

    alld = sorted(set(d for b in closes.values() for d, _ in b))
    if not alld:
        raise SystemExit('一只都没抓到，检查网络')
    days = alld[-want:]
    nd = len(days)
    dset = {d: i for i, d in enumerate(days)}
    print('交易日轴 %s ~ %s（%d 天），成功 %d 失败 %d，%.0fs'
          % (days[0], days[-1], nd, got, fail, time.time() - t0), flush=True)

    # up[ci][t][j] = 站上只数；tot[ci][t][j] = 有 MA 只数
    up = [[[0] * nd for _ in range(NT)] for _ in range(NC)]
    tot = [[[0] * nd for _ in range(NT)] for _ in range(NC)]
    stk = [[] for _ in range(NC)]
    base = []
    last_day = days[-1]
    for s in stocks:
        bars = closes.get(s['c'])
        if not bars or len(bars) < min(MAS):
            continue
        cs = [c for _, c in bars]
        nb = len(cs)
        pre = [0.0]
        for c in cs:
            pre.append(pre[-1] + c)
        cis = s['ci']
        for i in range(nb):
            j = dset.get(bars[i][0])
            if j is None:
                continue
            px = cs[i]
            vals = []
            for t, k in enumerate(MAS):
                if i + 1 < k:
                    vals.append(None)
                else:
                    vals.append(1 if px * k > pre[i + 1] - pre[i + 1 - k] else 0)
            if all(v is None for v in vals):
                continue
            for ci in cis:
                uc, tc = up[ci], tot[ci]
                for t in range(NT):
                    v = vals[t]
                    if v is None:
                        continue
                    tc[t][j] += 1
                    if v:
                        uc[t][j] += 1
        # 末日快照（个股最后一根正好是 days[-1]）；精度 0.0001，见文件头
        if bars[-1][0] == last_day:
            px = cs[-1]
            mas = []
            for t, k in enumerate(MAS):
                if nb < k:
                    mas.append(None)
                else:
                    mas.append(int(round((pre[nb] - pre[nb - k]) / k * 10000)))
            rec = [s['c'], s['nm'], int(round(px * 10000)), mas]
            for ci in cis:
                stk[ci].append(rec)
        # 实时用：末日前各档 (k−1) 日收盘和
        sums = []
        for k in MAS:
            q = k - 1
            sums.append(round(pre[nb] - pre[nb - q], 2) if nb >= q else None)
        base.append([s['c']] + sums + [list(cis)])

    print('概念 %d 个 · 成分股 %d 只 · 末行 %s' % (NC, len(stocks), last_day), flush=True)

    def wrow(ci, t, j):
        n = tot[ci][t][j]
        return r1(up[ci][t][j] * 100.0 / n) if n else None

    hist = []
    nrows = []
    for ci, c in enumerate(concepts):
        ws = [[wrow(ci, t, j) for j in range(nd)] for t in range(NT)]
        hist.append([c['code'], c['name']] + ws)
        nrows.append([c['code']] + [tot[ci][t][nd - 1] for t in range(NT)])
    if hist:
        top = sorted(nrows, key=lambda r: -(r[1] if r[1] else -1))[:5]
        names = {c['code']: c['name'] for c in concepts}
        print('  末日强 5（MA10）：' + ' / '.join('%s %.1f%%' % (names[r[0]], (10.0 * next(x for x in hist if x[0] == r[0])[2][-1] or 0) / 10) for r in top))

    stk_payloads = {}
    for ci, c in enumerate(concepts):
        stk_payloads[c['code']] = {'v': 1, 'ma': list(MAS), 'day': last_day, 's': stk[ci]}

    # hist 分片（每片 JSON ≤ 300KB）
    def chunk(rows, limit=300000, wrap=None):
        parts, cur, size = [], [], 2
        for row in rows:
            b = len(json.dumps(row, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))
            if cur and size + b > limit:
                parts.append(cur)
                cur, size = [], 2
            cur.append(row)
            size += b + 1
        if cur:
            parts.append(cur)
        return parts

    hparts = chunk(hist)
    bparts = chunk(base)
    hm = {'v': 1, 'ma': list(MAS), 'days': days, 'day': last_day, 'parts': len(hparts), 'n': NC}
    bm = {'v': 1, 'ma': list(MAS), 'day': last_day, 'parts': len(bparts)}
    n_obj = {'v': 1, 'ma': list(MAS), 'day': last_day, 'c': nrows}
    print('hist 行 %d → %d 片（%s 字节）；base 行 %d → %d 片（%s 字节）；stk %d 键（%s 字节）；n %s 字节'
          % (len(hist), len(hparts), [len(json.dumps(p, ensure_ascii=False, separators=(',', ':')).encode('utf-8')) for p in hparts],
             len(base), len(bparts), [len(json.dumps(p, ensure_ascii=False, separators=(',', ':')).encode('utf-8')) for p in bparts],
             len(stk_payloads), sum(len(json.dumps(v, ensure_ascii=False, separators=(',', ':')).encode('utf-8')) for v in stk_payloads.values()),
             len(json.dumps(n_obj, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))), flush=True)

    if dry:
        print('--dry：不写云端'); return
    if dump:
        blob = {'hm': hm, 'h': hparts, 'n': n_obj, 'bm': bm, 'b': bparts, 'stk': stk_payloads}
        io.open(dump, 'w', encoding='utf-8', newline='').write(
            json.dumps(blob, ensure_ascii=False, separators=(',', ':')))
        print('--dump：未写云端 → %s' % dump, flush=True)
        return

    url, tok = cred()
    t1 = time.time()
    for i, p in enumerate(hparts):
        setk(url, tok, 'concept:hist:%d' % i, {'v': 1, 'c': p})
    for i, p in enumerate(bparts):
        setk(url, tok, 'concept:base:%d' % i, {'v': 1, 's': p})
    setk(url, tok, 'concept:n', n_obj)
    for code, p in stk_payloads.items():
        setk(url, tok, 'concept:stk:' + code, p)
    setk(url, tok, 'concept:bm', bm)
    setk(url, tok, 'concept:hm', hm)      # 元信息最后写：页面先读 hm 再读分片，避免读到半套
    print('已写 concept:hm/hist×%d/n/base×%d/stk×%d，%.0fs'
          % (len(hparts), len(bparts), len(stk_payloads), time.time() - t1), flush=True)


if __name__ == '__main__':
    main()
