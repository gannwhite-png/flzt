# -*- coding: utf-8 -*-
"""中央汇金 + 中国证券金融 季度持仓 → Upstash `macro:stable`（中变量「稳定资金」档）。

为什么走云端而不是页面直连：
  ① 这是**季度**数据，一年只变 4 次，页面每次开都要打东财的 F10 接口不值当；
  ② 抓一次要翻 48 个报告期（每期还要翻页，合计 100+ 次请求），页面做这个会明显拖慢首屏；
  ③ 与「云端归档、页面只读」的既定口径一致。

数据源（都是东财 datacenter，`ACAO: *`，但按上面理由仍走云端）：
  · `RPT_F10_EH_FREEHOLDERS`     十大流通股东明细 —— 按股东名 + END_DATE 反查全市场，
                                 **必须翻页**：单页上限 500 行，历史高峰（2015Q3 救市后
                                 汇金投资 1146 只 + 证金 785 只）一期 1931 行要 4 页；
                                 pageSize 撞 500 不代表抓全 —— 这是本脚本最容易踩的坑。
  · `RPT_FREEHOLDERS_BASIC_INFONEW` 东财已聚合好的「股东持股汇总」—— 但**只返回最新一期**，
                                 用来给当期做**自校验**（官方只数/市值必须是脚本自己算出的一致值）
  · `RPT_FREEHOLDERS_HD_REPORTDATE` 报告期字典（含「2026三季报」这类名称）

口径（务必按这个说，别自己发明）：
  · 覆盖三个主体：中央汇金投资有限责任公司（持四大行等 7-8 只，体量最大）、
    中央汇金资产管理有限责任公司（2015 救市主体，持股只数多但市值小）、
    中国证券金融股份有限公司（证金，2015 救市主体）。
  · 数据来源是**十大流通股东**（东财 `HOLDER_SOURCE` 字段自己写着），所以
    **持股比例低到掉出前十大流通股东的票不会被统计到** —— 这是该口径的固有局限，
    历史上「只数」会因此假性减少（例如汇金资管 2026Q1 145 只 → 2026Q2 17 只，
    抽样 20 只逐只核过单股 F10，确实已不在名单里，不是抓漏）。
  · 市值用东财的 `HOLDER_MARKET_CAP`，**含 H 股**（汇金投资持工行 A+H，官方口径
    2026Q3 为 50478.73 亿；只算 A 股是 34678.64 亿）。页面口径统一用含 H 股的合计，
    另外单独给 A 股部分，避免和「全A 市值」混算。
  · 单位：亿元（东财原值 ÷ 1e8）。

payload：
  {v:1, ts, day:'2026-09-30', name:'2026三季报', due:'2026-10-31', ready:1,
   upd:'2026-10-31',            # 当期记录里最大的 UPDATE_DATE
   cur:{d,name,h:{cap,n},a:{cap,n},c:{cap,n},t:{cap,n},acap, chg:{add,up,down,flat}},
   hist:[{d,n,h,a,c,t,hn,an,cn}, ...]}   # 48 期（2014Q4 起），升序；h/a/c/t 亿元，hn/an/cn 只数

  h = 汇金投资，a = 汇金资管，c = 证金，t = 三家合计；acap = 三家的 A 股部分合计

用法：
  python tools/gen_macro_stable.py --dry            # 只抓不写，打印口径与自校验
  python tools/gen_macro_stable.py                  # 窗口期外自动空跑（GHA 省额度）
  python tools/gen_macro_stable.py --force          # 无视窗口期，强制抓一次
  python tools/gen_macro_stable.py --strict         # 失败即非 0 退出
"""
import io
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import datetime as dt

KEY = 'macro:stable'
BASE = 'https://datacenter-web.eastmoney.com/api/data/v1/get'
RN_HOLD = 'RPT_F10_EH_FREEHOLDERS'
RN_SUM = 'RPT_FREEHOLDERS_BASIC_INFONEW'
RN_DATE = 'RPT_FREEHOLDERS_HD_REPORTDATE'
HDR = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                     'AppleWebKit/537.36 Chrome/120 Safari/537.36',
       'Referer': 'https://data.eastmoney.com/gdfx/'}
SRC = os.path.join(os.path.dirname(__file__), '..', 'index.html')

HUI_INV = '中央汇金投资有限责任公司'
HUI_ASSET = '中央汇金资产管理有限责任公司'
CSF = '中国证券金融股份有限公司'
NAMES = [HUI_INV, HUI_ASSET, CSF]
KEEP = 48                 # 保留最近 48 个报告期（12 年，回到 2014Q4：覆盖 2015 救市前后）
STD_MD = ('03-31', '06-30', '09-30', '12-31')


# ---------------- 基础 ----------------
def http_json(params, timeout=30):
    qs = urllib.parse.urlencode(params, encoding='utf-8')
    req = urllib.request.Request(BASE + '?' + qs, headers=HDR)
    raw = urllib.request.urlopen(req, timeout=timeout).read().decode('utf-8', 'replace')
    j = json.loads(raw)
    if not j.get('success'):
        raise RuntimeError('%s: %s' % (params.get('reportName'), j.get('message')))
    return ((j.get('result') or {}).get('data')) or []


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
    return json.loads(res) if isinstance(res, str) else res


def kv_set(url, tok, payload, key=KEY):
    u = url + '/set/' + urllib.parse.quote(key, safe='')
    body = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    r = urllib.request.Request(u, data=body, method='POST',
                               headers={'Authorization': 'Bearer ' + tok,
                                        'Content-Type': 'text/plain'})
    return urllib.request.urlopen(r, timeout=25).read().decode('utf-8')


def yi(v, n=2):
    """元 → 亿元，保留 n 位（不用内置 round 的 banker's 舍入）"""
    try:
        x = float(v) / 1e8
    except (TypeError, ValueError):
        return None
    p = 10 ** n
    return (int(x * p + (0.5 if x >= 0 else -0.5))) / p


def r2(v, n=2):
    """已是亿元的量做四舍五入（同样避开 banker's 舍入）"""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    p = 10 ** n
    return (int(x * p + (0.5 if x >= 0 else -0.5))) / p


# ---------------- 报告期 ----------------
def due_of(d):
    """END_DATE → 法定披露截止日"""
    y, md = int(d[:4]), d[5:10]
    if md == '12-31':
        return '%d-04-30' % (y + 1)
    if md == '03-31':
        return '%d-04-30' % y
    if md == '06-30':
        return '%d-08-31' % y
    return '%d-10-31' % y          # 09-30


def periods():
    rows = http_json({'reportName': RN_DATE, 'columns': 'REPORT_DATE_NAME,END_DATE',
                      'pageNumber': 1, 'pageSize': 200,
                      'sortColumns': 'END_DATE', 'sortTypes': -1})
    out = []
    for x in rows:
        d = str(x.get('END_DATE') or '')[:10]
        if d[5:10] in STD_MD and len(d) == 10:
            out.append((d, str(x.get('REPORT_DATE_NAME') or '')))
    out.sort()
    return out[-KEEP:]


# ---------------- 抓取与聚合 ----------------
def fetch_period(d, max_page=10):
    """一个报告期的三家明细 → 聚合。

    **必须翻页**：东财单页上限 500 行。2015–2021 年汇金资管/证金持股上千只，
    一期原始行数可达 1900+（2015Q3 = 1931 行 / 4 页）。只看第 1 页会把市值和只数
    双双低估 —— 这正是「只数曲线」早年看起来平、近年突然掉的原因之一。
    翻页用 (证券代码, 股东名) 去重：排序字段是市值降序，跨页可能有并列导致重复。
    """
    flt = '(HOLDER_NAME in ("%s"))(END_DATE=\'%s\')' % ('","'.join(NAMES), d)
    seen = {}
    for p in range(1, max_page + 1):
        rows = http_json({'reportName': RN_HOLD, 'columns': 'ALL', 'filter': flt,
                          'pageNumber': p, 'pageSize': 500,
                          'sortColumns': 'HOLDER_MARKET_CAP', 'sortTypes': -1})
        for x in rows:
            seen.setdefault((x.get('SECURITY_CODE'), x.get('HOLDER_NAME')), x)
        if len(rows) < 500:                  # 不足一页 = 取完
            break
        time.sleep(0.2)
    g = {}
    upd = ''
    for x in seen.values():
        nm = x.get('HOLDER_NAME')
        if nm not in NAMES:
            continue
        cap = x.get('HOLDER_MARKET_CAP') or 0
        rec = g.setdefault(nm, {'cap': 0.0, 'n': 0, 'acap': 0.0, 'an': 0})
        rec['cap'] += cap
        rec['n'] += 1
        if x.get('SHARES_TYPE') == 'A股':
            rec['acap'] += cap
            rec['an'] += 1
        u = str(x.get('UPDATE_DATE') or '')[:10]
        if u > upd:
            upd = u
    return g, upd


def official(d):
    """东财官方聚合行（只给最新期），用于自校验"""
    flt = '(HOLDER_NAME in ("%s"))(END_DATE=\'%s\')' % ('","'.join(NAMES), d)
    rows = http_json({'reportName': RN_SUM, 'columns': 'ALL', 'filter': flt,
                      'pageNumber': 1, 'pageSize': 50,
                      'sortColumns': 'HOLDER_MARKET_CAP', 'sortTypes': -1})
    out = {}
    for x in rows:
        out[x.get('HOLDER_NAME')] = {
            'n': x.get('HOLDER_NUM'), 'cap': yi(x.get('HOLDER_MARKET_CAP')),
            'add': x.get('HOLDADD_NUM'), 'up': x.get('HOLDUP_NUM'),
            'down': x.get('HOLDDOWN_NUM'), 'flat': x.get('HOLDUNCHANGED_NUM')}
    return out


def fail(msg, strict):
    print(json.dumps({'ok': False, 'err': msg}, ensure_ascii=False))
    if strict:
        sys.exit(1)


def in_window(now):
    """年报/一季报 1-4 月、中报 7-8 月、三季报 10 月；其余月份数据不会动"""
    return (1 <= now.month <= 4) or now.month in (7, 8) or now.month == 10


def main():
    dry = '--dry' in sys.argv
    strict = '--strict' in sys.argv
    force = '--force' in sys.argv
    today = dt.date.today()

    if not dry and not force and not in_window(today):
        print(json.dumps({'ok': True, 'skip': 'not in disclosure window',
                          'month': today.month, 'note': 'window: Jan-Apr / Jul-Aug / Oct'}, ensure_ascii=False))
        return

    try:
        plist = periods()
    except Exception as e:
        fail('periods failed: %s' % e, strict)
        return
    if len(plist) < 2:
        fail('报告期不足 2 期', strict)
        return

    hist = []
    upd_all = ''
    for i, (d, nm) in enumerate(plist):
        try:
            g, upd = fetch_period(d)
        except Exception as e:
            print('  ! %s 抓取失败，跳过：%s' % (d, e), flush=True)
            continue
        if not g:
            continue
        rec = {'d': d, 'n': nm,
               'h': yi(g.get(HUI_INV, {}).get('cap', 0)),
               'a': yi(g.get(HUI_ASSET, {}).get('cap', 0)),
               'c': yi(g.get(CSF, {}).get('cap', 0)),
               'hn': g.get(HUI_INV, {}).get('n', 0),
               'an': g.get(HUI_ASSET, {}).get('n', 0),
               'cn': g.get(CSF, {}).get('n', 0)}
        # 注意：h/a/c 已经是亿元，这里只能直接相加，不能再走 yi()（会再除一次 1e8 → 0.0）
        rec['t'] = r2((rec['h'] or 0) + (rec['a'] or 0) + (rec['c'] or 0))
        rec['at'] = yi((g.get(HUI_INV, {}).get('acap', 0) or 0)
                       + (g.get(HUI_ASSET, {}).get('acap', 0) or 0)
                       + (g.get(CSF, {}).get('acap', 0) or 0))
        hist.append(rec)
        if upd > upd_all:
            upd_all = upd
        if i + 1 < len(plist):
            time.sleep(0.25)                     # 东财限流礼貌间隔

    if not hist:
        fail('一期都没抓到', strict)
        return
    hist.sort(key=lambda r: r['d'])
    cur = hist[-1]
    due = due_of(cur['d'])
    ready = 1 if today.isoformat() >= due else 0

    # 自校验：与东财官方聚合对一次（官方只给最新期）
    chk = {}
    try:
        off = official(cur['d'])
        for k, v in off.items():
            got = {'h': cur['h'], 'a': cur['a'], 'c': cur['c']}[
                {HUI_INV: 'h', HUI_ASSET: 'a', CSF: 'c'}[k]]
            diff = None if (v['cap'] is None or got is None) else round(got - v['cap'], 2)
            chk[k] = {'official': v['cap'], 'ours': got, 'diff': diff,
                      'official_n': v['n'],
                      'ours_n': {'h': cur['hn'], 'a': cur['an'], 'c': cur['cn']}[
                          {HUI_INV: 'h', HUI_ASSET: 'a', CSF: 'c'}[k]]}
    except Exception as e:
        print('  ! 官方聚合自校验失败（不影响写入）：%s' % e, flush=True)

    chg = None
    try:
        off2 = official(cur['d'])
        if off2:
            chg = {'add': sum((v.get('add') or 0) for v in off2.values()),
                   'up': sum((v.get('up') or 0) for v in off2.values()),
                   'down': sum((v.get('down') or 0) for v in off2.values()),
                   'flat': sum((v.get('flat') or 0) for v in off2.values())}
    except Exception:
        pass

    acap = yi(sum((r.get('h') or 0) + (r.get('a') or 0) + (r.get('c') or 0) for r in hist[-1:]))

    print('报告期 %d 期：%s → %s（%s）' % (len(hist), hist[0]['d'], cur['d'], cur['n']), flush=True)
    print('当期三家：汇金投资 %s 亿/%d只 · 汇金资管 %s 亿/%d只 · 证金 %s 亿/%d只 · 合计 %s 亿'
          % (cur['h'], cur['hn'], cur['a'], cur['an'], cur['c'], cur['cn'], cur['t']), flush=True)
    print('披露截止 %s · 状态 %s' % (due, '已齐' if ready else '披露中'), flush=True)
    for k, v in chk.items():
        print('  自校验 %s：官方 %s 亿/%s只 vs 脚本 %s 亿/%s只 差 %s'
              % (k, v['official'], v['official_n'], v['ours'], v['ours_n'], v['diff']), flush=True)

    if dry:
        for r in hist[-6:]:
            print('  ' + json.dumps(r, ensure_ascii=False), flush=True)
        return

    payload = {'v': 1, 'ts': int(time.time() * 1000), 'day': cur['d'], 'name': cur['n'],
               'due': due, 'ready': ready, 'upd': upd_all,
               'cur': {'d': cur['d'], 'name': cur['n'],
                       'h': {'cap': cur['h'], 'n': cur['hn']},
                       'a': {'cap': cur['a'], 'n': cur['an']},
                       'c': {'cap': cur['c'], 'n': cur['cn']},
                       't': {'cap': cur['t'], 'n': cur['hn'] + cur['an'] + cur['cn']},
                       'acap': cur.get('at'),
                       'chg': chg},
               'hist': hist}

    url, tok = cred()
    try:
        before = kv_get(url, tok)
    except Exception as e:
        fail('云端读失败，一个字都不写：%s' % e, strict)
        return
    mix = {}
    old = (before or {}).get('hist') or []
    for r in old:
        if r and r.get('d'):
            mix[r['d']] = r
    n_old = len(mix)
    for r in hist:
        mix[r['d']] = r                         # 同报告期会被修订，以新抓的为准
    out_hist = [mix[k] for k in sorted(mix)][-KEEP:]
    payload['hist'] = out_hist

    kv_set(url, tok, payload)
    try:
        back = kv_get(url, tok) or {}
    except Exception:
        back = {}
    bh = back.get('hist') or []
    print(json.dumps({'ok': True, 'cloud_before': n_old, 'cloud_hist': len(bh),
                      'day': back.get('day'), 'name': back.get('name'),
                      'ready': back.get('ready'),
                      'total_yi': (back.get('cur') or {}).get('t', {}).get('cap'),
                      'first': bh[0]['d'] if bh else None,
                      'last': bh[-1]['d'] if bh else None}, ensure_ascii=False))


if __name__ == '__main__':
    main()
