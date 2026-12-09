# -*- coding: utf-8 -*-
"""飞龙在天 · 数据源连通性探测（dry run，只读，不写任何云端数据）

在 GitHub Actions（美西出口）上跑这个脚本，判断本机那 9 个同步任务能不能搬到云端：
  · 每个源独立 try，一个挂了不影响其它
  · 只发极少量请求（单只 + 一次并发小压测），30 秒内出结果
  · 不读 Upstash、不写 Upstash —— 所以仓库不需要配任何 Secret

用法：
  python probe/probe_sources.py                # 默认并发 40 只
  python probe/probe_sources.py --burst 80     # 加大压测样本
  python probe/probe_sources.py --json p.json  # 额外落一份 JSON
"""
import argparse
import datetime as dt
import json
import os
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36')

# 与各抓取器保持完全一致（改动这里就等于改动抓取器，别乱动）
KURL = ('https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20t_{s}=/'
        'CN_MarketDataService.getKLineData?symbol={s}&scale=240&ma=no&datalen={n}')
EM = ('https://datacenter-web.eastmoney.com/api/data/v1/get?reportName=RPT_F10_CORETHEME_BOARDTYPE'
      '&columns=SECURITY_CODE,SECURITY_NAME_ABBR,BOARD_NAME,BOARD_CODE,BOARD_LEVEL'
      '&pageSize=5000&pageNumber=1&filter=(BOARD_TYPE%3D%22%E8%A1%8C%E4%B8%9A%22)')
EM_MARGIN = ('https://datacenter-web.eastmoney.com/api/data/v1/get?reportName=RPTA_RZRQ_LSHJ'
             '&columns=ALL&pageSize=5&pageNumber=1&sortColumns=DIM_DATE&sortTypes=-1')
EM_RATE = ('https://datacenter-web.eastmoney.com/api/data/v1/get?reportName=RPTA_WEB_TREASURYYIELD'
           '&columns=ALL&pageSize=5&pageNumber=1&sortColumns=SOLAR_DATE&sortTypes=-1')
EM_FLOW = ('https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get'
           '?lmt=0&klt=101&secid=1.000001&fields1=f1,f2,f3,f7&fields2=f51,f52,f53,f54,f55,f56')
# 中金所期权日成交持仓排名：/sj/hqsj/rtj/YYYYMM/DD/YYYYMMDD_1.csv
CFFEX = 'http://www.cffex.com.cn/sj/hqsj/rtj/%s/%s/%s_1.csv'
SINA_FUT = ('https://stock2.finance.sina.com.cn/futures/api/jsonp.php/x1=/'
            'InnerFuturesNewService.getDailyKLine?symbol=IF0')
THS = 'https://d.10jqka.com.cn/v6/line/%s/01/last.js'
# 同花顺的指数代码不是 sh600000 那种：上证综指 zs_1A0001、深证综指 hs_399106
THS_CODES = ['zs_1A0001', 'hs_399106']
SSE_ETF = ('http://query.sse.com.cn/commonQuery.do'
           '?sqlId=COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L&STAT_DATE=%s')

# 压测样本：沪深主板 / 创业板 / 科创板各取几只，覆盖三种前缀
SAMPLE = ['sh600000', 'sh600519', 'sh601318', 'sh603259', 'sh688981', 'sh688111',
          'sz000001', 'sz000002', 'sz000858', 'sz002415', 'sz300750', 'sz300059']


def get(url, ref=None, timeout=20):
    h = {'User-Agent': UA}
    if ref:
        h['Referer'] = ref
    t0 = time.time()
    try:
        req = urllib.request.Request(url, headers=h)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            return {'ok': True, 'status': r.status, 'bytes': len(body),
                    'ms': int((time.time() - t0) * 1000), 'body': body}
    except urllib.error.HTTPError as e:
        return {'ok': False, 'status': e.code, 'ms': int((time.time() - t0) * 1000),
                'err': 'HTTP %d %s' % (e.code, e.reason)}
    except Exception as e:
        return {'ok': False, 'ms': int((time.time() - t0) * 1000),
                'err': '%s: %s' % (type(e).__name__, str(e)[:110])}


def jsonp_rows(raw):
    txt = raw.decode('utf-8', 'replace')
    i, j = txt.find('['), txt.rfind(']')
    if i < 0 or j <= i:
        return []
    try:
        return json.loads(txt[i:j + 1])
    except ValueError:
        return []


def last_trade_day():
    """北京时间的上一个交易日（跳过周末；不含节假日，够探测用）"""
    d = dt.datetime.utcnow() + dt.timedelta(hours=8) - dt.timedelta(days=1)
    while d.weekday() >= 5:
        d -= dt.timedelta(days=1)
    return d


# ---------------- 各项探测 ----------------

def t_sina_kline():
    """新浪日 K jsonp —— 板块宽度 5,208 只、ETF 份额都靠它"""
    r = get(KURL.format(s='sh600000', n=20), 'https://finance.sina.com.cn/')
    if not r['ok']:
        return r
    rows = jsonp_rows(r['body'])
    r['n'] = len(rows)
    r['ok'] = len(rows) >= 1
    r['note'] = ('前 %d 根' % len(rows)) if r['ok'] else '返回 0 行（可能被拦或格式变了）'
    if not r['ok']:
        r['err'] = r['body'][:100].decode('utf-8', 'replace')
    return r


def t_sina_burst(n=40, workers=8):
    """并发压测：sector 本机是 8 线程拉 5,208 只，这里只拉 n 只估成功率与延迟"""
    codes = []
    while len(codes) < n:
        codes.extend(SAMPLE)
    codes = codes[:n]

    def one(sym):
        r = get(KURL.format(s=sym, n=363), 'https://finance.sina.com.cn/', timeout=25)
        good = r['ok'] and len(jsonp_rows(r['body'])) >= 100
        return {'sym': sym, 'ok': good, 'ms': r['ms'], 'err': r.get('err', ''),
                'n': len(jsonp_rows(r['body'])) if r['ok'] else 0}

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=workers) as ex:
        res = list(ex.map(one, codes))
    wall = (time.time() - t0)
    okms = sorted([x['ms'] for x in res if x['ok']])
    bad = [x for x in res if not x['ok']]
    pct = lambda p: okms[min(len(okms) - 1, int(len(okms) * p))] if okms else 0
    return {
        'ok': len(okms) == len(codes),
        'status': 200 if okms else 0,
        'ms': int(wall * 1000),
        'n': len(okms),
        'note': '%d/%d 成功 · p50 %dms · p95 %dms · 单只均 %.2fs · 折算 5,208 只约 %.0f 分钟'
                % (len(okms), len(codes), pct(0.5), pct(0.95),
                   (sum(okms) / len(okms) / 1000.0) if okms else 0,
                   (sum(okms) / len(okms) / 1000.0) * 5208 / workers / 60 if okms else 0),
        'err': ('%d 只失败，首个：%s %s' % (len(bad), bad[0]['sym'], bad[0]['err'])) if bad else '',
    }


def t_em_theme():
    """东财申万行业树 —— 板块宽度第二步（第一步是新浪日 K）"""
    r = get(EM, 'https://data.eastmoney.com/')
    if not r['ok']:
        return r
    try:
        j = json.loads(r['body'])
        rows = (j.get('result') or {}).get('data') or []
        r['n'] = len(rows)
        r['ok'] = len(rows) > 1000
        r['note'] = '本页 %d 只（应 >1,000）' % len(rows)
        if not r['ok']:
            r['err'] = (j.get('message') or '返回空 result')[:110]
    except ValueError:
        r['ok'] = False
        r['err'] = '非 JSON：' + r['body'][:100].decode('utf-8', 'replace')
    return r


def t_em_report(name, url, key):
    r = get(url, 'https://data.eastmoney.com/')
    if not r['ok']:
        return r
    try:
        j = json.loads(r['body'])
        rows = (j.get('result') or {}).get('data') or []
        r['n'] = len(rows)
        r['ok'] = len(rows) >= 1
        r['note'] = ('最新 %s' % rows[0].get(key, '?')) if rows else '空 result'
        if not r['ok']:
            r['err'] = (j.get('message') or '返回空 result')[:110]
    except ValueError:
        r['ok'] = False
        r['err'] = '非 JSON：' + r['body'][:100].decode('utf-8', 'replace')
    return r


def t_em_margin():
    return t_em_report('RPTA_RZRQ_LSHJ', EM_MARGIN, 'DIM_DATE')


def t_em_rate():
    return t_em_report('RPTA_WEB_TREASURYYIELD', EM_RATE, 'SOLAR_DATE')


def t_em_flow():
    """东财 push2his 资金流 —— 指数资金流（常年限流，失败可接受）"""
    r = get(EM_FLOW, 'https://data.eastmoney.com/')
    if not r['ok']:
        return r
    try:
        j = json.loads(r['body'])
        kl = ((j.get('data') or {}).get('klines') or [])
        r['n'] = len(kl)
        r['ok'] = len(kl) >= 1
        r['note'] = ('%d 天，末行 %s' % (len(kl), kl[-1][:40])) if kl else '空 data'
        if not r['ok']:
            r['err'] = 'data.klines 为空'
    except ValueError:
        r['ok'] = False
        r['err'] = '非 JSON：' + r['body'][:100].decode('utf-8', 'replace')
    return r


def t_cffex():
    """中金所期权成交持仓排名 CSV —— 期权 PCR"""
    d = last_trade_day()
    u = CFFEX % (d.strftime('%Y%m'), d.strftime('%d'), d.strftime('%Y%m%d'))
    r = get(u, 'http://www.cffex.com.cn/')
    if not r['ok']:
        r['note'] = '日期 %s' % d.strftime('%Y-%m-%d')
        return r
    # 抓取器是 utf-8 试、gbk 兜底，判据是表头含「合约代码」
    txt = ''
    for enc in ('utf-8', 'gbk'):
        try:
            txt = r['body'].decode(enc)
            break
        except UnicodeDecodeError:
            continue
    lines = [x for x in txt.splitlines() if x.strip()]
    r['n'] = len(lines)
    r['ok'] = '合约代码' in txt[:400] and len(lines) >= 10
    r['note'] = '%s · %d 行' % (d.strftime('%Y-%m-%d'), len(lines))
    if not r['ok']:
        r['err'] = '表头不含「合约代码」：' + txt[:80].replace('\n', ' ')
    return r


def t_sina_fut():
    """新浪期货日 K —— 期指升贴水的期货端"""
    r = get(SINA_FUT, 'https://finance.sina.com.cn/')
    if not r['ok']:
        return r
    rows = jsonp_rows(r['body'])
    r['n'] = len(rows)
    r['ok'] = len(rows) >= 10
    r['note'] = ('%d 根' % len(rows)) if r['ok'] else '返回 %d 根' % len(rows)
    return r


def t_ths():
    """同花顺 v6 line —— 两市成交额（反爬最严的一个）
    注意：这里用 urllib，而本机抓取器用的是 curl.exe 子进程（Linux 上没有 curl.exe），
    所以这一项通了只代表「网络可达」，不代表脚本能直接搬。"""
    ok_n, err, ms = 0, '', 0
    for code in THS_CODES:
        r = get(THS % code, 'http://stockpage.10jqka.com.cn/')
        ms += r.get('ms', 0)
        if not r['ok']:
            err = r.get('err', '')
            continue
        txt = r['body'].decode('utf-8', 'replace')
        if 'data' in txt and len(txt) > 500:
            ok_n += 1
        else:
            err = '内容不像 line 数据：' + txt[:80]
    out = {'ok': ok_n == len(THS_CODES), 'status': 200 if ok_n else 0,
           'n': ok_n, 'ms': ms,
           'note': '%d/%d 个指数取到数据' % (ok_n, len(THS_CODES))}
    if not out['ok']:
        out['err'] = err or '两个指数都失败'
    return out


def t_sse_etf():
    """上交所 ETF 份额 —— 加仓指数"""
    d = last_trade_day()
    r = get(SSE_ETF % d.strftime('%Y-%m-%d'), 'http://www.sse.com.cn/')
    if not r['ok']:
        r['note'] = '日期 %s' % d.strftime('%Y-%m-%d')
        return r
    try:
        j = json.loads(r['body'])
        rows = j.get('result') or []
        r['n'] = len(rows)
        r['ok'] = len(rows) >= 50
        r['note'] = '%s · %d 只 ETF' % (d.strftime('%Y-%m-%d'), len(rows))
        if not r['ok']:
            r['err'] = 'result 只有 %d 行（可能当日未公布）' % len(rows)
    except ValueError:
        r['ok'] = False
        r['err'] = '非 JSON：' + r['body'][:100].decode('utf-8', 'replace')
    return r


TESTS = [
    ('sina_kline', '新浪日K jsonp（单只）', '板块宽度 / ETF 份额', t_sina_kline, False),
    ('em_theme', '东财申万行业树', '板块宽度（分类）', t_em_theme, False),
    ('em_margin', '东财融资余额 RPTA_RZRQ_LSHJ', '融资余额', t_em_margin, False),
    ('em_rate', '东财国债收益率', '利率档', t_em_rate, False),
    ('cffex_pcr', '中金所期权 CSV', '期权 PCR', t_cffex, False),
    ('sina_fut', '新浪期货日K', '期指升贴水', t_sina_fut, False),
    ('ths_turn', '同花顺 v6 line', '两市成交额', t_ths, False),
    ('sse_etf', '上交所 ETF 份额', '加仓指数', t_sse_etf, False),
    # 东财资金流本来就在限流（本机也常挂），失败只算警告，不计入结论
    ('em_flow', '东财 push2his 资金流', '指数资金流（常年限流）', t_em_flow, True),
]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--burst', type=int, default=40, help='并发压测股票数')
    ap.add_argument('--json', default='', help='额外落一份 JSON')
    a = ap.parse_args()

    print('=' * 78)
    print('飞龙在天 · 数据源海外连通性探测   %s' % dt.datetime.utcnow().strftime('%Y-%m-%d %H:%M UTC'))
    print('python %s' % sys.version.split()[0])
    print('=' * 78)

    out = []
    for key, name, task, fn, soft in TESTS:
        r = fn()
        r.update({'key': key, 'name': name, 'task': task, 'soft': soft})
        out.append(r)
        flag = 'OK  ' if r.get('ok') else ('WARN' if soft else 'FAIL')
        print('[%s] %-32s %5dms %8s  %s'
              % (flag, name, r.get('ms', 0), r.get('bytes', r.get('n', '-')),
                 r.get('note') or r.get('err') or ''))

    # 并联压测单独跑：它最慢也最能说明问题
    print('-' * 78)
    print('并发压测：%d 只 × 8 线程（模拟板块宽度全量抓取）' % a.burst)
    b = t_sina_burst(a.burst)
    b.update({'key': 'sina_burst', 'name': '新浪日K 并发压测',
              'task': '板块宽度（全量 5,208 只）', 'soft': False})
    out.append(b)
    print('[%s] %-32s %5dms  %s' % ('OK  ' if b['ok'] else 'FAIL', b['name'],
                                    b['ms'], b['note'] or b['err']))

    # 汇总判定
    bad = [x for x in out if not x['soft'] and not x.get('ok')]
    burst_ok = b.get('ok')
    print('=' * 78)
    if not bad and burst_ok:
        print('结论：核心 8 项全通，并发压测也通过 → 方案 A 可直接上生产')
    elif not bad and not burst_ok:
        print('结论：接口都通，但并发被限流 → sector 需降并发或搬到国内')
    else:
        print('结论：%d 项不通（%s）→ 这些任务要留在本机或搬到国内'
              % (len(bad), '、'.join(x['key'] for x in bad)))
    print('=' * 78)

    if a.json:
        # body 是原始 bytes，不能直接进 JSON；只留体积，正文丢掉
        slim = [{k: v for k, v in x.items() if k != 'body'} for x in out]
        payload = {'at': dt.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ'),
                   'python': sys.version.split()[0], 'items': slim}
        with open(a.json, 'w', encoding='utf-8') as f:
            json.dump(payload, f, ensure_ascii=False, indent=1)
        print('JSON → %s' % a.json)

    # 给 Actions 输出一份 markdown 表（本机跑不影响）
    md = os.environ.get('GITHUB_STEP_SUMMARY')
    if md:
        with open(md, 'a', encoding='utf-8') as f:
            f.write('## 数据源海外连通性\n\n')
            f.write('| 结果 | 数据源 | 用于 | 延迟 | 样本 | 说明 |\n|---|---|---|---|---|---|\n')
            for x in out:
                mark = '✅' if x.get('ok') else ('⚠️' if x.get('soft') else '❌')
                f.write('| %s | %s | %s | %dms | %s | %s |\n'
                        % (mark, x['name'], x['task'],
                           x.get('ms', 0), x.get('bytes') or x.get('n') or '-',
                           (x.get('note') or x.get('err') or '').replace('|', '/')))
            f.write('\n**结论**：%s\n' % (
                '核心全通，可上生产' if not bad and burst_ok else
                '接口通但并发受限' if not bad else
                '%d 项不通：%s' % (len(bad), '、'.join(x['key'] for x in bad))))

    return 0 if (not bad and burst_ok) else 1


if __name__ == '__main__':
    sys.exit(main())
