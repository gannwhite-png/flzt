# -*- coding: utf-8 -*-
"""全国房产（70 个大中城市）价格走势 → Upstash `macro:house`（V2.41 慢变量「房产」档）。

数据源（实测）：
  · 东方财富 datacenter `RPT_ECONOMY_HOUSE_PRICE` —— 国家统计局「70 个大中城市
    住宅销售价格指数」的完整镜像。70 城 × 190 个月（2011-01 → 最新月）= 13,300 行，
    分页 500/页共 27 页，四个关键字段全部非空：
      FIRST_COMHOUSE_SEQUENTIAL  新建商品住宅 环比（上月=100）
      FIRST_COMHOUSE_SAME        新建商品住宅 同比（上年同月=100）
      SECOND_HOUSE_SEQUENTIAL    二手住宅 环比
      SECOND_HOUSE_SAME          二手住宅 同比
    （FIRST_HOUSE_* 老口径 2016 后停更，不用。）
  · data.stats.gov.cn easyquery 在本机 403（WAF UrlACL），且要 cookie/反爬，
    所以统一走东财镜像；东财字段与统计局口径一致，不做二次换算。

为什么不给「元/㎡」：70 城官方只发布**指数**（环比/同比），从不发布均价；
  把某一时点的全国均价乘以指数 = 用 70 城结构变化去缩放另一个口径的绝对价，
  属于自造数。本档因此只出现指数（2011-01 = 100），页面口径里写明。

合成口径（页面必须照抄）：
  · 全国指数 = 70 城**环比的中位数**逐月连乘，基期 2011-01 = 100。
    取中位数而不是均值：个别城市（如三亚、深圳）单月 ±5% 会把均值带偏，
    中位数才代表「典型城市」。新房、二手各自独立合成，两条线不混。
  · 广度 = 当月环比 >100 / ==100 / <100 的城市数（=上涨/持平/下跌），
    分母恒为 70（统计局 2011 起固定 70 城名单，无进出）。
  · 同比取 70 城中位数，仅作读数格副行。

输出（月度，190 点，payload 约 20KB）：
  {v:1, ts, day:'YYYY-MM', n, d:['2011-01',...],
   f:[指数...], s:[指数...],          # 新房 / 二手 定基指数
   up:[..], fl:[..], dn:[..],         # 当月 70 城 环上涨/持平/下跌 家数
   fy:[..], sy:[..],                  # 新房 / 二手 同比中位数（上年同月=100）
   src:'eastmoney/RPT_ECONOMY_HOUSE_PRICE'}

用法：
  python tools/gen_macro_house.py --dry
  python tools/gen_macro_house.py
  python tools/gen_macro_house.py --strict
"""
import io
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

KEY = 'macro:house'
API = 'https://datacenter-web.eastmoney.com/api/data/v1/get'
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/120.0 Safari/537.36')
HDR = {'User-Agent': UA, 'Accept': '*/*'}
SRC = os.path.join(os.path.dirname(__file__), '..', 'index.html')

PAGE = 500
MAXP = 30
MIN_MONTHS = 150          # 少于 150 个月视为抓残 → 不写
MIN_CITY = 70             # 单月城市数必须满 70
BASE = '2011-01'          # 基期 = 100


def http(u, timeout=40, hdr=None):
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
    j = json.loads(urllib.request.urlopen(r, timeout=25).read().decode('utf-8'))
    res = j.get('result')
    if res is None or res == '':
        return None
    return json.loads(res) if isinstance(res, str) else res


def kv_set(url, tok, payload, key=KEY):
    u = url + '/set/' + urllib.parse.quote(key, safe='')
    body = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    r = urllib.request.Request(u, data=body, method='POST',
                               headers={'Authorization': 'Bearer ' + tok,
                                        'Content-Type': 'text/plain'})
    return urllib.request.urlopen(r, timeout=45).read().decode('utf-8')


def fetch_all():
    rows = []
    pages = None
    for p in range(1, MAXP + 1):
        u = (API + '?reportName=RPT_ECONOMY_HOUSE_PRICE&columns=ALL'
             '&pageNumber=%d&pageSize=%d&sortColumns=REPORT_DATE&sortTypes=-1'
             '&source=WEB&client=WEB' % (p, PAGE))
        last = None
        for k in range(3):
            try:
                o = json.loads(http(u, 30).decode('utf-8'))
                res = o.get('result') or {}
                data = res.get('data') or []
                if not data:
                    raise ValueError('empty page %d' % p)
                rows.extend(data)
                if pages is None:
                    pages = int(res.get('pages') or 0)
                last = None
                break
            except Exception as e:      # noqa: BLE001
                last = e
                time.sleep(0.8 * (k + 1))
        if last is not None:
            raise SystemExit('第 %d 页连续 3 次失败：%s' % (p, last))
        if pages and p >= pages:
            break
        time.sleep(0.12)
    print('抓取 %d 行（%s 页）' % (len(rows), pages), flush=True)
    return rows


def med(xs):
    xs = sorted(xs)
    n = len(xs)
    if not n:
        return None
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2.0


def build(rows):
    """按月聚合 → 定基指数 + 广度 + 同比中位数。"""
    by = {}
    for r in rows:
        m = (r.get('REPORT_DATE') or '')[:7]
        c = r.get('CITY')
        fs = r.get('FIRST_COMHOUSE_SEQUENTIAL')
        ss = r.get('SECOND_HOUSE_SEQUENTIAL')
        if not m or not c or fs is None or ss is None:
            continue
        by.setdefault(m, {})[c] = (float(fs), float(ss),
                                   r.get('FIRST_COMHOUSE_SAME'),
                                   r.get('SECOND_HOUSE_SAME'))

    months = sorted(by.keys())
    # 单月必须满 70 城，否则该月剔除（不插值）
    good = [m for m in months if len(by[m]) >= MIN_CITY]
    dropped = [m for m in months if len(by[m]) < MIN_CITY]
    if dropped:
        print('剔除城市数不足的月：%s' % ','.join(dropped), flush=True)

    f, s, up, fl, dn, fy, sy = [], [], [], [], [], [], []
    fi = si = 100.0
    for i, m in enumerate(good):
        cells = list(by[m].values())
        q_med = med([c[0] for c in cells])
        sq_med = med([c[1] for c in cells])
        if i == 0:
            fi = si = 100.0                     # 首月定为基期
        else:
            fi = fi * q_med / 100.0             # 环比中位数连乘
            si = si * sq_med / 100.0
        f.append(round(fi, 2))
        s.append(round(si, 2))
        ups = sum(1 for c in cells if c[0] > 100)
        fls = sum(1 for c in cells if abs(c[0] - 100) < 1e-9)
        dns = len(cells) - ups - fls
        up.append(ups)
        fl.append(fls)
        dn.append(dns)
        fy.append(round(med([float(c[2]) for c in cells if c[2] is not None]) or 0, 2) or None)
        sy.append(round(med([float(c[3]) for c in cells if c[3] is not None]) or 0, 2) or None)
    return good, f, s, up, fl, dn, fy, sy


def main():
    dry = '--dry' in sys.argv
    strict = '--strict' in sys.argv
    rows = fetch_all()
    d, f, s, up, fl, dn, fy, sy = build(rows)
    if len(d) < MIN_MONTHS:
        msg = '月数不足（%d < %d），拒绝写入' % (len(d), MIN_MONTHS)
        print(json.dumps({'ok': False, 'err': msg}, ensure_ascii=False))
        if strict:
            sys.exit(1)
        return

    chg12 = (f[-1] / f[-13] - 1) * 100 if len(f) >= 13 else None
    print('月份 %d：%s → %s ｜ 新房 %s ｜ 二手 %s ｜ 环比涨/平/跌 %d/%d/%d ｜ 近12月 %s'
          % (len(d), d[0], d[-1], f[-1], s[-1], up[-1], fl[-1], dn[-1],
             ('%.2f%%' % chg12) if chg12 is not None else '—'), flush=True)

    if dry:
        print(json.dumps({'ok': True, 'dry': True, 'months': len(d), 'day': d[-1],
                          'f': f[-1], 's': s[-1],
                          'up': up[-1], 'dn': dn[-1]}, ensure_ascii=False))
        return

    payload = {'v': 1, 'ts': int(time.time() * 1000), 'day': d[-1], 'n': len(d),
               'd': d, 'f': f, 's': s, 'up': up, 'fl': fl, 'dn': dn,
               'fy': fy, 'sy': sy, 'src': 'eastmoney/RPT_ECONOMY_HOUSE_PRICE'}
    raw = len(json.dumps(payload, ensure_ascii=False, separators=(',', ':')))
    print('payload %d 字符' % raw, flush=True)

    try:
        url, tok = cred()
        cur = kv_get(url, tok)
    except Exception as e:      # noqa: BLE001
        print(json.dumps({'ok': False, 'err': 'cloud read failed, abort write: %s' % e},
                         ensure_ascii=False))
        if strict:
            sys.exit(1)
        return

    # 先读后合并：本次月份比云端少（抓残/接口截断）→ 拒写，保留旧值
    if cur and isinstance(cur.get('d'), list) and len(cur['d']) > len(d):
        msg = '云端 %d 月 > 本次 %d 月，拒绝覆盖' % (len(cur['d']), len(d))
        print(json.dumps({'ok': False, 'err': msg}, ensure_ascii=False))
        if strict:
            sys.exit(1)
        return

    kv_set(url, tok, payload)
    back = kv_get(url, tok) or {}
    print(json.dumps({'ok': True, 'months': len(back.get('d') or []),
                      'first': (back.get('d') or [None])[0],
                      'last': (back.get('d') or [None])[-1],
                      'f': (back.get('f') or [None])[-1],
                      's': (back.get('s') or [None])[-1]}, ensure_ascii=False))


if __name__ == '__main__':
    main()
