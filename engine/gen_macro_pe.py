# -*- coding: utf-8 -*-
"""沪深300 PE-TTM → Upstash `macro:pe300`。

主序列（读数 / 分位 / 温度条 / 20·50·80 三线）用**蛋卷**十年周频（516 点，2016-12 起）；
V2.32 起另加**中证指数官网官方「滚动市盈率」(peg) 周档，2011-06-28 起（15.5 年、781 点）**
作为长历史参考线。两条线**不拼接、不换算**：

  实测同周对比（516 组）：中证比蛋卷 2016–2021 高 5~7%，2022 高 3.5%，2023 年后 ≈0（现 −2.7%）。
  口径差随时间漂移 → 任何"按比例拼接"都会造假；整体换成中证又会把
  「PE 13.37 / 十年分位 63.8%」变成「13.02 / 46.1%」，那是换结论不是补历史。
  所以：主指标不动，长线补上并**分别标注**。

为什么只到 2011：中证官方 `peg` 自 2011-06-28 才开始发布（2005–2010 全为 null）；
官方估值 xls 只有最近 20 个交易日；2005–2011 只有第三方重建、口径不可比，故不拼。

口径分工（页面据此展示）：
  PE 读数 / PE 分位 / 温度条 / 三线 → 蛋卷 `pe_history` + `detail`（主）
  PB / PB 分位 / 股息率 / ROE     → 蛋卷 `detail`
  2011–2016 长历史参考线          → 中证 `index-perf` 的 peg（周聚合，每周最后交易日）

payload（紧凑）：
  {v:2, ts, day, pe:[[日期,PE],...]（蛋卷）, cs:[[日期,PE],...]（中证）,
   now:{pe,pb,pePct,pbPct,roe,yld,date}, x:{day, dj, cs, diffPct}}

用法：
  python tools/gen_macro_pe.py --dry
  python tools/gen_macro_pe.py
  python tools/gen_macro_pe.py --strict   # CI 用，失败返回码 1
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

KEY = 'macro:pe300'
CS_URL = 'https://www.csindex.com.cn/csindex-home/perf/index-perf'
DJ_BASE = 'https://danjuanfunds.com/djapi/index_eva/'
HDR = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                     'AppleWebKit/537.36 Chrome/120 Safari/537.36',
       'Referer': 'https://www.csindex.com.cn/'}
DJ_HDR = {'User-Agent': HDR['User-Agent'], 'Referer': 'https://danjuanfunds.com/'}
SRC = os.path.join(os.path.dirname(__file__), '..', 'index.html')
CS_START = '20110101'       # 中证 peg 实际首日 2011-06-28
KEEP_DJ = 800               # 蛋卷周档（现 516）
KEEP_CS = 900               # 中证周档（现 781）
MIN_DJ = 400                # 蛋卷少于 400 周视为异常，拒绝覆盖
MIN_CS = 700                # 中证少于 700 周视为异常（只影响长线，不覆盖旧 cs）


def http(u, timeout=45, hdr=None):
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
    return urllib.request.urlopen(r, timeout=30).read().decode('utf-8')


def num(v, n=4):
    try:
        return round(float(v), n)
    except (TypeError, ValueError):
        return None


def fetch_dj():
    """蛋卷：主序列 + detail"""
    j = json.loads(http(DJ_BASE + 'pe_history/SH000300?day=all', hdr=DJ_HDR)
                   .decode('utf-8', 'replace'))
    arr = ((j or {}).get('data') or {}).get('index_eva_pe_growths') or []
    rows = []
    for x in arr:
        ts, pe = x.get('ts'), num(x.get('pe'))
        if not ts or pe is None:
            continue
        rows.append([time.strftime('%Y-%m-%d', time.gmtime(int(ts) / 1000 + 8 * 3600)), pe])
    if not rows:
        raise RuntimeError('pe_history 为空')
    rows.sort(key=lambda r: r[0])
    ded = {}
    for d, pe in rows:
        ded[d] = pe
    rows = [[d, ded[d]] for d in sorted(ded)]
    now = {}
    try:
        k = json.loads(http(DJ_BASE + 'detail/SH000300', hdr=DJ_HDR).decode('utf-8', 'replace'))
        d = (k or {}).get('data') or {}
        now = {'pe': num(d.get('pe')), 'pb': num(d.get('pb')),
               'pePct': num(d.get('pe_percentile')), 'pbPct': num(d.get('pb_percentile')),
               'roe': num(d.get('roe')), 'yld': num(d.get('yeild')),
               'date': d.get('date')}
    except Exception as e:
        print('  ! 蛋卷 detail 失败：%s' % e, flush=True)
    return rows, now


def fetch_cs():
    """中证 index-perf：日频 peg → 周聚合（每周最后一个交易日）"""
    end = time.strftime('%Y%m%d')
    u = CS_URL + '?' + urllib.parse.urlencode({'indexCode': '000300',
                                               'startDate': CS_START, 'endDate': end})
    j = json.loads(http(u).decode('utf-8', 'replace'))
    arr = (j or {}).get('data') or []
    if not arr:
        raise RuntimeError('index-perf 返回空')
    daily = {}
    for x in arr:
        d = str(x.get('tradeDate') or '').strip()
        pe = num(x.get('peg'))
        if len(d) == 8 and pe is not None and pe > 0:
            daily['%s-%s-%s' % (d[:4], d[4:6], d[6:])] = pe
    if not daily:
        raise RuntimeError('index-perf 里 peg 全空')
    wk = {}
    for d in sorted(daily):
        iso = datetime.strptime(d, '%Y-%m-%d').isocalendar()
        wk[(iso[0], iso[1])] = d
    rows = [[wk[k], daily[wk[k]]] for k in sorted(wk)]
    rows.sort(key=lambda r: r[0])
    return rows, len(daily)


def quant(vals, v):
    vs = [x for x in vals if x is not None]
    if not vs or v is None:
        return None
    lo = sum(1 for x in vs if x < v)
    eq = sum(1 for x in vs if x == v)
    return (lo + eq * 0.5) / len(vs)


def fail(msg, strict):
    print(json.dumps({'ok': False, 'err': msg}, ensure_ascii=False))
    if strict:
        sys.exit(1)


def main():
    dry = '--dry' in sys.argv
    strict = '--strict' in sys.argv
    try:
        dj, now = fetch_dj()
    except Exception as e:
        fail('蛋卷抓取失败：%s' % e, strict)
        return
    if len(dj) < MIN_DJ:
        fail('蛋卷周档只有 %d 条，不覆盖云端' % len(dj), strict)
        return
    dj = dj[-KEEP_DJ:]

    cs = []
    try:
        cs, ndays = fetch_cs()
        if len(cs) < MIN_CS:
            print('  ! 中证周档只有 %d 条，本次不更新长线' % len(cs), flush=True)
            cs = []
        else:
            cs = cs[-KEEP_CS:]
    except Exception as e:
        ndays = 0
        print('  ! 中证 index-perf 失败，沿用云端旧长线：%s' % e, flush=True)

    cur = None
    try:
        url, tok = cred()
        cur = kv_get(url, tok)
    except Exception as e:
        if dry:
            print('  ! 云端读失败（dry 可忽略）：%s' % e, flush=True)
            url = tok = None
        else:
            fail('cloud read failed, abort write: %s' % e, strict)
            return
    if cs and len(cs) >= MIN_CS:
        pass
    elif cur and (cur.get('cs') or []):
        cs = cur['cs']
        print('  沿用云端旧中证长线 %d 条' % len(cs), flush=True)

    vals = [r[1] for r in dj]
    cur_pe = now.get('pe') or vals[-1]
    q10 = quant(vals, cur_pe)
    print('蛋卷 %d 周：%s → %s ｜ 中证 %d 周（日频 %d 行）'
          % (len(dj), dj[0][0], dj[-1][0], len(cs), ndays), flush=True)
    print('末值 PE %s（蛋卷）· 分位 %s%%（自算）· 中证同周末值 %s'
          % (cur_pe, None if q10 is None else round(q10 * 100, 1),
             cs[-1][1] if cs else None), flush=True)
    if dry:
        for r in dj[-3:]:
            print('  dj ' + json.dumps(r, ensure_ascii=False), flush=True)
        for r in (cs[-3:] if cs else []):
            print('  cs ' + json.dumps(r, ensure_ascii=False), flush=True)
        return

    out = {'v': 2, 'ts': int(time.time() * 1000), 'day': dj[-1][0],
           'pe': dj, 'now': now}
    if cs:
        out['cs'] = cs
        out['x'] = {'day': cs[-1][0], 'cs': cs[-1][1], 'dj': vals[-1],
                    'diffPct': round((cs[-1][1] - vals[-1]) / vals[-1] * 100, 2)}
    kv_set(url, tok, out)
    try:
        back = kv_get(url, tok) or {}
    except Exception:
        back = {}
    bd, bc = back.get('pe') or [], back.get('cs') or []
    print(json.dumps({'ok': True, 'dj_rows': len(bd), 'cs_rows': len(bc),
                      'dj_first': bd[0][0] if bd else None,
                      'cs_first': bc[0][0] if bc else None,
                      'last': bd[-1][0] if bd else None,
                      'lastPE': bd[-1][1] if bd else None,
                      'x': back.get('x')}, ensure_ascii=False))


if __name__ == '__main__':
    main()
