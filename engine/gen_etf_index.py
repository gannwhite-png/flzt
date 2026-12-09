# -*- coding: utf-8 -*-
"""宽基 ETF「加仓指数」：份额缓存 -> 存量位置指标（0-100）。

口径
  池子  沪市跟踪规模指数的 ETF（剔除行业/主题/风格/跨境/债券/黄金）
  份额  TOT_VOL，单位万份，换算成亿份
  W_t   池内份额合计
  指数  (W_t - min) / (max - min) * 100，窗口默认近 5 年

为什么不是「累计净流入」
  份额存量的差 = 净流入，两者只差一个常数；
  min-max 归一化后完全等价。所以图2 本质是「总量处在历史什么位置」，
  不是「这段时间一共流进来多少」。

用法
  python gen_etf_index.py                 # 近 5 年窗口
  python gen_etf_index.py --start 2021-01-04
  python gen_etf_index.py --json out.json
  python gen_etf_index.py --push          # 写云端 etf:index（页面读这个）
"""
import argparse
import io
import json
import os
import re
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, 'etf_share_cache')
SRC = os.path.join(os.path.dirname(HERE), 'index.html')
KEY = 'etf:index'

POOL = {
    # 上证50 / 180 / 综指
    '510050': '上证50', '510710': '上证50',
    '510180': '上证180',
    '510210': '上证综指', '510760': '上证综指',
    # 沪深300
    '510300': '沪深300', '510310': '沪深300', '510330': '沪深300',
    '510360': '沪深300', '515330': '沪深300', '515390': '沪深300',
    # 中证500 / 1000 / 2000 / 800
    '510500': '中证500', '512500': '中证500',
    '512100': '中证1000', '560010': '中证1000',
    '563300': '中证2000',
    '515800': '中证800',
    # 中证A500 / A50
    '563360': '中证A500', '512050': '中证A500', '563800': '中证A500',
    '563220': '中证A500', '560610': '中证A500', '560530': '中证A500',
    '560510': '中证A500', '560050': 'MSCI A50',
    # 科创 / 双创
    '588000': '科创50', '588080': '科创50', '588060': '科创50',
    '588050': '科创50', '588020': '科创50', '589360': '科创50',
    '588940': '科创50', '588090': '科创板',
    '588220': '科创100', '588800': '科创100',
    '588400': '双创50', '588300': '双创50', '588330': '双创50',
    '588380': '创业板50',
}


def load():
    days = sorted(f[:-5] for f in os.listdir(CACHE) if f.endswith('.json'))
    ser = {}
    for d in days:
        data = json.load(open(os.path.join(CACHE, d + '.json'), encoding='utf-8'))
        v = sum(data[c][1] for c in POOL if c in data) / 1e4
        if v > 0:
            ser[d] = v
    return ser


def build(start='2021-01-04'):
    ser = load()
    days = sorted(ser)
    if not days:
        raise SystemExit('etf_share_cache/ 里没有可用样本（0 天），本次跳过。'
                         '先跑 gen_etf_share.py 把份额缓存补起来。')
    seg = [ser[d] for d in days if d >= start] or list(ser.values())
    lo, hi = min(seg), max(seg)
    idx = {d: (ser[d] - lo) / (hi - lo) * 100 if hi > lo else 0.0 for d in days}
    return ser, idx, lo, hi


def cred():
    """云端地址与令牌直接读 index.html 的 SYNC 配置，不在仓库里另存一份。"""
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
    """整表覆盖：本地缓存是完整序列，重建后写回即可。
       唯一的防线是「新序列明显更短」——那说明抓取失败，宁可不写也不要把云端削掉一截。"""
    url, tok = cred()
    old = kv_get(url, tok) or {}
    oldn = len(old.get('days') or [])
    newn = len(out['days'])
    if oldn and newn < oldn * 0.9:
        print('跳过推送：新序列 %d 天 < 云端 %d 天 × 0.9，疑似抓取失败' % (newn, oldn))
        return False
    kv_set(url, tok, out)
    back = kv_get(url, tok) or {}
    print('云端 %s 已写入：%d 天，回读末日 %s = %.2f' %
          (KEY, len(back.get('days') or []), (back.get('days') or ['?'])[-1],
           (back.get('idx') or [0])[-1]))
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--start', default='2021-01-04', help='归一化窗口起点')
    ap.add_argument('--json', default='etf_index.json')
    ap.add_argument('--push', action='store_true', help='写云端 etf:index')
    a = ap.parse_args()

    ser, idx, lo, hi = build(a.start)
    days = sorted(ser)
    print('样本 %d 天  %s ~ %s' % (len(days), days[0], days[-1]))
    print('窗口 %s 起  min=%.0f  max=%.0f 亿份' % (a.start, lo, hi))
    print('末值份额 %.0f 亿份  加仓指数 %.2f' % (ser[days[-1]], idx[days[-1]]))
    if '2026-04-28' in idx:
        print('锚点 2026-04-28 = %.2f（原图 42.88）' % idx['2026-04-28'])

    out = {'v': 1, 'start': a.start, 'min': round(lo, 2), 'max': round(hi, 2),
           'days': days,
           'share': [round(ser[d], 1) for d in days],
           'idx': [round(idx[d], 2) for d in days]}
    dst = os.path.join(HERE, a.json)
    json.dump(out, open(dst, 'w', encoding='utf-8'), ensure_ascii=False)
    print('-> ' + dst)
    if a.push:
        push(out)


if __name__ == '__main__':
    main()
