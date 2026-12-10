# -*- coding: utf-8 -*-
"""ETF 四指数「每日合计」日档 → Upstash `etf:tn:hist`。

为什么要有：页面里的换手率 / 成交额都是「当日累计」，单看一天判断不了今天算热还是算冷。
  页面自己在盘中会写这份日档，但只要那天没人打开页面就会缺一天。这个脚本收盘后补一笔，
  保证「每天都有」；页面那一侧只认「只增不减」，所以谁先写都不会把数值写小。

行格式（与页面完全一致，单位：亿元 / % / 只）：
  {"d":"2026-12-10","at":<ms>,"a":{"50":[成交额, 加权换手率, 只数], "300":[…], "500":[…], "1000":[…]}}

口径：
  成交额 = 该指数下全部在场 ETF 的当日成交额之和（元 → 亿元）
  换手率 = Σ成交额 ÷ Σ流通市值 × 100%（**加权**，不是把各只百分比相加）
  流通市值取快照 f21，缺失用 f20，再缺才用「成交额 ÷ 换手率」反推（限 f8 >= 0.5%，否则误差过大）

名单不写死：直接从 index.html 的 EFL_LIST 里抽，页面改了这里自动跟上。

用法：
  python gen_etf_turn.py --self-test     不联网，跑合并与口径自检
  python gen_etf_turn.py --dry           只抓最近一天打印，不写云端
  python gen_etf_turn.py                 抓快照并合并写入云端
"""
import datetime, io, json, os, re, sys, urllib.parse, urllib.request

KEY = 'etf:tn:hist'
CAP = 400
SRC = os.path.join(os.path.dirname(__file__), '..', 'index.html')
HDR = {'User-Agent': 'Mozilla/5.0', 'Referer': 'https://quote.eastmoney.com/'}
HOSTS = ['push2.eastmoney.com', '1.push2.eastmoney.com', '7.push2.eastmoney.com',
         '48.push2.eastmoney.com', '82.push2.eastmoney.com']
GROUPS = ['50', '300', '500', '1000']


# ---------------- 名单 ----------------
# 仓库里没有 index.html（页面在 EdgeOne 上，不进仓库），所以内置一份；
# 本机跑的时候如果找得到 index.html，就优先从那里解析，避免页面改了名单而这里没跟上。
EMBED = {
    '50': ['510050', '510100', '510950', '510850', '530050', '530000', '510800',
           '510710', '510680', '510190', '510600'],
    '300': ['510300', '510310', '159919', '510330', '515390', '159300', '159925',
            '159673', '159393', '510360', '159330', '563520', '515310', '515380',
            '515330', '510320', '515130', '510350', '561930', '515350', '510390',
            '510370', '510380', '515660', '515360'],
    '500': ['510500', '159922', '512500', '510580', '510510', '561350', '159337',
            '563750', '512510', '510570', '510590', '159500', '159982', '159820',
            '159968', '510530', '515190', '515550', '159935', '510560', '515530',
            '510550'],
    '1000': ['512100', '560010', '159845', '159633', '159629', '560110', '516300'],
}


def codes():
    """返回 [(code, group), …]；先试本地 index.html，没有再退回内置名单"""
    if os.path.exists(SRC):
        s = io.open(SRC, 'r', encoding='utf-8', newline='').read()
        m = re.search(r'const EFL_LIST = \[([\s\S]*?)\]\.map', s)
        if m:
            out = re.findall(r"\['(\d{6})','[^']*','(50|300|500|1000)'\]", m.group(1))
            if len(out) >= 60:
                return out
    out = []
    for g in GROUPS:
        out.extend((c, g) for c in EMBED[g])
    return out


def secid(c):
    return ('1.' if c[0] in '56' else '0.') + c


# ---------------- 云端 ----------------
def cred():
    u = (os.environ.get('UPSTASH_REDIS_REST_URL') or os.environ.get('UPSTASH_URL') or '').strip()
    t = (os.environ.get('UPSTASH_REDIS_REST_TOKEN') or os.environ.get('UPSTASH_TOKEN') or '').strip()
    if u and t:
        return u.rstrip('/'), t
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
    v = j.get('result')
    if not v:
        return None, True          # 键不存在：可以当空表
    try:
        return json.loads(v), True
    except Exception:
        return None, False         # 读到了但解不出来：绝不能写


def kv_set(url, tok, payload):
    u = url + '/set/' + urllib.parse.quote(KEY, safe='')
    body = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    r = urllib.request.Request(u, data=body, method='POST',
                               headers={'Authorization': 'Bearer ' + tok,
                                        'Content-Type': 'text/plain'})
    return urllib.request.urlopen(r, timeout=25).read().decode('utf-8')


# ---------------- 抓取 ----------------
def snap():
    """一次 ulist 请求覆盖全部 65 只；主域失败依次换带编号镜像。"""
    cs = codes()
    ids = ','.join(secid(c) for c, _ in cs)
    last = None
    for h in HOSTS:
        u = ('https://%s/api/qt/ulist.np/get?secids=%s&fields=f2,f6,f8,f12,f14,f20,f21'
             '&fltt=2&invt=2&_=%d' % (h, ids, int(datetime.datetime.now().timestamp() * 1000)))
        try:
            req = urllib.request.Request(u, headers=HDR)
            j = json.loads(urllib.request.urlopen(req, timeout=25).read().decode('utf-8'))
            diff = (j.get('data') or {}).get('diff') or []
            if diff:
                return diff
            last = 'empty(%s)' % h
        except Exception as e:
            last = '%s: %s' % (h, e)
    raise SystemExit('快照取不到（%s）' % last)


def agg(diff):
    """快照 → {组: [成交额亿元, 加权换手率%, 只数]}；任一组为空返回 None"""
    want = dict(codes())
    acc = {g: {'amt': 0.0, 'mc': 0.0, 'n': 0} for g in GROUPS}
    for x in diff:
        code = str(x.get('f12') or '')
        g = want.get(code)
        if not g:
            continue
        amt = x.get('f6')
        amt = float(amt) if amt not in (None, '-', '') else 0.0
        if amt <= 0:
            continue
        f21, f20, f8 = x.get('f21'), x.get('f20'), x.get('f8')
        mc = 0.0
        if f21 not in (None, '-', '') and float(f21) > 0:
            mc = float(f21)
        elif f20 not in (None, '-', '') and float(f20) > 0:
            mc = float(f20)
        elif f8 not in (None, '-', '') and float(f8) >= 0.5:
            mc = amt / (float(f8) / 100.0)      # 反推：f8 只两位小数，开盘早期误差大
        a = acc[g]
        a['amt'] += amt
        a['mc'] += mc
        a['n'] += 1
    out = {}
    for g in GROUPS:
        a = acc[g]
        if not a['n'] or a['amt'] <= 0:
            return None
        turn = round(a['amt'] / a['mc'] * 100.0, 4) if a['mc'] > 0 else None
        out[g] = [round(a['amt'] / 1e8, 4), turn, a['n']]
    return out


# ---------------- 合并 ----------------
def merge(days, row):
    """同一天只增不减；历史行一个字都不动；按日期排序并截断"""
    days = [d for d in (days or []) if isinstance(d, dict) and d.get('d') and d.get('a')]
    hit = None
    for d in days:
        if d['d'] == row['d']:
            hit = d
            break
    if hit is None:
        days.append(row)
    else:
        m = {'d': row['d'], 'at': max(int(hit.get('at') or 0), int(row['at'] or 0)), 'a': {}}
        for k, v in row['a'].items():
            old = hit['a'].get(k)
            # 旧值更大就用旧值：累计成交额盘中只增不减，变小只可能是这一轮缺项
            m['a'][k] = old if (old and old[0] is not None and v[0] is not None and old[0] > v[0]) else v
        for k, v in hit['a'].items():
            m['a'].setdefault(k, v)
        days[days.index(hit)] = m
    days.sort(key=lambda d: d['d'])
    return days[-CAP:]


def today():
    return datetime.datetime.now().strftime('%Y-%m-%d')


# ---------------- 自检 ----------------
def self_test():
    cs = codes()
    per = {}
    for _, g in cs:
        per[g] = per.get(g, 0) + 1
    assert per == {'50': 11, '300': 25, '500': 22, '1000': 7}, per
    print('名单 65 只，分组 %s' % per)

    # 造一份快照：每只 1e8 元、市值 20e8 元 → 组内成交额 = n 亿，换手率 = 5%
    fake = []
    for c, g in cs:
        fake.append({'f12': c, 'f6': 1e8, 'f21': 20e8, 'f20': None, 'f8': 5.0})
    a = agg(fake)
    assert a['50'] == [11.0, 5.0, 11], a['50']
    assert a['1000'] == [7.0, 5.0, 7], a['1000']
    print('口径自检：四组合计与加权换手率正确 %s' % a)

    # 市值缺失走 f20，再缺走反推（f8>=0.5 才允许）
    fake2 = [{'f12': c, 'f6': 1e8, 'f21': None, 'f20': 25e8, 'f8': 4.0} for c, _ in cs]
    b = agg(fake2)
    assert b['300'][1] == 4.0, b['300']
    fake3 = [{'f12': c, 'f6': 1e8, 'f21': None, 'f20': None, 'f8': 1.0} for c, _ in cs]
    c3 = agg(fake3)
    assert c3['500'][1] == 1.0, c3['500']
    fake4 = [{'f12': c, 'f6': 1e8, 'f21': None, 'f20': None, 'f8': 0.2} for c, _ in cs]
    assert agg(fake4)['50'][1] is None, 'f8 太小不该反推'
    print('兜底自检：f21 → f20 → 反推（限 f8>=0.5）正确')

    # 缺一只不影响其余组；整组缺失直接拒写
    partial = [x for x in fake if x['f12'] != '510050']
    p = agg(partial)
    assert p['50'] == [10.0, 5.0, 10], p['50']
    print('缺项自检：少一只时只数减一、合计同步减少')

    # 合并：同一天变小被丢弃，变大才覆盖；跨日保留
    d = today()
    days = [{'d': '2026-12-09', 'at': 1, 'a': {'50': [9.0, 1.0, 11]}},
            {'d': d, 'at': 1, 'a': {'50': [10.0, 1.0, 11]}}]
    r1 = {'d': d, 'at': 2, 'a': {'50': [8.0, 1.0, 11]}}
    assert merge(days, r1)[-1]['a']['50'][0] == 10.0
    r2 = {'d': d, 'at': 2, 'a': {'50': [12.0, 1.0, 11]}}
    assert merge(days, r2)[-1]['a']['50'][0] == 12.0
    assert len(merge(days, r2)) == 2
    print('合并自检：只增不减、不新增重复行')
    print('全部自检通过')


def main():
    dry = '--dry' in sys.argv
    if '--self-test' in sys.argv:
        self_test()
        return
    a = agg(snap())
    if not a:
        raise SystemExit('快照里四组不全（可能限流只回了一部分），不写')
    row = {'d': today(), 'at': int(datetime.datetime.now().timestamp() * 1000), 'a': a}
    print('今日 %s：%s' % (row['d'], json.dumps(a, ensure_ascii=False)))
    if dry:
        print('--dry：不写云端')
        return
    url, tok = cred()
    old, ok = kv_get(url, tok)
    if not ok:
        raise SystemExit('云端读到了但解析失败，按铁律不写')
    payload = old if isinstance(old, dict) and isinstance(old.get('days'), list) else {'v': 1, 'days': []}
    payload['v'] = 1
    before = len(payload['days'])
    payload['days'] = merge(payload['days'], row)
    kv_set(url, tok, payload)
    print('已写 %s：%d → %d 行（最多 %d）' % (KEY, before, len(payload['days']), CAP))


if __name__ == '__main__':
    main()
