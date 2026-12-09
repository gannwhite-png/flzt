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


def calendar(n):
    """最近 n 个交易日（含今日，若已收盘），取自上证指数日 K。"""
    txt = get(KL + str(n + 12))
    i, j = txt.find('(['), txt.rfind('])')
    if i < 0 or j < 0:
        raise RuntimeError('日历解析失败')
    k = json.loads(txt[i + 1:j + 1])
    days = sorted({str(b['day'])[:10] for b in k})
    return days[-n:]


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
