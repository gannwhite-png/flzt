# -*- coding: utf-8 -*-
"""香港 CNH HIBOR（离岸人民币同业拆借，8 个期限）→ Upstash `macro:hibor`。

为什么要有这个脚本：香港 TMA 新站是 Next.js App Router，首页 HTML 里连「CNH / HIBOR」
字样都没有，抓不到表；东财 `RPT_IMP_INTRESTRATEN` 的 `MARKET_CODE=005`+`CURRENCY_CODE=CNH`
是**长表**（一行 = 一个「日期 × 期限」），单页 500 条约 62 个交易日，页面直连要翻 4 页，
2000 多条 JSON 只为了 4 条曲线。改成每日脚本写云端，页面只读。

口径：
  REPORT_PERIOD 中文期限 → O/N·1W·2W·1M·2M·3M·6M·1Y 八档（页面用 on/w1/m1/m3 四条）。
  IR_RATE 单位 %，保留 4 位。取最近 KEEP=250 个交易日（约一年）。

payload（紧凑）：
  {v:1, ts, day, days:[{d,on,w1,w2,m1,m2,m3,m6,y1}, ...]}

用法：
  python tools/gen_macro_hibor.py --dry
  python tools/gen_macro_hibor.py
  python tools/gen_macro_hibor.py --strict
"""
import io
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

KEY = 'macro:hibor'
API = ('https://datacenter-web.eastmoney.com/api/data/v1/get'
       '?reportName=RPT_IMP_INTRESTRATEN'
       '&columns=REPORT_DATE%2CREPORT_PERIOD%2CIR_RATE'
       '&pageNumber={}&pageSize=500&sortColumns=REPORT_DATE&sortTypes=-1'
       '&source=WEB&client=WEB'
       '&filter=(MARKET_CODE%3D%22005%22)(CURRENCY_CODE%3D%22CNH%22)')
HDR = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                     'AppleWebKit/537.36 Chrome/120 Safari/537.36',
       'Referer': 'https://data.eastmoney.com/'}
SRC = os.path.join(os.path.dirname(__file__), '..', 'index.html')
KEEP = 3000          # V2.32：250 → 3000（约 2014 年中起 12 年；东财该表实测能到 2014-03）
PAGES = 55           # 55×500 条 ≈ 3400 个交易日，留够余量

TERMS = [('on', ('隔夜', 'O/N')), ('w1', ('1周',)), ('w2', ('2周',)),
         ('m1', ('1月',)), ('m2', ('2月',)), ('m3', ('3月',)),
         ('m6', ('6月',)), ('y1', ('1年',))]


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


def term_of(p):
    s = str(p or '')
    for k, keys in TERMS:
        for kw in keys:
            if kw in s:
                return k
    return None


def fetch():
    mix = {}
    for p in range(1, PAGES + 1):
        if p > 1:
            time.sleep(1.0)                 # 东财连发会断连
        j = json.loads(http(API.format(p)).decode('utf-8', 'replace'))
        data = ((j or {}).get('result') or {}).get('data') or []
        if not data:
            break
        for x in data:
            d = str(x.get('REPORT_DATE') or '')[:10]
            k = term_of(x.get('REPORT_PERIOD'))
            v = num(x.get('IR_RATE'))
            if not k or v is None or not re.match(r'^\d{4}-\d{2}-\d{2}$', d):
                continue
            if d not in mix:
                mix[d] = {'d': d, 'on': None, 'w1': None, 'w2': None, 'm1': None,
                          'm2': None, 'm3': None, 'm6': None, 'y1': None}
            mix[d][k] = v
    if not mix:
        raise RuntimeError('RPT_IMP_INTRESTRATEN 返回空')
    rows = [mix[d] for d in sorted(mix)][-KEEP:]
    return rows


def fail(msg, strict):
    print(json.dumps({'ok': False, 'err': msg}, ensure_ascii=False))
    if strict:
        sys.exit(1)


def main():
    dry = '--dry' in sys.argv
    strict = '--strict' in sys.argv
    try:
        rows = fetch()
    except Exception as e:
        fail('fetch failed: %s' % e, strict)
        return
    if not rows:
        fail('no data', strict)
        return
    last = rows[-1]
    print('%d 个交易日：%s → %s' % (len(rows), rows[0]['d'], last['d']), flush=True)
    print('末值：O/N %s · 1W %s · 1M %s · 3M %s'
          % (last['on'], last['w1'], last['m1'], last['m3']), flush=True)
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
        cur = {'v': 1, 'days': []}
    mix = {}
    for r in (cur.get('days') or []):
        if r and r.get('d'):
            mix[str(r['d'])[:10]] = r
    before = len(mix)
    for r in rows:
        mix[r['d']] = r
    out_rows = [mix[d] for d in sorted(mix)][-KEEP:]
    out = {'v': 1, 'ts': int(time.time() * 1000), 'day': out_rows[-1]['d'], 'days': out_rows}
    kv_set(url, tok, out)
    try:
        back = kv_get(url, tok) or {}
    except Exception:
        back = {}
    bd = back.get('days') or []
    print(json.dumps({'ok': True, 'fetched': len(rows), 'cloud_before': before,
                      'cloud_days': len(bd), 'first': bd[0]['d'] if bd else None,
                      'last': bd[-1]['d'] if bd else None}, ensure_ascii=False))


if __name__ == '__main__':
    main()
