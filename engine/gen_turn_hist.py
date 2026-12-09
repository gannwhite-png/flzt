# -*- coding: utf-8 -*-
"""生成「两市成交额」历史底稿：上证综指（沪市）+ 深证综指（深市）每日成交额。

数据源：同花顺 d.10jqka.com.cn 的 v6 line 接口（last.js，自带成交额字段），
         上证指数 zs_1A0001、深证综指 hs_399106。
输出：  tools/_turn_hist.json = [[YYYY-MM-DD, 沪市亿, 深市亿], ...] 按日期升序。

口径：
  - 沪市成交额 = 上证综指（000001）当日成交额（该指数成分＝沪市全部上市股票）
  - 深市成交额 = 深证综指（399106）当日成交额（同上，深市全部）
  - 总成交额   = 两者相加（不含北交所）
  - 「较上日」  = 当日成交额 − 上一交易日成交额，单位亿元（绝对变化，不是百分比）
"""
import io
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, '_turn_hist.json')
UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'
REF = 'http://stockpage.10jqka.com.cn/'


def _via_curl(url):
    """优先用 curl：同花顺对 TLS 指纹敏感，curl 的口径和本机一致。
    Windows 上二进制叫 curl.exe，Linux/macOS 只有 curl —— 别写死 .exe。"""
    exe = 'curl.exe' if os.name == 'nt' else 'curl'
    try:
        r = subprocess.run([exe, '-sS', '--ssl-no-revoke', '--max-time', '30',
                            '-H', 'User-Agent: ' + UA, '-H', 'Referer: ' + REF, url],
                           capture_output=True)
        return r.stdout
    except (FileNotFoundError, OSError):
        return b''


def _via_urllib(url):
    """没有 curl 时的兜底（某些精简容器里不装 curl）。"""
    req = urllib.request.Request(url)
    req.add_header('User-Agent', UA)
    req.add_header('Referer', REF)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read()
    except Exception:
        return b''


def fetch(code, path_cache):
    url = 'https://d.10jqka.com.cn/v6/line/%s/01/last.js' % code
    for attempt in range(3):
        raw = _via_curl(url) or _via_urllib(url)
        if raw:
            io.open(path_cache, 'wb').write(raw)
            return raw
        time.sleep(2 + attempt * 2)
    raise RuntimeError('fetch fail: ' + code)


def parse(raw):
    t = raw.decode('utf-8', 'replace')
    m = re.search(r'\((\{.*\})\)\s*;?\s*$', t, re.S)
    if not m:
        raise RuntimeError('unexpected payload: ' + t[:120])
    o = json.loads(m.group(1))
    out = {}
    for row in o['data'].split(';'):
        f = row.split(',')
        if len(f) < 7 or len(f[0]) != 8:
            continue
        d = f[0]
        day = '%s-%s-%s' % (d[:4], d[4:6], d[6:8])
        # 盘中那一行的成交额是空的（同花顺只给了现价），跳过而不是抛错 ——
        # 绿色版会在任意时刻触发抓取，不能假定「一定是收盘后」。
        v = f[6].strip()
        if not v:
            continue
        try:
            out[day] = float(v)          # 成交额（元）
        except ValueError:
            continue
    return out, o.get('name')


def main():
    sh_raw = fetch('zs_1A0001', os.path.join(HERE, '_ths_sh.js'))
    sz_raw = fetch('hs_399106', os.path.join(HERE, '_ths_sz.js'))
    sh, n1 = parse(sh_raw)
    sz, n2 = parse(sz_raw)
    days = sorted(set(sh) & set(sz))
    if len(days) < 60:
        raise RuntimeError('rows too few: %d' % len(days))

    rows = []
    for d in days:
        a = round(sh[d] / 1e8, 1)       # 元 -> 亿元
        b = round(sz[d] / 1e8, 1)
        rows.append([d, a, b])

    keep = rows[-130:]
    io.open(OUT, 'w', encoding='utf-8', newline='\n').write(
        json.dumps(keep, ensure_ascii=False, separators=(',', ':')))
    print('src sh=%s sz=%s' % (n1, n2))
    print('days %d (%s .. %s) kept %d -> %s' % (len(rows), rows[0][0], rows[-1][0], len(keep), OUT))
    print('bytes', os.path.getsize(OUT))
    for r in keep[-6:]:
        print('  ', r[0], '沪 %.1f 深 %.1f 总 %.1f' % (r[1], r[2], r[1] + r[2]))


if __name__ == '__main__':
    sys.exit(main())
