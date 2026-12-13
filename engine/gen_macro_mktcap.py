# -*- coding: utf-8 -*-
"""全 A 总市值日档 → Upstash `macro:mktcap`。

用途：中变量「估值位置」的证券化率 = 全 A 总市值 ÷ GDP(TTM)。
为什么要有脚本：新浪 `hs_a` 节点只有当前快照，没有历史；页面每次刷新能算当日值，
  但历史序列只能靠每天存一次。所以这里每天追加一行（只追加、先读后合并）。

口径：
  新浪 Market_Center.getHQNodeData 节点 hs_a，56 页 × 100 = 全部正常交易 A 股
  （含上交所 / 深交所 / 北交所，与「市值TRIN」同一节点）。
  mktcap 单位万元 → 亿元 = mktcap / 10000。
  停牌股 mktcap 仍在，故不剔除；缺 mktcap 的行跳过。

行格式：[日期, 总市值(亿元), 家数, 成交额(亿元)]

用法：
  python tools/gen_macro_mktcap.py --dry
  python tools/gen_macro_mktcap.py
  python tools/gen_macro_mktcap.py --strict
"""
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

KEY = 'macro:mktcap'
# v2.34：同一份快照顺手算「市值TRIN」5 档，写云端 cl:hist（页面只读）
KEY_HIST = 'cl:hist'
API = ('https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php'
       '/Market_Center.getHQNodeData?page={}&num=100&sort=symbol&asc=1'
       '&node=hs_a&symbol=&_s_r_a=page')
HDR = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                     'AppleWebKit/537.36 Chrome/120 Safari/537.36',
       'Referer': 'https://finance.sina.com.cn/'}
SRC = os.path.join(os.path.dirname(__file__), '..', 'index.html')
KEEP = 1500
KEEP_HIST = 1500
PAGES = 60
# 与页面 cloudAgg / CLOUD_BANDS 完全一致（含北交所，判涨 trade > settlement）
BANDS = [
    ('>5000亿', lambda v: v > 5000),
    ('1000-5000亿', lambda v: 1000 <= v <= 5000),
    ('500-1000亿', lambda v: 500 <= v < 1000),
    ('100-500亿', lambda v: 100 <= v < 500),
    ('<100亿', lambda v: v < 100),
]


def band_of(v):
    for i, (_, f) in enumerate(BANDS):
        if f(v):
            return i
    return -1


def http(u, timeout=25, hdr=None):
    req = urllib.request.Request(u, headers=hdr or HDR)
    return urllib.request.urlopen(req, timeout=timeout).read()


def cred():
    u = (os.environ.get('UPSTASH_REDIS_REST_URL') or os.environ.get('UPSTASH_URL') or '').strip()
    t = (os.environ.get('UPSTASH_REDIS_REST_TOKEN') or os.environ.get('UPSTASH_TOKEN') or '').strip()
    if u and t:
        return u.rstrip('/'), t
    if not os.path.exists(SRC):
        raise SystemExit('缺少凭据：没有 UPSTASH_REDIS_REST_URL/TOKEN，且找不到 index.html')
    import io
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
    j = json.loads(urllib.request.urlopen(r, timeout=20).read().decode('utf-8'))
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
    return urllib.request.urlopen(r, timeout=25).read().decode('utf-8')


def one(p):
    try:
        raw = http(API.format(p)).decode('utf-8', 'replace').strip()
        if not raw or raw in ('null', '[]'):
            return []
        return json.loads(raw)
    except Exception:
        return None


def snapshot():
    """并发抓 60 页（56 页够，多抓 4 页当保险）。

    返回 ([总市值亿, 家数, 成交额亿], 5 档汇总)。
    5 档汇总每档：[家数, 红盘率×10, 涨额比×10, 该档成交额亿]，整数存储省 payload。
    分红率存 ×10 整数（45.3% → 453），页面 /10 还原，精度与页面显示一致（1 位小数）。
    """
    tot = 0.0
    amt = 0.0
    n = 0
    bad = 0
    bn = [0] * 5
    bup = [0] * 5
    bamt = [0.0] * 5
    bupamt = [0.0] * 5
    with ThreadPoolExecutor(max_workers=6) as ex:
        for res in ex.map(one, range(1, PAGES + 1)):
            if res is None:
                bad += 1
                continue
            for r in res:
                mc = r.get('mktcap')
                try:
                    v = float(mc)
                except (TypeError, ValueError):
                    continue
                if v <= 0:
                    continue
                tot += v / 10000.0
                n += 1
                try:
                    amt += float(r.get('amount') or 0) / 1e8
                except (TypeError, ValueError):
                    pass
                # ---- 市值TRIN 5 档（与页面 cloudAgg 同口径：要有有效现价与昨收） ----
                try:
                    tr = float(r.get('trade'))
                    pv = float(r.get('settlement'))
                except (TypeError, ValueError):
                    continue
                if tr <= 0 or pv <= 0:
                    continue
                bi = band_of(v / 10000.0)
                if bi < 0:
                    continue
                bn[bi] += 1
                try:
                    a = float(r.get('amount') or 0)
                except (TypeError, ValueError):
                    a = 0.0
                ok = a > 0
                if ok:
                    bamt[bi] += a
                if tr > pv:
                    bup[bi] += 1
                    if ok:
                        bupamt[bi] += a
    if bad:
        raise RuntimeError('%d 页抓取失败，样本不完整不写入' % bad)
    if n < 3000:
        raise RuntimeError('只拿到 %d 只，样本不足（正常 5000+），不写入' % n)
    bands = []
    for i in range(5):
        red10 = int(round(bup[i] / bn[i] * 1000)) if bn[i] else None
        ab10 = int(round(bupamt[i] / bamt[i] * 1000)) if bamt[i] > 0 else None
        bands.append([bn[i], red10, ab10, int(round(bamt[i] / 1e8))])
    return [round(tot, 2), n, round(amt, 2)], bands


def fail(msg, strict):
    print(json.dumps({'ok': False, 'err': msg}, ensure_ascii=False))
    if strict:
        sys.exit(1)


def trade_day():
    """北京时间今天；周末回退到最近的周五 —— 周末抓到的快照其实是上一个交易日收盘，
    记成周六会在图上多出一个平台点，语义也不对。"""
    t = time.time() + 8 * 3600
    wd = int(time.strftime('%w', time.gmtime(t)))     # 0=周日 6=周六
    back = 1 if wd == 6 else (2 if wd == 0 else 0)
    return time.strftime('%Y-%m-%d', time.gmtime(t - back * 86400))


def hist_merge(url, tok, day, bands):
    """把当日 5 档并入云端 cl:hist（先读后合并、只追加、同一天覆盖；读不到一个字都不写）。

    行格式：[日期, [5档家数], [5档红盘率×10], [5档涨额比×10], [5档成交额亿]]
    独立于 macro:mktcap 的写入口：任一键失败不影响另一个。
    """
    try:
        cur = kv_get(url, tok, KEY_HIST)
    except Exception as e:
        print('cl:hist 读取失败，本轮不写：%s' % e, flush=True)
        return None
    rows = {}
    for r in ((cur or {}).get('rows') or []):
        if not r or not r[0]:
            continue
        d = str(r[0])[:10]
        try:                                  # 清掉历史误记的周末点
            if time.strptime(d, '%Y-%m-%d').tm_wday >= 5:
                continue
        except ValueError:
            continue
        rows[d] = r
    before = len(rows)
    rows[day] = [day, [b[0] for b in bands], [b[1] for b in bands],
                 [b[2] for b in bands], [b[3] for b in bands]]
    ks = sorted(rows)
    out = {'v': 1, 'ts': int(time.time() * 1000), 'day': ks[-1],
           'bands': [b[0] for b in BANDS],
           'rows': [rows[k] for k in ks][-KEEP_HIST:]}
    try:
        kv_set(url, tok, out, KEY_HIST)
    except Exception as e:
        print('cl:hist 写入失败：%s' % e, flush=True)
        return None
    try:
        back = kv_get(url, tok, KEY_HIST) or {}
    except Exception:
        back = {}
    bd = back.get('rows') or []
    return {'cloud_before': before, 'cloud_days': len(bd),
            'first': bd[0][0] if bd else None, 'last': bd[-1][0] if bd else None}


def main():
    dry = '--dry' in sys.argv
    strict = '--strict' in sys.argv
    day = trade_day()
    try:
        row, bands = snapshot()
    except Exception as e:
        fail('snapshot failed: %s' % e, strict)
        return
    print('%s 总市值 %s 亿元 · %d 只 · 成交额 %s 亿元' % (day, row[0], row[1], row[2]), flush=True)
    print('5 档：' + ' · '.join('%s %d家 红盘%s 涨额%s 额%s亿' % (
        BANDS[i][0], bands[i][0],
        ('%.1f%%' % (bands[i][1] / 10.0)) if bands[i][1] is not None else '—',
        ('%.1f%%' % (bands[i][2] / 10.0)) if bands[i][2] is not None else '—',
        bands[i][3]) for i in range(5)), flush=True)
    if dry:
        print(json.dumps({'dry': True, 'row': row, 'bands': bands}, ensure_ascii=False))
        return

    url, tok = cred()
    try:
        cur = kv_get(url, tok)
    except Exception as e:
        fail('cloud read failed, abort write: %s' % e, strict)
        return
    if cur is None:
        cur = {'v': 1, 'days': []}
    mix = {}
    for r in (cur.get('days') or []):
        if not r or not r[0]:
            continue
        d = str(r[0])[:10]
        try:                                  # 清掉历史误记的周末点
            if time.strptime(d, '%Y-%m-%d').tm_wday >= 5:
                continue
        except ValueError:
            continue
        mix[d] = r
    before = len(mix)
    mix[day] = [day] + row
    rows = [mix[k] for k in sorted(mix)][-KEEP:]
    out = {'v': 1, 'ts': int(time.time() * 1000), 'day': rows[-1][0], 'days': rows}
    hs = hist_merge(url, tok, day, bands)     # 先写历史键：独立失败，不拖累主键
    kv_set(url, tok, out)
    try:
        back = kv_get(url, tok) or {}
    except Exception:
        back = {}
    bd = back.get('days') or []
    print(json.dumps({'ok': True, 'cloud_before': before, 'cloud_days': len(bd),
                      'first': bd[0][0] if bd else None,
                      'last': bd[-1][0] if bd else None, 'hist': hs}, ensure_ascii=False))


if __name__ == '__main__':
    main()
