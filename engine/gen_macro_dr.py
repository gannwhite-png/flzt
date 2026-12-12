# -*- coding: utf-8 -*-
"""DR007（FDR007 日频）→ Upstash `macro:dr007`。

为什么要有这个脚本：中国货币网 FrrHis 的 FDR007（存款类机构 7 天质押式回购定盘利率，
即常说的 DR007）虽然带 `Access-Control-Allow-Origin: *` 可以在浏览器直连，但
① 一次查询超过约 200 条会**直接返回空数组**（查一年实测 0 条），页面得按半年切段拼，
② 每开一次页面就打两次外网请求，与「云端统一归档、页面只读」的口径不一致。
所以改成脚本每日写云端，页面只读。

口径：
  FDR007 单位 %，保留 4 位。取最近 KEEP 个交易日（全量试探上限，实测只能到 2017-05-31），
  用于画日线 + 20 日均线 + 一年中位数分位。

payload（紧凑）：
  {v:1, ts, day, days:[[日期, FDR007], ...]}

用法：
  python tools/gen_macro_dr.py --dry
  python tools/gen_macro_dr.py
  python tools/gen_macro_dr.py --strict     # CI 用，失败返回码 1
"""
import io
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

KEY = 'macro:dr007'
API = ('https://www.chinamoney.com.cn/ags/ms/cm-u-bk-currency/FrrHis'
       '?lang=CN&startDate={}&endDate={}')
HDR = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                     'AppleWebKit/537.36 Chrome/120 Safari/537.36'}
SRC = os.path.join(os.path.dirname(__file__), '..', 'index.html')
KEEP = 3000           # V2.32：400 → 3000。FDR007 **真实首日 2017-05-31**，更早全是字符串 "---"（缺测），
                      # 所以 3000 只是试探上限，实际落到约 2379 天；再往上加也是空跑。
SEG = 190             # 单次跨度：约 190 自然日 ≈ 130 个交易日 < 200 条上限
SEG_MAX = 26          # 最多 26 段 ≈ 13.5 年，够 3000 个交易日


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


def shift(days):
    return time.strftime('%Y-%m-%d', time.gmtime(time.time() + 8 * 3600 - days * 86400))


def seg(s, e):
    j = json.loads(http(API.format(s, e)).decode('utf-8', 'replace'))
    out = {}
    for x in ((j or {}).get('records') or []):
        m = x.get('frValueMap') if isinstance(x, dict) else None
        if not m:
            continue
        d = str(m.get('date') or '')[:10]
        v = num(m.get('FDR007'))
        if re.match(r'^\d{4}-\d{2}-\d{2}$', d) and v is not None and v > 0:
            out[d] = v
    return out


def fetch():
    """从今天往前按 SEG 切段，凑够 KEEP 个交易日就停。单段之间隔 0.6s 防限流。"""
    mix = {}
    got_any = False
    for i in range(SEG_MAX):                # 最多 26 段 ≈ 13.5 年，够 3000 个交易日
        e = shift(i * SEG)
        s = shift((i + 1) * SEG)
        if i:
            time.sleep(0.6)
        part = seg(s, e)
        if part:
            got_any = True
            mix.update(part)
        elif got_any:
            break                           # 已经有数据，后面段空就是到头了
    if not mix:
        raise RuntimeError('FrrHis 返回空（可能被限流或接口改版）')
    rows = [[d, mix[d]] for d in sorted(mix)][-KEEP:]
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
    print('%d 个交易日：%s → %s' % (len(rows), rows[0][0], rows[-1][0]), flush=True)
    print('末值 DR007 %s%%' % rows[-1][1], flush=True)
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
        if r and r[0]:
            mix[str(r[0])[:10]] = num(r[1])
    before = len(mix)
    for d, v in rows:
        mix[d] = v                          # 同一天以本次为准（定盘利率会被修订）
    out_rows = [[d, mix[d]] for d in sorted(mix)][-KEEP:]
    out = {'v': 1, 'ts': int(time.time() * 1000), 'day': out_rows[-1][0], 'days': out_rows}
    kv_set(url, tok, out)
    try:
        back = kv_get(url, tok) or {}
    except Exception:
        back = {}
    bd = back.get('days') or []
    print(json.dumps({'ok': True, 'fetched': len(rows), 'cloud_before': before,
                      'cloud_days': len(bd), 'first': bd[0][0] if bd else None,
                      'last': bd[-1][0] if bd else None}, ensure_ascii=False))


if __name__ == '__main__':
    main()
