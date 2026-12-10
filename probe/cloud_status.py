# -*- coding: utf-8 -*-
"""读完云端各键，打一张「哪个键更新到哪一天」的表。

用途：Actions 每天跑完后，一眼就能看出哪个任务没落地。
不写任何东西，只 GET。

字段形状不统一（有的 days 是行数组、有的是日期字符串数组、turn:hist 叫 rows），
所以这里做通用探测：优先 days[-1][0]，其次 days[-1]，再其次 rows[-1][0]。
"""
import io
import json
import os
import sys
import urllib.parse
import urllib.request

KEYS = [
    ('margin:hist', '融资余额'),
    ('basis:hist', '期指升贴水'),
    ('pcr:hist', '期权 PCR'),
    ('rate:hist', '利率'),
    ('sector:hist', '板块宽度'),
    ('etf:index', '加仓指数'),
    ('flow:etf', 'ETF 资金流'),
    ('flow:em', '指数资金流'),
    ('turn:hist', '两市成交额'),
    ('etf:tn:hist', 'ETF 四指数日档'),
    ('breadth:latest', '广度日档 TRIN/MCL/涨跌停'),
]


def cred():
    u = (os.environ.get('UPSTASH_REDIS_REST_URL') or os.environ.get('UPSTASH_URL') or '').strip()
    t = (os.environ.get('UPSTASH_REDIS_REST_TOKEN') or os.environ.get('UPSTASH_TOKEN') or '').strip()
    if not (u and t):
        raise SystemExit('缺少 UPSTASH_REDIS_REST_URL / UPSTASH_REDIS_REST_TOKEN')
    return u.rstrip('/'), t


def get(url, tok, key):
    r = urllib.request.Request(url + '/get/' + urllib.parse.quote(key, safe=''),
                               headers={'Authorization': 'Bearer ' + tok})
    j = json.loads(urllib.request.urlopen(r, timeout=25).read().decode('utf-8'))
    raw = j.get('result')
    if not raw:
        return None, 0
    try:
        return json.loads(raw), len(raw)
    except Exception:
        return None, len(raw)


def last_day(o):
    """通用的「最后一天」探测。"""
    if not isinstance(o, dict):
        return '?', 0
    d = o.get('days')
    if isinstance(d, list) and d:
        n = len(d)
        x = d[-1]
        if isinstance(x, dict):
            return str(x.get('d') or x.get('day') or '?'), n
        if isinstance(x, list) and x:
            return str(x[0]), n
        return str(x), n
    r = o.get('rows')
    if isinstance(r, list) and r:
        x = r[-1]
        return (str(x[0]) if isinstance(x, list) and x else '?'), len(r)
    if o.get('day'):
        return str(o['day']), 0
    return '?', 0


def main():
    url, tok = cred()
    rows = []
    for key, name in KEYS:
        try:
            o, size = get(url, tok, key)
        except Exception as e:
            rows.append((name, key, 'ERR ' + str(e)[:40], '-', '-'))
            continue
        if o is None:
            rows.append((name, key, '缺失', '-', '%d B' % size if size else '-'))
            continue
        day, n = last_day(o)
        rows.append((name, key, day, str(n) if n else '-', '%d B' % size))

    print('%-12s %-14s %-12s %6s %9s' % ('任务', '键', '末日', '行数', '体积'))
    for r in rows:
        print('%-12s %-14s %-12s %6s %9s' % r)

    md = os.environ.get('GITHUB_STEP_SUMMARY')
    if md:
        with io.open(md, 'a', encoding='utf-8') as f:
            f.write('\n### 云端落地情况\n\n')
            f.write('| 任务 | 云端键 | 末日 | 行数 | 体积 |\n|---|---|---|---|---|\n')
            for r in rows:
                f.write('| %s | `%s` | %s | %s | %s |\n' % r)


if __name__ == '__main__':
    main()
