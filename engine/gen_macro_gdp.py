# -*- coding: utf-8 -*-
"""GDP 季度（累计值与同比）→ Upstash `macro:gdp`。

为什么要有这个脚本：东财 `RPT_ECONOMY_GDP` 带 `ACAO: *`，页面本来可以直连，但
① 「估值位置」要的不是当期 GDP 而是**滚动四季 TTM**，TTM 需要「本季累计 − 上年同季
   累计 + 上年全年」三项，任何一季缺了就断档 —— 历史季度不会变，交给脚本一次写全更稳；
② 页面直连每次都要拉 48 个季度的全字段 JSON（含大量用不到的口径字段），
   与「云端归档、页面只读」不一致。所以改成每日脚本写云端。

口径：
  东财 `DOMESTICL_PRODUCT_BASE` = 当季**累计** GDP（亿元），`TIME` 形如「2026年第1-3季度」。
  脚本只存原始季度值（不做 TTM），**TTM 由页面算**，保证两侧口径唯一：
      TTM = 本季累计 − 上年同季累计 + 上年全年（Q4 累计本身即全年）

payload（紧凑）：
  {v:1, ts, day, quarters:[{y,q,cv,same,t,rd}, ...]}   # 48 个季度，升序

用法：
  python tools/gen_macro_gdp.py --dry
  python tools/gen_macro_gdp.py
  python tools/gen_macro_gdp.py --strict
"""
import io
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

KEY = 'macro:gdp'
API = ('https://datacenter-web.eastmoney.com/api/data/v1/get'
       '?reportName=RPT_ECONOMY_GDP&columns=ALL&pageNumber=1&pageSize=48'
       '&sortColumns=REPORT_DATE&sortTypes=-1&source=WEB&client=WEB')
HDR = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                     'AppleWebKit/537.36 Chrome/120 Safari/537.36',
       'Referer': 'https://data.eastmoney.com/'}
SRC = os.path.join(os.path.dirname(__file__), '..', 'index.html')
KEEP = 48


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


def num(v, n=2):
    try:
        return round(float(v), n)
    except (TypeError, ValueError):
        return None


def fetch():
    j = json.loads(http(API).decode('utf-8', 'replace'))
    data = ((j or {}).get('result') or {}).get('data') or []
    if not data:
        raise RuntimeError('RPT_ECONOMY_GDP 返回空')
    out = {}
    for x in data:
        t = str(x.get('TIME') or '')                 # "2026年第1-3季度"
        m = re.match(r'^(\d{4})年第(\d)(?:-(\d))?季度', t)
        if not m:
            continue
        q = int(m.group(3) or m.group(2))            # 累计到第几季度
        cv = num(x.get('DOMESTICL_PRODUCT_BASE'))
        if cv is None or cv <= 0:
            continue
        out['%sQ%d' % (m.group(1), q)] = {
            'y': int(m.group(1)), 'q': q, 'cv': cv,
            'same': num(x.get('SUM_SAME')), 't': t,
            'rd': str(x.get('REPORT_DATE') or '')[:10]}
    rows = [out[k] for k in sorted(out, key=lambda s: (int(s[:4]), int(s[5:])))]
    if not rows:
        raise RuntimeError('一个季度都没解析出来')
    return rows[-KEEP:]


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
    print('%d 个季度：%dQ%d → %dQ%d' % (len(rows), rows[0]['y'], rows[0]['q'],
                                       last['y'], last['q']), flush=True)
    print('末值 %s · 累计 %s 亿元 · 同比 %s%%' % (last['t'], last['cv'], last['same']), flush=True)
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
        cur = {'v': 1, 'quarters': []}
    mix = {}
    for r in (cur.get('quarters') or []):
        if r and r.get('y') and r.get('q'):
            mix['%sQ%s' % (r['y'], r['q'])] = r
    before = len(mix)
    for r in rows:
        mix['%sQ%s' % (r['y'], r['q'])] = r      # 季度值会被修订（初步核算 → 最终核实）
    keys = sorted(mix, key=lambda s: (int(s[:4]), int(s[5:])))
    out_rows = [mix[k] for k in keys][-KEEP:]
    out = {'v': 1, 'ts': int(time.time() * 1000), 'day': out_rows[-1].get('rd'),
           'quarters': out_rows}
    kv_set(url, tok, out)
    try:
        back = kv_get(url, tok) or {}
    except Exception:
        back = {}
    bq = back.get('quarters') or []
    print(json.dumps({'ok': True, 'fetched': len(rows), 'cloud_before': before,
                      'cloud_q': len(bq),
                      'first': '%sQ%s' % (bq[0]['y'], bq[0]['q']) if bq else None,
                      'last': '%sQ%s' % (bq[-1]['y'], bq[-1]['q']) if bq else None},
                     ensure_ascii=False))


if __name__ == '__main__':
    main()
