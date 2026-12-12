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
API = ('https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php'
       '/Market_Center.getHQNodeData?page={}&num=100&sort=symbol&asc=1'
       '&node=hs_a&symbol=&_s_r_a=page')
HDR = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                     'AppleWebKit/537.36 Chrome/120 Safari/537.36',
       'Referer': 'https://finance.sina.com.cn/'}
SRC = os.path.join(os.path.dirname(__file__), '..', 'index.html')
KEEP = 1500
PAGES = 60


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
    """并发抓 60 页（56 页够，多抓 4 页当保险），返回 [总市值亿, 家数, 成交额亿]。"""
    tot = 0.0
    amt = 0.0
    n = 0
    bad = 0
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
    if bad:
        raise RuntimeError('%d 页抓取失败，样本不完整不写入' % bad)
    if n < 3000:
        raise RuntimeError('只拿到 %d 只，样本不足（正常 5000+），不写入' % n)
    return [round(tot, 2), n, round(amt, 2)]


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


def main():
    dry = '--dry' in sys.argv
    strict = '--strict' in sys.argv
    day = trade_day()
    try:
        row = snapshot()
    except Exception as e:
        fail('snapshot failed: %s' % e, strict)
        return
    print('%s 总市值 %s 亿元 · %d 只 · 成交额 %s 亿元' % (day, row[0], row[1], row[2]), flush=True)
    if dry:
        print(json.dumps({'dry': True, 'row': row}, ensure_ascii=False))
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
    kv_set(url, tok, out)
    try:
        back = kv_get(url, tok) or {}
    except Exception:
        back = {}
    bd = back.get('days') or []
    print(json.dumps({'ok': True, 'cloud_before': before, 'cloud_days': len(bd),
                      'first': bd[0][0] if bd else None,
                      'last': bd[-1][0] if bd else None}, ensure_ascii=False))


if __name__ == '__main__':
    main()
