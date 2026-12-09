# -*- coding: utf-8 -*-
"""抓上交所 ETF 每日份额（万份），按交易日缓存。

数据源：上交所「ETF 规模」报表
  http://query.sse.com.cn/commonQuery.do?sqlId=COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L&STAT_DATE=YYYY-MM-DD
返回字段：STAT_DATE / ETF_TYPE / SEC_CODE / SEC_NAME / TOT_VOL（万份）
实测可取到 2025-01-02 之前，历史可回溯。

用法：
  python gen_etf_share.py --days 260          # 抓最近 260 个交易日
  python gen_etf_share.py --days 260 --force  # 忽略缓存重抓
"""
import argparse
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, 'etf_share_cache')
API = "http://query.sse.com.cn/commonQuery.do"
HDR = {"Referer": "http://www.sse.com.cn/",
       "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
KL = ("https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20k=/CN_MarketDataService.getKLineData"
      "?symbol=sh000001&scale=240&ma=no&datalen=")


def get(url, enc='utf-8', timeout=25, retries=3):
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=HDR)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode(enc, 'replace')
        except Exception as e:
            last = e
            time.sleep(0.5 * (i + 1))
    raise last


def _cal_sina(n):
    """主源：新浪 jsonp。海外出口偶尔返回反爬页（无 `([` 标记），故必须兜底。"""
    txt = get(KL + str(n + 12))
    i, j = txt.find('(['), txt.rfind('])')
    if i < 0 or j < 0:
        raise RuntimeError('无 ([ 标记，%d 字节：%r' % (len(txt), txt[:70]))
    k = json.loads(txt[i + 1:j + 1])
    days = sorted({str(b['day'])[:10] for b in k})
    if not days:
        raise RuntimeError('返回 0 条')
    return days[-n:]


def _cal_tencent(n):
    """备源 1：腾讯 fqkline。海外一般可达，不需要 Referer。"""
    txt = get('https://web.ifzq.gtimg.cn/appstock/app/fqkline/get'
              '?param=sh000001,day,,,%d,qfq' % (n + 12))
    j = json.loads(txt)
    d = ((j.get('data') or {}).get('sh000001') or {})
    rows = d.get('qfqday') or d.get('day') or []
    days = sorted({str(r[0])[:10] for r in rows if r})
    if not days:
        raise RuntimeError('返回 0 条，%d 字节：%r' % (len(txt), txt[:70]))
    return days[-n:]


def _cal_em(n):
    """备源 2：东财 K 线（与本项目其它抓取器同一出口，限流时会断）。"""
    txt = get('https://push2his.eastmoney.com/api/qt/stock/kline/get'
              '?secid=1.000001&klt=101&fqt=1&lmt=%d&fields1=f1,f2&fields2=f51,f53' % (n + 12))
    j = json.loads(txt)
    ks = ((j.get('data') or {}).get('klines') or [])
    days = sorted({str(r).split(',')[0] for r in ks})
    if not days:
        raise RuntimeError('返回 0 条')
    return days[-n:]


def _cal_weekday(n):
    """末位兜底：按「周一到周五」倒推。法定假日会抓出空目录，
    计为 empty（不写缓存文件），对 load() 无影响，只是白花几个请求。"""
    import datetime
    d = datetime.date.today()
    out = []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d -= datetime.timedelta(days=1)
    return sorted(out)


def calendar(n):
    """最近 n 个交易日（含今日，若已收盘）。新浪 → 腾讯 → 东财 → 工作日近似。"""
    errs = []
    for nm, fn in (('sina', _cal_sina), ('tencent', _cal_tencent), ('em', _cal_em)):
        try:
            days = fn(n)
            print('交易日历来源：%s（%d 天）' % (nm, len(days)))
            if len(days) < n:
                print('  注意：该源只返回到 %d 天，少于请求的 %d 天' % (len(days), n))
            return days
        except Exception as e:
            msg = str(e)[:120]
            errs.append('%s=%s' % (nm, msg))
            print('  日历源 %s 失败：%s' % (nm, msg))
    print('三个日历源都不可用，退回工作日近似（节假日会抓到空目录，不影响结果）')
    return _cal_weekday(n)


def fetch(day):
    q = urllib.parse.urlencode({
        "sqlId": "COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L",
        "STAT_DATE": day,
        "isPagination": "true",
        "pageHelp.pageSize": "2000",
        "pageHelp.pageNo": "1",
        "pageHelp.beginPage": "1",
        "pageHelp.cacheSize": "1",
        "pageHelp.endPage": "1",
    })
    j = json.loads(get(API + "?" + q))
    out = {}
    for row in (j.get("result") or []):
        try:
            code = row["SEC_CODE"]
            out[code] = [row["SEC_NAME"], round(float(row["TOT_VOL"]), 2), row.get("ETF_TYPE", "")]
        except Exception:
            pass
    return day, out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--days', type=int, default=260)
    ap.add_argument('--force', action='store_true')
    ap.add_argument('--workers', type=int, default=6)
    a = ap.parse_args()

    os.makedirs(CACHE, exist_ok=True)
    days = calendar(a.days)
    print('交易日 %d 个：%s ~ %s' % (len(days), days[0], days[-1]))

    todo = []
    for d in days:
        p = os.path.join(CACHE, d + '.json')
        if a.force or not os.path.exists(p):
            todo.append(d)
    print('待抓 %d 天（已缓存 %d 天）' % (len(todo), len(days) - len(todo)))

    ok = fail = 0
    t0 = time.time()

    def work(d):
        nonlocal ok, fail
        for attempt in range(3):
            try:
                day, data = fetch(d)
                if not data:
                    return (d, 0, 'empty')
                with open(os.path.join(CACHE, d + '.json'), 'w', encoding='utf-8') as f:
                    json.dump(data, f, ensure_ascii=False, separators=(',', ':'))
                return (d, len(data), 'ok')
            except Exception as e:
                if attempt == 2:
                    return (d, 0, 'ERR ' + str(e)[:60])
                time.sleep(1.0 * (attempt + 1))

    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        for i, (d, n, st) in enumerate(ex.map(work, todo), 1):
            if st == 'ok':
                ok += 1
            else:
                fail += 1
                print('  %s %s' % (d, st))
            if i % 40 == 0:
                print('  %d/%d  %.1fs' % (i, len(todo), time.time() - t0))

    print('完成 ok=%d fail=%d  用时 %.1fs' % (ok, fail, time.time() - t0))


if __name__ == '__main__':
    main()
