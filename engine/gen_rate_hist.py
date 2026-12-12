# -*- coding: utf-8 -*-
"""利率档日档（国债收益率 + 沪深300）→ Upstash `rate:hist`。

为什么要有这个脚本：页面能直连东财拿国债收益率（ACAO: *），但**沪深300 拿不到** ——
  新浪 `CN_MarketData.getKLineData` 既没有 CORS 头也不支持 callback，浏览器过不去。
  而利率档的核心是「利差 vs 指数」叠在一张图上，指数缺了这张图就没意义。
  所以让脚本把两边对齐好一起写云端，页面读云端为主、东财直连只用来补最新几天。

口径：
  中国 10Y / 30Y、美国 10Y 都是**日收盘收益率**（%），东财数据中心 RPTA_WEB_TREASURYYIELD。
  超长端利差 sp3010 = 30Y − 10Y（页面算）；中美利差 cnus = 中国10Y − 美国10Y（页面算）。
  研究结论（1200 天样本）：sp3010 对未来 60 日沪深300 的 IC = −0.426（唯一强信号），
  cnus = −0.239（次之），期限利差 term 与利率动量基本无效。

行格式（紧凑数组，6 列）：
  [日期, 中国10Y, 中国30Y, 美国10Y, 期限利差(10Y−1Y), 沪深300收盘]
  收益率单位 %、保留 4 位；指数保留 2 位；缺的写 null（美股休市日美国 10Y 会缺）。

用法：
  python tools/gen_rate_hist.py --dry         只抓最近 3 天打印，不写云端
  python tools/gen_rate_hist.py               抓 1200 天并合并写入云端
  python tools/gen_rate_hist.py --back 120    只补最近 120 个交易日
  python tools/gen_rate_hist.py --strict      失败时返回码 1（GitHub Actions 用）

凭据：优先读环境变量 UPSTASH_REDIS_REST_URL / UPSTASH_REDIS_REST_TOKEN（CI 用），
      没有则从 index.html 的 `const SYNC = {...}` 里提取（本机 automation 用）。
"""
import io, json, os, re, sys, time, urllib.parse, urllib.request

KEY = 'rate:hist'
# 东财服务端 pageSize 硬上限 500（传更大只回 500），要多少天必须分页
PAGE = 500
API = ('https://datacenter-web.eastmoney.com/api/data/v1/get'
       '?reportName=RPTA_WEB_TREASURYYIELD'
       '&columns=SOLAR_DATE%2CEMM00166466%2CEMM00166469%2CEMM01276014%2CEMG00001310'
       '&pageNumber={}&pageSize={}&sortColumns=SOLAR_DATE&sortTypes=-1&source=WEB&client=WEB')
HDR = {'User-Agent': 'Mozilla/5.0', 'Referer': 'https://data.eastmoney.com/'}
SINA = ('https://money.finance.sina.com.cn/quotes_service/api/json_v2.php'
        '/CN_MarketData.getKLineData?symbol=sh000300&scale=240&ma=no&datalen={}')
SINA_HDR = {'User-Agent': 'Mozilla/5.0', 'Referer': 'https://finance.sina.com.cn'}
SRC = os.path.join(os.path.dirname(__file__), '..', 'index.html')
# V2.32：1200 → 4500（约 2008-10 起 18 年）。实测东财该报表可回溯到 2004-06，
# 新浪沪深300 datalen 上限约 6050 行（2002-01 起），两边都够 4500。
KEEP = 4500


def http(u, timeout=30, hdr=None):
    req = urllib.request.Request(u, headers=hdr or HDR)
    return urllib.request.urlopen(req, timeout=timeout).read()


def cred():
    """凭据来源，环境变量优先（GitHub Actions 走这条，仓库里不落 token）。"""
    u = (os.environ.get('UPSTASH_REDIS_REST_URL') or os.environ.get('UPSTASH_URL') or '').strip()
    t = (os.environ.get('UPSTASH_REDIS_REST_TOKEN') or os.environ.get('UPSTASH_TOKEN') or '').strip()
    if u and t:
        return u.rstrip('/'), t
    if not os.path.exists(SRC):
        raise SystemExit('缺少凭据：没有 UPSTASH_REDIS_REST_URL / UPSTASH_REDIS_REST_TOKEN，'
                         '且找不到 index.html（%s）' % os.path.abspath(SRC))
    s = io.open(SRC, 'r', encoding='utf-8', newline='').read()
    m = re.search(r'const SYNC = \{[\s\S]{0,400}?\};', s)
    if not m:
        raise SystemExit('index.html 里找不到 SYNC 配置')
    blk = m.group(0)
    return (re.search(r"url:\s*'([^']+)'", blk).group(1).rstrip('/'),
            re.search(r"(?:token|tok[a-zA-Z]*):\s*'([^']+)'", blk).group(1))


def kv_get(url, tok):
    """读云端。**只有「键确实不存在」才返回 None**；网络错、HTTP 错、JSON 解析错一律抛出，
    由调用方中止写入 —— 绝不能把「读失败」当成「云端为空」再拿局部数据覆盖全量。"""
    u = url + '/get/' + urllib.parse.quote(KEY, safe='')
    r = urllib.request.Request(u, headers={'Authorization': 'Bearer ' + tok})
    j = json.loads(urllib.request.urlopen(r, timeout=20).read().decode('utf-8'))
    res = j.get('result')
    if res is None or res == '':
        return None                     # 键不存在（首次建库），可以放心写
    if isinstance(res, str):            # Upstash /get 返 {"result":"<json 字符串>"}，再解一层
        return json.loads(res)          # 解不开就让它抛，别吞
    return res


def kv_set(url, tok, payload):
    u = url + '/set/' + urllib.parse.quote(KEY, safe='')
    body = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    r = urllib.request.Request(u, data=body, method='POST',
                               headers={'Authorization': 'Bearer ' + tok,
                                        'Content-Type': 'text/plain'})
    return urllib.request.urlopen(r, timeout=25).read().decode('utf-8')


def num(v, n):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return round(x, n)


def bond(n=KEEP):
    """国债收益率，分页拉够 n 个交易日。页间隔 1.2s：东财连发会断连。"""
    out = {}
    pages = (n + PAGE - 1) // PAGE
    for p in range(1, pages + 1):
        if p > 1:
            time.sleep(1.2)
        j = json.loads(http(API.format(p, PAGE)).decode('utf-8'))
        rows = ((j or {}).get('result') or {}).get('data') or []
        if not rows:
            break
        for r in rows:
            d = str(r.get('SOLAR_DATE') or '')[:10]
            if not re.match(r'^\d{4}-\d{2}-\d{2}$', d):
                continue
            out[d] = {
                'cn10': num(r.get('EMM00166466'), 4),
                'cn30': num(r.get('EMM00166469'), 4),
                'us10': num(r.get('EMG00001310'), 4),
                'term': num(r.get('EMM01276014'), 4),
            }
    return out


def hs300(n=KEEP):
    """沪深300 日收盘。新浪这个接口没有 CORS，浏览器拿不到，只能服务端抓。"""
    arr = json.loads(http(SINA.format(n + 200), hdr=SINA_HDR).decode('utf-8', 'replace'))
    out = {}
    for x in (arr or []):
        d = str(x.get('day') or '')[:10]
        c = num(x.get('close'), 2)
        if re.match(r'^\d{4}-\d{2}-\d{2}$', d) and c:
            out[d] = c
    return out


def fetch(back=KEEP):
    b = bond(back)
    if not b:
        raise RuntimeError('国债收益率为空')
    h = hs300(back)
    if not h:
        raise RuntimeError('沪深300 为空（新浪接口异常）')
    out = {}
    for d in b:
        r = b[d]
        if r['cn10'] is None:
            continue
        out[d] = [d, r['cn10'], r['cn30'], r['us10'], r['term'], h.get(d)]
    return out


def fail(msg, strict):
    """统一失败出口：打一行 JSON；`--strict`（CI 用）时返回码 1，让 workflow 变红。"""
    print(json.dumps({'ok': False, 'err': msg}, ensure_ascii=False))
    if strict:
        sys.exit(1)


def main():
    dry = '--dry' in sys.argv
    strict = '--strict' in sys.argv
    back = KEEP
    if '--back' in sys.argv:
        back = max(20, int(sys.argv[sys.argv.index('--back') + 1]))

    try:
        got = fetch(back)
    except Exception as e:
        fail('fetch failed: %s' % e, strict)
        return
    if not got:
        fail('no data fetched', strict)
        return
    ks = sorted(got)
    last = got[ks[-1]]
    sp = None if (last[1] is None or last[2] is None) else round(last[2] - last[1], 4)
    cu = None if (last[1] is None or last[3] is None) else round(last[1] - last[3], 4)
    print('%d 个交易日：%s → %s' % (len(ks), ks[0], ks[-1]), flush=True)
    # 各列的实际覆盖：早年 30Y / 美国 10Y 可能没有，页面口径说明要如实写
    for i, nm in ((1, '中国10Y'), (2, '中国30Y'), (3, '美国10Y'), (4, '10Y-1Y'), (5, '沪深300')):
        have = [k for k in ks if len(got[k]) > i and got[k][i] is not None]
        if have:
            print('  %-8s %4d 天  首 %s' % (nm, len(have), have[0]), flush=True)
        else:
            print('  %-8s 无数据' % nm, flush=True)
    print('末值：中国10Y %s%% · 中国30Y %s%% · 美国10Y %s%% · 30Y−10Y %s · 中美 %s · 沪深300 %s'
          % (last[1], last[2], last[3], sp, cu, last[5]), flush=True)
    if dry:
        for k in ks[-3:]:
            print('  ' + json.dumps(got[k], ensure_ascii=False), flush=True)
        print(json.dumps({'dry': True, 'days': len(got), 'last': last}, ensure_ascii=False))
        return

    url, tok = cred()
    try:
        cur = kv_get(url, tok)
    except Exception as e:
        fail('cloud read failed, abort write: %s' % e, strict)
        return                          # 读不到就一个字都不写
    if cur is None:
        cur = {'v': 1, 'days': []}      # 首次建库
    mix = {}
    for row in (cur.get('days') or []):
        if row and row[0]:
            mix[str(row[0])[:10]] = row
    before = len(mix)
    for k, v in got.items():
        mix[k] = v                      # 同一天以本次抓到的为准（收益率会被修订）
    rows = [mix[k] for k in sorted(mix)][-KEEP:]
    out = {'v': 1, 'ts': int(time.time() * 1000),
           'day': rows[-1][0] if rows else None, 'days': rows}
    kv_set(url, tok, out)
    try:
        back2 = kv_get(url, tok) or {}      # 回读校验；写都写完了，这里失败不该算任务失败
    except Exception:
        back2 = {}
    bd = back2.get('days') or []
    print(json.dumps({'ok': True, 'fetched': len(got), 'cloud_before': before,
                      'cloud_days': len(bd),
                      'first': bd[0][0] if bd else None,
                      'last': bd[-1][0] if bd else None}, ensure_ascii=False))


if __name__ == '__main__':
    main()
