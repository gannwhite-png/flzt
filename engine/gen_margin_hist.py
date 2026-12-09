# -*- coding: utf-8 -*-
"""A股融资余额（沪深两市合计）日档 → Upstash `margin:hist`。

口径：交易所日终结算的融资余额汇总。融资余额 = 前日余额 + 当日融资买入 − 当日融资偿还，
  要等收盘清算完成才能汇总，**T 日数据次一交易日才公布，没有盘中实时口径**。
  页面每次切到「融资余额」档会自己直连东财补最新（ACAO: *），本脚本只负责给云端留底，
  让东财被限流 / 断网时页面还有一条能画的曲线。

数据源：东财数据中心 `RPTA_RZRQ_LSHJ`（融资融券历史汇总），一次可取 800 个交易日。
  实测：字段单位是「元」，`RZYEZB` 与 `RZYE/LTSZ` 逐位吻合，可当占流通市值比直接用。

行格式（紧凑数组，8 列，单位亿元）：
  [日期, 融资余额, 单日净买入, 占流通市值%, 两融余额, 融券余额, 融资买入额, 融资偿还额]

用法：
  python tools/gen_margin_hist.py --dry         只抓最近 3 天打印，不写云端
  python tools/gen_margin_hist.py               抓 800 天并合并写入云端
  python tools/gen_margin_hist.py --back 30     只补最近 30 个自然日（更快）
  python tools/gen_margin_hist.py --strict      失败时返回码 1（GitHub Actions 用）

凭据：优先读环境变量 UPSTASH_REDIS_REST_URL / UPSTASH_REDIS_REST_TOKEN（CI 用），
      没有则从 index.html 的 `const SYNC = {...}` 里提取（本机 automation 用）。
"""
import datetime, io, json, os, re, sys, time, urllib.parse, urllib.request

KEY = 'margin:hist'
API = ('https://datacenter-web.eastmoney.com/api/data/v1/get'
       '?reportName=RPTA_RZRQ_LSHJ'
       '&columns=DIM_DATE%2CRZYE%2CRZRQYE%2CRZJME%2CRZMRE%2CRZCHE%2CRZYEZB%2CRQYE'
       '&pageNumber=1&pageSize={}&sortColumns=dim_date&sortTypes=-1&source=WEB&client=WEB')
HDR = {'User-Agent': 'Mozilla/5.0', 'Referer': 'https://data.eastmoney.com/'}
SRC = os.path.join(os.path.dirname(__file__), '..', 'index.html')


def http(u, timeout=30):
    req = urllib.request.Request(u, headers=HDR)
    return urllib.request.urlopen(req, timeout=timeout).read()


def cred():
    """凭据来源，环境变量优先。

    有 UPSTASH_REDIS_REST_URL / UPSTASH_REDIS_REST_TOKEN 就直接用（GitHub Actions 走这条路，
    仓库里不落 token）；否则退回从 index.html 的 `const SYNC = {...}` 里抠（本机 automation 用）。
    """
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


def yi(v):
    """元 → 亿元，保留 2 位（先 /1e6 再 /100，避开浮点尾巴）"""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return round(round(x / 1e6) / 100, 2)


def fetch(limit=800):
    j = json.loads(http(API.format(limit)).decode('utf-8'))
    rows = ((j or {}).get('result') or {}).get('data') or []
    out = {}
    for r in rows:
        d = str(r.get('DIM_DATE') or '')[:10]
        if not re.match(r'^\d{4}-\d{2}-\d{2}$', d):
            continue
        ye = yi(r.get('RZYE'))
        if not ye or ye <= 0:
            continue
        out[d] = [d, ye, yi(r.get('RZJME')), round(float(r['RZYEZB']), 4) if r.get('RZYEZB') else None,
                  yi(r.get('RZRQYE')), yi(r.get('RQYE')), yi(r.get('RZMRE')), yi(r.get('RZCHE'))]
    return out


def fail(msg, strict):
    """统一失败出口：打一行 JSON；`--strict`（CI 用）时返回码 1，让 workflow 变红。"""
    print(json.dumps({'ok': False, 'err': msg}, ensure_ascii=False))
    if strict:
        sys.exit(1)


def main():
    dry = '--dry' in sys.argv
    strict = '--strict' in sys.argv
    back = 800
    if '--back' in sys.argv:
        back = max(5, int(sys.argv[sys.argv.index('--back') + 1]))

    try:
        got = fetch(back)
    except Exception as e:
        fail('fetch failed: %s' % e, strict)
        return
    if not got:
        fail('no data fetched', strict)
        return
    ks = sorted(got)
    print('%d 个交易日：%s → %s' % (len(ks), ks[0], ks[-1]), flush=True)
    print('末值：余额 %.2f 亿 · 净买入 %s 亿 · 占流通市值 %s%%'
          % (got[ks[-1]][1], got[ks[-1]][2], got[ks[-1]][3]), flush=True)
    if dry:
        for k in ks[-3:]:
            print('  ' + json.dumps(got[k], ensure_ascii=False), flush=True)
        print(json.dumps({'dry': True, 'days': len(got), 'last': got[ks[-1]]}, ensure_ascii=False))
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
        mix[k] = v                      # 同一天以本次抓到的为准（交易所可能修订）
    rows = [mix[k] for k in sorted(mix)][-800:]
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
