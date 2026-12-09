# -*- coding: utf-8 -*-
"""中金所股指期权 PCR（Put/Call Ratio）日档 → Upstash `pcr:hist`。

口径：中金所三个股指期权品种 IO（沪深300）、HO（上证50）、MO（中证1000）的全部挂牌合约。
  成交量 PCR = Σ沽成交量 ÷ Σ购成交量
  持仓量 PCR = Σ沽持仓量 ÷ Σ购持仓量
行格式：[日期, 成交量PCR, 持仓量PCR, 购成交量, 沽成交量, 购持仓, 沽持仓]

数据源：中金所官网每日日行情 CSV（每个交易日一个文件，含全部合约的成交量与持仓量）。
选它而不是东财 ETF 期权的原因：① 每天一个文件就能拿到全量，历史可一次补齐；
② 与「升贴水」那四个股指期货同属中金所，口径配套；③ 东财 push2 的期权列表无 CORS、
且实测会封 IP，拿不到就断了。

用法：
  python tools/gen_pcr_hist.py --dry            只抓最近一天打印，不写云端
  python tools/gen_pcr_hist.py                  抓最近交易日并合并写入云端
  python tools/gen_pcr_hist.py --back 250       回补最近 250 个自然日的日档
"""
import datetime, io, json, os, re, sys, time, urllib.parse, urllib.request

KEY = 'pcr:hist'
BASE = 'http://www.cffex.com.cn/sj/hqsj/rtj/%s/%s/%s_1.csv'
HDR = {'User-Agent': 'Mozilla/5.0', 'Referer': 'http://www.cffex.com.cn/'}
SRC = os.path.join(os.path.dirname(__file__), '..', 'index.html')


def http(u, timeout=25):
    req = urllib.request.Request(u, headers=HDR)
    return urllib.request.urlopen(req, timeout=timeout).read()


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


def day_url(d):
    y, m, dd = d.split('-')
    return BASE % (y + m, dd, y + m + dd)


def parse(txt):
    """返回 (call_vol, put_vol, call_oi, put_oi, n)；不是有效文件返回 None"""
    cv = pv = co = po = 0.0
    n = 0
    for line in txt.splitlines()[1:]:
        p = line.split(',')
        if len(p) < 8:
            continue
        code = p[0].strip()
        if not re.match(r'^(IO|HO|MO)\d{3,4}', code):
            continue
        try:
            v = float(p[4]) if p[4] not in ('', 'null') else 0.0
            oi = float(p[6]) if p[6] not in ('', 'null') else 0.0
        except ValueError:
            continue
        if '-C-' in code:
            cv += v; co += oi
        elif '-P-' in code:
            pv += v; po += oi
        else:
            continue
        n += 1
    if n < 20 or cv <= 0 or co <= 0:
        return None
    return cv, pv, co, po, n


def fetch_day(d):
    try:
        raw = http(day_url(d), timeout=30)
    except Exception:
        return None
    for enc in ('utf-8', 'gbk'):
        try:
            txt = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        return None
    if '合约代码' not in txt[:200]:
        return None
    return parse(txt)


def main():
    dry = '--dry' in sys.argv
    back = 0
    if '--back' in sys.argv:
        back = int(sys.argv[sys.argv.index('--back') + 1])

    days = []
    if back > 0:
        t = datetime.date.today()
        cand = []
        for i in range(back):
            d = t - datetime.timedelta(days=i)
            if d.weekday() < 5:
                cand.append(d.strftime('%Y-%m-%d'))
        cand.reverse()
    else:
        cand = []
        t = datetime.date.today()
        for i in range(8):
            d = t - datetime.timedelta(days=i)
            if d.weekday() < 5:
                cand.append(d.strftime('%Y-%m-%d'))
        cand.reverse()

    got = {}
    for d in cand:
        r = fetch_day(d)
        if not r:
            continue
        cv, pv, co, po, n = r
        got[d] = [d, round(pv / cv, 4), round(po / co, 4),
                  int(cv), int(pv), int(co), int(po)]
        print('%s 购%.0f/沽%.0f 量PCR=%.4f 持仓PCR=%.4f (%d 个合约)'
              % (d, cv, pv, pv / cv, po / co, n), flush=True)
        time.sleep(0.25)

    if not got:
        print(json.dumps({'ok': False, 'err': 'no data fetched'}, ensure_ascii=False))
        return
    if dry:
        print(json.dumps({'dry': True, 'days': len(got),
                          'last': got[max(got)]}, ensure_ascii=False))
        return

    url, tok = cred()
    cur = kv_get(url, tok) or {'v': 1, 'days': []}
    mix = {}
    for row in (cur.get('days') or []):
        if row and row[0]:
            mix[row[0]] = row
    for k, v in got.items():
        mix[k] = v                      # 同一天以本次抓到的为准
    rows = [mix[k] for k in sorted(mix)][-750:]
    out = {'v': 1, 'ts': int(time.time() * 1000),
           'day': rows[-1][0] if rows else None, 'days': rows}
    kv_set(url, tok, out)
    back2 = kv_get(url, tok) or {}
    bd = back2.get('days') or []
    print(json.dumps({'ok': True, 'fetched': len(got), 'cloud_days': len(bd),
                      'first': bd[0][0] if bd else None,
                      'last': bd[-1] if bd else None}, ensure_ascii=False))


if __name__ == '__main__':
    main()
