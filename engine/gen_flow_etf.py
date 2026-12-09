# -*- coding: utf-8 -*-
"""三大宽基指数「每日资金流向」：ETF 净申赎口径。

口径
  篮子  上证50 / 沪深300 / 中证1000 对应的沪市宽基 ETF（逐只列在 BASKET）
  份额  上交所 TOT_VOL（万份），来自 tools/etf_share_cache（gen_etf_share.py 逐日缓存）
  价格  新浪日 K 收盘价（ETF 二级市场价格，宽基折溢价很小，近似净值）
  净申赎 = Σ(份额_t − 份额_{t−1}) × 10000 × 价格_t，单位亿元
  规模   = Σ 份额_t × 10000 × 价格_t，单位亿元

为什么这是「聪明资金」
  ETF 一级市场的申购赎回是真金白银换份额，不含二级市场倒手；
  保险 / 养老金 / FOF / 国家队借道宽基 ETF 建仓，都会在这里留下痕迹。

深市缺口
  深交所（159xxx）只给当前快照，日期参数全部无效，只能从首次运行起前向积累。
  本脚本每天抓一次快照存 tools/sz_share_cache/，有几天就叠几天。

用法
  python gen_flow_etf.py                 # 算近 750 个交易日，只打印
  python gen_flow_etf.py --days 250
  python gen_flow_etf.py --push          # 写云端 flow:etf（页面读这个）
  python gen_flow_etf.py --snap-sz       # 顺带抓深市快照（建议和 --push 一起跑）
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
SH_CACHE = os.path.join(HERE, 'etf_share_cache')
SZ_CACHE = os.path.join(HERE, 'sz_share_cache')
SRC = os.path.join(os.path.dirname(HERE), 'index.html')
KEY = 'flow:etf'

# 只收纯宽基，剔除红利 / 基本面 / 行业 / 主题 / 跨境
BASKET = {
    '50': ['510050', '510100', '510190', '510600', '510680', '510710', '510800', '510850'],
    '300': ['510300', '510310', '510320', '510330', '510350', '510360', '510370',
            '510380', '510390', '515130', '515310', '515330', '515350', '515360',
            '515380', '515390', '515660'],
    '1000': ['512100', '560010'],
}
# 深市（159xxx）只能前向积累，代码 -> 指数
SZ_BASKET = {'159919': '300', '159925': '300', '159845': '1000', '159629': '1000'}

HDR = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
       "Referer": "https://finance.sina.com.cn/"}
# 深交所有 Referer 白名单，403 就是 Referer 不对
HDR_SZ = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
          "Referer": "http://www.szse.cn/", "Accept": "*/*"}
KL = ("https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20k=/CN_MarketDataService.getKLineData"
      "?symbol={}&scale=240&ma=no&datalen={}")


def get(url, enc='utf-8', timeout=25, retries=3, hdr=None):
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=hdr or HDR)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode(enc, 'replace')
        except Exception as e:
            last = e
            time.sleep(0.6 * (i + 1))
    raise last


def fetch_px(code, n=820):
    """新浪日 K 收盘价，返回 {YYYY-MM-DD: close}。失败返回空表。"""
    pre = 'sz' if code[:2] in ('15', '16', '18') else 'sh'
    try:
        txt = get(KL.format(pre + code, n))
        i, j = txt.find('(['), txt.rfind('])')
        if i < 0 or j < 0:
            return {}
        k = json.loads(txt[i + 1:j + 1])
        return {str(b['day'])[:10]: float(b['close']) for b in k if b.get('close')}
    except Exception:
        return {}


def load_sh():
    """沪市份额：{day: {code: 万份}}"""
    out = {}
    for f in os.listdir(SH_CACHE):
        if not f.endswith('.json'):
            continue
        d = f[:-5]
        try:
            raw = json.load(open(os.path.join(SH_CACHE, f), encoding='utf-8'))
        except Exception:
            continue
        out[d] = {c: v[1] for c, v in raw.items() if isinstance(v, list) and len(v) > 1}
    return out


def load_sz():
    """深市份额快照：{day: {code: 万份}}（没有就是空表）"""
    out = {}
    if not os.path.isdir(SZ_CACHE):
        return out
    for f in os.listdir(SZ_CACHE):
        if not f.endswith('.json'):
            continue
        d = f[:-5]
        try:
            raw = json.load(open(os.path.join(SZ_CACHE, f), encoding='utf-8'))
        except Exception:
            continue
        out[d] = {c: v[1] for c, v in raw.items() if isinstance(v, list) and len(v) > 1}
    return out


def snap_sz():
    """抓深交所 ETF 快照，存 sz_share_cache/<交易日>.json。
       深交所只给当前快照（txtQueryDate / REPORTDate / REPORTDATE 实测全部无效），
       所以日期取接口返回的 metadata.subname，不用本机日期。"""
    os.makedirs(SZ_CACHE, exist_ok=True)
    got = {}
    day = None
    for code in SZ_BASKET:
        u = ("http://www.szse.cn/api/report/ShowReport/data?SHOWTYPE=JSON&CATALOGID=1945"
             "&TABKEY=tab1&PAGENO=1&txtQueryKeyAndJC=%s&random=%.4f" % (code, time.time()))
        try:
            j = json.loads(get(u, hdr=HDR_SZ))
            day = day or (j[0].get('metadata') or {}).get('subname')
            row = (j[0].get('data') or [None])[0]
            if not row:
                continue
            vol = float(str(row.get('dqgm') or '').replace(',', '') or 0)
            nm = re.sub(r'<[^>]+>', '', str(row.get('kzjcurl') or '')).strip() or code
            if vol > 0:
                got[code] = [nm, round(vol, 2), SZ_BASKET[code]]
        except Exception as e:
            print('  深市 %s 失败：%s' % (code, e))
        time.sleep(0.5)
    if not got or not day:
        return False
    dst = os.path.join(SZ_CACHE, day + '.json')
    if os.path.exists(dst):
        print('  深市快照 %s 已存在，跳过' % day)
        return False
    json.dump(got, open(dst, 'w', encoding='utf-8'), ensure_ascii=False)
    print('  深市快照 %s：%d 只' % (day, len(got)))
    return True


def build(days=750):
    sh = load_sh()
    sz = load_sz()
    allday = sorted(set(sh) | set(sz))
    if not allday:
        raise SystemExit('没有份额缓存，先跑 gen_etf_share.py')

    codes = [c for v in BASKET.values() for c in v] + list(SZ_BASKET)
    px = {}
    for c in codes:
        p = fetch_px(c)
        if p:
            px[c] = p
        time.sleep(0.12)
    miss = [c for c in codes if c not in px]
    if miss:
        print('  无价格、已跳过：%s' % ','.join(miss))

    # 每只 ETF 的份额序列
    def vol_at(day, code):
        v = sh.get(day, {}).get(code)
        if v is None:
            v = sz.get(day, {}).get(code)
        return v

    # 上一交易日（用全市场交易日历，而不是该 ETF 自己的日子）
    cal = allday

    rows = []
    for k in range(1, len(cal)):
        d0, d1 = cal[k - 1], cal[k]
        amt = {'50': 0.0, '300': 0.0, '1000': 0.0}
        size = {'50': 0.0, '300': 0.0, '1000': 0.0}
        used = {'50': 0, '300': 0, '1000': 0}
        for grp, lst in BASKET.items():
            for c in lst:
                a, b = vol_at(d0, c), vol_at(d1, c)
                p = px.get(c, {}).get(d1) or px.get(c, {}).get(d0)
                if a is None or b is None or not p:
                    continue          # 新上市 / 退市 / 停牌：不制造假申赎
                amt[grp] += (b - a) * p / 1e4
                size[grp] += b * p / 1e4
                used[grp] += 1
        for c, grp in SZ_BASKET.items():
            a, b = sz.get(d0, {}).get(c), sz.get(d1, {}).get(c)
            p = px.get(c, {}).get(d1) or px.get(c, {}).get(d0)
            if a is None or b is None or not p:
                continue
            amt[grp] += (b - a) * p / 1e4
            size[grp] += b * p / 1e4
            used[grp] += 1
        if not any(size.values()):
            continue
        rows.append([d1,
                     [round(amt['50'], 2), round(amt['300'], 2), round(amt['1000'], 2)],
                     [round(size['50'], 1), round(size['300'], 1), round(size['1000'], 1)],
                     [used['50'], used['300'], used['1000']]])

    rows = rows[-days:]
    return rows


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


def push(out):
    url, tok = cred()
    old = kv_get(url, tok) or {}
    oldn = len(old.get('days') or [])
    newn = len(out['days'])
    if oldn and newn < oldn * 0.9:
        print('跳过推送：新序列 %d 天 < 云端 %d 天 × 0.9，疑似抓取失败' % (newn, oldn))
        return False
    kv_set(url, tok, out)
    back = kv_get(url, tok) or {}
    print('云端 %s 已写入：%d 天，末日 %s' % (KEY, len(back.get('days') or []),
                                          (back.get('days') or ['?'])[-1]))
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--days', type=int, default=750)
    ap.add_argument('--json', default='flow_etf.json')
    ap.add_argument('--snap-sz', action='store_true', help='顺带抓深市当日快照')
    ap.add_argument('--push', action='store_true', help='写云端 flow:etf')
    a = ap.parse_args()

    if a.snap_sz:
        snap_sz()

    rows = build(a.days)
    if not rows:
        raise SystemExit('算不出任何一行')
    print('样本 %d 天  %s ~ %s' % (len(rows), rows[0][0], rows[-1][0]))
    print('末日 净申赎 50=%+.1f 300=%+.1f 1000=%+.1f 亿' % tuple(rows[-1][1]))
    print('末日 规模   50=%.0f 300=%.0f 1000=%.0f 亿' % tuple(rows[-1][2]))
    print('末日 只数   %s' % (rows[-1][3],))
    for w in (5, 20, 60):
        if len(rows) >= w:
            s = [round(sum(r[1][k] for r in rows[-w:]), 1) for k in range(3)]
            print('近 %2d 日累计 50=%+.1f 300=%+.1f 1000=%+.1f 亿' % (w, s[0], s[1], s[2]))

    out = {'v': 1,
           'days': [r[0] for r in rows],
           'amt': [r[1] for r in rows],
           'size': [r[2] for r in rows],
           'cnt': rows[-1][3]}
    dst = os.path.join(HERE, a.json)
    json.dump(out, open(dst, 'w', encoding='utf-8'), ensure_ascii=False)
    print('-> ' + dst)
    if a.push:
        push(out)


if __name__ == '__main__':
    main()
