# -*- coding: utf-8 -*-
"""沪深300 PE-TTM 十年周档 → Upstash `macro:pe300`。

为什么要有这个脚本：蛋卷（danjuanfunds.com）的 djapi 给的是**官方口径 PE-TTM 与
十年周频历史**（516 点，2016-12 至今），但它**不返回 Access-Control-Allow-Origin**，
浏览器直连必然被 CORS 拦。所以历史由脚本写云端，页面只读云端。

口径：
  pe_history/SH000300?day=all  → 周频 PE-TTM（每周一条，最后一条是当日）
  detail/SH000300              → 当前 PE / PB / 官方分位 / ROE / 股息率
  **分位由页面用本地 pe 数组自算**（同一口径，可复现）；官方 pe_percentile 只做对照。

payload（紧凑）：
  {v:1, ts, day, pe:[[日期,PE],...], now:{pe,pb,pePct,pbPct,roe,yld,date}}

用法：
  python tools/gen_macro_pe.py --dry
  python tools/gen_macro_pe.py
  python tools/gen_macro_pe.py --strict     # CI 用，失败返回码 1
"""
import io
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

KEY = 'macro:pe300'
BASE = 'https://danjuanfunds.com/djapi/index_eva/'
HDR = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                     'AppleWebKit/537.36 Chrome/120 Safari/537.36',
       'Referer': 'https://danjuanfunds.com/'}
SRC = os.path.join(os.path.dirname(__file__), '..', 'index.html')
KEEP = 800


def http(u, timeout=30, hdr=None):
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


def num(v, n=4):
    try:
        return round(float(v), n)
    except (TypeError, ValueError):
        return None


def fetch():
    j = json.loads(http(BASE + 'pe_history/SH000300?day=all').decode('utf-8', 'replace'))
    arr = ((j or {}).get('data') or {}).get('index_eva_pe_growths') or []
    rows = []
    for x in arr:
        ts = x.get('ts')
        pe = num(x.get('pe'))
        if not ts or pe is None:
            continue
        d = time.strftime('%Y-%m-%d', time.gmtime(int(ts) / 1000 + 8 * 3600))
        rows.append([d, pe])
    if not rows:
        raise RuntimeError('pe_history 为空')
    rows.sort(key=lambda r: r[0])
    # 同一日期去重（保留后到的）
    ded = {}
    for d, pe in rows:
        ded[d] = pe
    rows = [[d, ded[d]] for d in sorted(ded)][-KEEP:]

    now = {}
    try:
        k = json.loads(http(BASE + 'detail/SH000300').decode('utf-8', 'replace'))
        d = (k or {}).get('data') or {}
        now = {'pe': num(d.get('pe')), 'pb': num(d.get('pb')),
               'pePct': num(d.get('pe_percentile')), 'pbPct': num(d.get('pb_percentile')),
               'roe': num(d.get('roe')), 'yld': num(d.get('yeild')),
               'date': d.get('date')}
    except Exception:
        now = {}
    return rows, now


def fail(msg, strict):
    print(json.dumps({'ok': False, 'err': msg}, ensure_ascii=False))
    if strict:
        sys.exit(1)


def main():
    dry = '--dry' in sys.argv
    strict = '--strict' in sys.argv
    try:
        rows, now = fetch()
    except Exception as e:
        fail('fetch failed: %s' % e, strict)
        return
    print('%d 个周档：%s → %s' % (len(rows), rows[0][0], rows[-1][0]), flush=True)
    print('末值 PE %s · 官方分位 %s · PB %s' % (rows[-1][1], now.get('pePct'), now.get('pb')), flush=True)
    if dry:
        for r in rows[-3:]:
            print('  ' + json.dumps(r, ensure_ascii=False), flush=True)
        return

    url, tok = cred()
    try:
        cur = kv_get(url, tok)
    except Exception as e:
        fail('cloud read failed, abort write: %s' % e, strict)
        return
    if cur is None:
        cur = {'v': 1, 'pe': []}
    mix = {}
    for r in (cur.get('pe') or []):
        if r and r[0]:
            mix[str(r[0])[:10]] = num(r[1])
    before = len(mix)
    for d, pe in rows:
        mix[d] = pe
    out_rows = [[d, mix[d]] for d in sorted(mix)][-KEEP:]
    out = {'v': 1, 'ts': int(time.time() * 1000), 'day': out_rows[-1][0],
           'pe': out_rows, 'now': now}
    kv_set(url, tok, out)
    try:
        back = kv_get(url, tok) or {}
    except Exception:
        back = {}
    bd = back.get('pe') or []
    print(json.dumps({'ok': True, 'fetched': len(rows), 'cloud_before': before,
                      'cloud_rows': len(bd), 'first': bd[0][0] if bd else None,
                      'last': bd[-1][0] if bd else None}, ensure_ascii=False))


if __name__ == '__main__':
    main()
