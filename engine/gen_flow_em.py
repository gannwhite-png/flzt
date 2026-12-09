# -*- coding: utf-8 -*-
"""三大宽基指数「每日资金流向」：主力资金流口径（东财大单 + 超大单）。

口径
  源    东财 push2his /api/qt/stock/fflow/daykline/get
  字段  f51 日期 / f52 主力净流入（元，= 大单 + 超大单）/ f62 收盘 / f63 涨跌幅%
  换算  元 -> 亿元

重要限制（实测）
  1. 接口硬上限 120 个交易日，lmt 传更大直接断连，历史只能靠每天抓一次累积。
  2. 限流极严：连发 4~5 次就 Remote end closed connection，封禁持续数小时。
     所以本脚本对三个指数各发一次，间隔 60 秒，绝不在页面里实时请求。

用法
  python gen_flow_em.py                # 抓一次，只打印
  python gen_flow_em.py --push         # 合并写云端 flow:em
  python gen_flow_em.py --gap 90       # 加大请求间隔（被封过就调大）
"""
import argparse
import io
import json
import os
import re
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), 'index.html')
KEY = 'flow:em'

IDX = [('50', '1.000016'), ('300', '1.000300'), ('1000', '1.000852')]
HDR = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
       "Referer": "https://data.eastmoney.com/zjlx/000300.html",
       "Accept": "*/*"}
API = ("https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get"
       "?lmt=0&klt=101&secid={}&fields1=f1,f2,f3,f7"
       "&fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63")


def get(url, timeout=25, retries=2):
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=HDR)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode('utf-8', 'replace')
        except Exception as e:
            last = e
            time.sleep(3 * (i + 1))
    raise last


def fetch(secid):
    """返回 {day: (主力净额亿元, 涨跌幅%)}"""
    j = json.loads(get(API.format(secid)))
    ks = ((j.get('data') or {}).get('klines') or [])
    out = {}
    for row in ks:
        f = row.split(',')
        if len(f) < 13:
            continue
        try:
            out[f[0]] = (round(float(f[1]) / 1e8, 2), round(float(f[12]), 2))
        except Exception:
            pass
    return out


def cred():
    # _FL_LOCAL_CRED (green build)：优先本机服务，没有才回退读 index.html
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


def kv_get(url, tok):
    u = url + '/get/' + urllib.parse.quote(KEY, safe='')
    r = urllib.request.Request(u, headers={'Authorization': 'Bearer ' + tok})
    j = json.loads(urllib.request.urlopen(r, timeout=20).read().decode('utf-8'))
    if not j.get('result'):
        return None
    try:
        return json.loads(j['result'])
    except Exception:
        return None


def kv_set(url, tok, payload):
    u = url + '/set/' + urllib.parse.quote(KEY, safe='')
    body = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    r = urllib.request.Request(u, data=body, method='POST',
                               headers={'Authorization': 'Bearer ' + tok,
                                        'Content-Type': 'text/plain'})
    return urllib.request.urlopen(r, timeout=20).read().decode('utf-8')


def merge(new, old, keep=750):
    """按日期合并，新的覆盖旧的；某指数当天缺失就留 null，绝不用 0 顶替。"""
    cols = [k for k, _ in IDX]
    book = {}
    if old and isinstance(old.get('days'), list):
        for i, d in enumerate(old['days']):
            book[d] = [None, None, None]
            for c, key in enumerate(('amt', 'pct')):
                arr = (old.get(key) or [])
                if i < len(arr) and isinstance(arr[i], list):
                    for j in range(min(3, len(arr[i]))):
                        if book[d][j] is None:
                            book[d][j] = [None, None]
                        book[d][j][c] = arr[i][j]
    for c, k in enumerate(cols):
        for d, (amt, pct) in new.get(k, {}).items():
            if d not in book:
                book[d] = [None, None, None]
            if book[d][c] is None:
                book[d][c] = [None, None]
            book[d][c] = [amt, pct]
    days = sorted(book)[-keep:]
    amt, pct = [], []
    for d in days:
        amt.append([(book[d][j][0] if book[d][j] else None) for j in range(3)])
        pct.append([(book[d][j][1] if book[d][j] else None) for j in range(3)])
    return {'v': 1, 'days': days, 'amt': amt, 'pct': pct}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--gap', type=int, default=60, help='三个指数之间的等待秒数')
    ap.add_argument('--push', action='store_true')
    ap.add_argument('--json', default='flow_em.json')
    a = ap.parse_args()

    new = {}
    for i, (k, secid) in enumerate(IDX):
        try:
            d = fetch(secid)
            new[k] = d
            ds = sorted(d)
            print('%s %s  %d 天  %s ~ %s  末日主力 %+.1f 亿' %
                  (k, secid, len(ds), ds[0], ds[-1], d[ds[-1]][0]) if ds else '%s 空' % k)
        except Exception as e:
            new[k] = {}
            print('%s %s 失败：%s' % (k, secid, e))
        if i < len(IDX) - 1:
            time.sleep(a.gap)

    if not any(new.values()):
        raise SystemExit('三个指数全部失败（大概率被限流），本次不写')

    old = None
    if a.push:
        url, tok = cred()
        old = kv_get(url, tok)
    out = merge(new, old)
    dst = os.path.join(HERE, a.json)
    json.dump(out, open(dst, 'w', encoding='utf-8'), ensure_ascii=False)
    print('合并后 %d 天  %s ~ %s' % (len(out['days']), out['days'][0], out['days'][-1]))
    print('末日 %s 主力 50=%s 300=%s 1000=%s' %
          (out['days'][-1], out['amt'][-1][0], out['amt'][-1][1], out['amt'][-1][2]))

    if a.push:
        url, tok = cred()
        kv_set(url, tok, out)
        back = kv_get(url, tok) or {}
        print('云端 %s 已写入：%d 天' % (KEY, len(back.get('days') or [])))


if __name__ == '__main__':
    main()
