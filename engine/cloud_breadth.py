# -*- coding: utf-8 -*-
"""
云端广度日档补数器（零依赖，仅标准库）—— 给 Upstash 的 breadth:latest 追加当日一行。

为什么要有它：
  页面的日档原本只来自「本机浏览器在交易时段采样」，关机/没开页面就永久缺一天。
  这个脚本不依赖浏览器、不依赖本机：收盘后由云端定时任务跑一次，
  用新浪全 A 快照（收盘后即当日收盘数据）算出涨跌家数 / 量平衡 / 涨量率，
  合并进 Upstash，页面下次打开自动拉到。

口径（与页面 trinPoll / sync_breadth.fetch_snapshot 完全一致）：
  沪深 A 股（node=hs_a）、剔除北交所、剔除停牌（volume<=0）与无前收的新股。
  日档行：{d,t,v,adr,vb,vr,A,D,F,red,lu,ld,score}

涨跌停（v1.98 起，同一轮快照顺带算，零额外请求）：
  涨停价 = round(前收×(1±幅度), 2)，**收盘价精确等于涨/跌停价才计数**（差半分钱不算）。
  幅度：主板（含 ST）10%；创业板 300/301、科创板 688/689 为 20%；北交所已在上游剔除。
  与页面 trinAggLimit() 逐位同口径（页面那套用 Math.round，这里用 floor(x+0.5) 等价）。

用法：
  python cloud_breadth.py                # 正常跑：先确认今天是交易日，再抓数据写云端
  python cloud_breadth.py --dry          # 只算不写
  python cloud_breadth.py --force        # 云端已有今天也重写
  python cloud_breadth.py --check        # 只做体检：交易日历 / 云端现状，不抓全量
  python cloud_breadth.py --date 2026-11-27   # 指定日期（仅当该日就是最近交易日，否则跳过）

配置（二选一）：
  环境变量 UPSTASH_URL / UPSTASH_TOKEN
  或同目录 _upstash.json {"url":..,"write_token":..}

腾讯云 SCF 入口：handler(event, context)

GHA 版（2026-12-10）：由 .github/workflows/daily.yml 的 main 批次每日 15:15 触发，
写 Upstash 的 breadth:latest，供快变量 TRIN / MCL / 涨跌停 三个标签使用。
相对 tools/cloud_breadth.py 只改了：Secrets 变量名、三源交易日判定、
东财 clist 兜底快照源；写口铁律（先读后合并、只重写当天、读不到不写）原样保留。
"""
import io
import json
import math
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

BASE = os.path.dirname(os.path.abspath(__file__))
CFG = os.path.join(BASE, '_upstash.json')

API = 'https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/'
KL = ('https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20k=/CN_MarketDataService.getKLineData'
      '?symbol=sh000001&scale=240&ma=no&datalen=8')
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36')
KEY = 'breadth:latest'
KEEP = 500               # 云端最多保留多少个交易日
MIN_CLOCK = '15:05'      # 早于这个时间不写，防止盘中误跑把半日数据写成日档
TZ = timezone(timedelta(hours=8))

try:                       # 云函数容器里 stdout 可能是 ASCII，先掰成 UTF-8
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass


def log(msg):
    sys.stdout.write(str(msg) + '\n')
    sys.stdout.flush()


def http(url, timeout=25, retries=3, data=None, method=None, headers=None):
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, data=data, method=method)
            req.add_header('User-Agent', UA)
            for k, v in (headers or {}).items():
                req.add_header(k, v)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:
            last = e
            if i + 1 < retries:
                time.sleep(0.5 * (i + 1))
    raise last


def cfg():
    """GHA 里用 Secrets 的 UPSTASH_REDIS_REST_*；本机/云函数仍认原来的 UPSTASH_*。"""
    url = (os.environ.get('UPSTASH_REDIS_REST_URL') or os.environ.get('UPSTASH_URL') or '').strip().rstrip('/')
    tok = (os.environ.get('UPSTASH_REDIS_REST_TOKEN') or os.environ.get('UPSTASH_TOKEN')
           or os.environ.get('UPSTASH_WRITE_TOKEN') or '').strip()
    if not url and os.path.exists(CFG):
        with io.open(CFG, encoding='utf-8') as f:
            c = json.load(f)
        url = (c.get('url') or '').strip().rstrip('/')
        tok = (c.get('write_token') or '').strip()
    if not url.startswith('https://'):
        raise SystemExit('缺少 Upstash url（UPSTASH_REDIS_REST_URL / UPSTASH_URL / _upstash.json）')
    if not tok:
        raise SystemExit('缺少 Upstash token（UPSTASH_REDIS_REST_TOKEN / UPSTASH_TOKEN）')
    return url, tok


def jsonp_to_obj(txt):
    s = txt.strip()
    i, j = s.find('('), s.rfind(')')
    if s[:1] not in '[{' and i >= 0 and j > i:
        s = s[i + 1:j + 1]
    return json.loads(s)


def spot_stamp():
    """腾讯实时快照的行情时间戳 → 'YYYY-MM-DD HH:MM'，失败返回 None。

    为什么需要它：原来判定「今天是不是交易日」只看上证日 K 的最后一根，
    可 15:20 跑的时候日 K 常常还没生成今天这根 —— 于是脚本判成
    「今天不是交易日」静默跳过（2026-11-30 就是这样丢了一整天）。
    腾讯快照的字段 30 是行情自己的时间戳，收盘后立刻就是今天 15:00，不依赖日 K 发布。
    """
    try:
        txt = http('https://qt.gtimg.cn/q=sh000001', timeout=8).decode('gbk', 'replace')
        f = txt.split('"')[1].split('~') if '"' in txt else []
        ts = f[30] if len(f) > 30 else ''
        if not re.match(r'^20\d{12}$', ts):          # 兜底：串里第一个 14 位时间戳
            m = re.search(r'(20\d{12})', txt)
            ts = m.group(1) if m else ''
        if not re.match(r'^20\d{12}$', ts):
            return None
        return '%s-%s-%s %s:%s' % (ts[0:4], ts[4:6], ts[6:8], ts[8:10], ts[10:12])
    except Exception:
        return None


def index_last_day():
    """上证指数日 K 的最后一根 → 最近交易日。A 股交易日与指数完全一致。"""
    raw = http(KL, timeout=20).decode('utf-8', 'replace')
    i, j = raw.find('(['), raw.rfind('])')
    if i < 0 or j < 0:
        raise SystemExit('指数日K解析失败')
    rows = json.loads(raw[i + 1:j + 1])
    if not rows:
        raise SystemExit('指数日K为空')
    return [(r['day'], float(r['close'])) for r in rows]


THS_LAST = 'https://d.10jqka.com.cn/v6/line/zs_1A0001/01/last.js'


def ths_last_day():
    """同花顺上证指数日线最后一根 → 交易日判定第三源（海外 runner 实测可达）。"""
    try:
        raw = http(THS_LAST, timeout=15,
                   headers={'Referer': 'https://d.10jqka.com.cn/'}).decode('utf-8', 'replace')
        t = raw.strip()
        i, j = t.find('('), t.rfind(')')
        if i < 0 or j <= i:
            return None
        o = json.loads(t[i + 1:j])
        lines = [x for x in (o.get('data') or '').split(';') if x.strip()]
        if not lines:
            return None
        d = lines[-1].split(',')[0].strip()
        if len(d) == 8 and d.isdigit():
            return '%s-%s-%s' % (d[:4], d[4:6], d[6:8])
    except Exception:
        return None
    return None


def lim_pct(sym):
    """涨跌幅幅度：创业板 300/301、科创板 688/689 为 20%，其余（含主板 ST）10%。"""
    c = sym[2:] if len(sym) > 2 else sym
    return 0.20 if c[:3] in ('300', '301', '688', '689') else 0.10


def lim_px(prev, pct):
    """按交易所口径四舍五入到分（Python round 是银行家舍入，不能用）。"""
    return math.floor(prev * (1 + pct) * 100 + 0.5) / 100


def fetch_snapshot():
    """全 A 快照聚合。收盘后调用即「当日收盘定格」。"""
    cnt_txt = http(API + 'Market_Center.getHQNodeStockCount?node=hs_a', timeout=20).decode('gbk', 'replace')
    cnt = int(re.sub(r'[^0-9]', '', cnt_txt) or 0)
    if cnt < 1000:
        raise SystemExit('股票总数异常: %s' % cnt)
    pages = (cnt + 99) // 100
    log('快照: 总数 %d，分 %d 页抓取' % (cnt, pages))

    rows, bad = [], 0
    for p in range(1, pages + 1):
        u = (API + 'Market_Center.getHQNodeData?page=%d&num=100&sort=symbol&asc=1'
                     '&node=hs_a&symbol=&_s_r_a=page') % p
        try:
            raw = http(u, timeout=25).decode('gbk', 'replace')
            rows.extend(jsonp_to_obj(raw))
        except Exception as e:
            bad += 1
            log('  第 %d 页失败: %s' % (p, e))
        if p % 15 == 0:
            log('  已抓 %d/%d 页' % (p, pages))
    if bad:
        raise SystemExit('新浪快照有 %d 页失败，数据不完整（改走兜底源）' % bad)
    if len(rows) < cnt * 0.9:
        raise SystemExit('新浪快照行数不足 %d/%d（改走兜底源）' % (len(rows), cnt))

    A = D = F = AV = DV = FV = AA = DA = FA = 0
    LU = LD = 0
    amt_bad = valid = bj = skip = 0
    for r in rows:
        sym = str(r.get('symbol') or '')
        if sym[:2] == 'bj':
            bj += 1
            continue
        try:
            trade = float(r.get('trade'))
            prev = float(r.get('settlement'))
            vol = float(r.get('volume'))
        except (TypeError, ValueError):
            skip += 1
            continue
        if trade <= 0 or prev <= 0 or vol <= 0:
            skip += 1
            continue
        diff = trade - prev
        lp = lim_pct(sym)
        if abs(trade - lim_px(prev, lp)) < 0.005:
            LU += 1
        elif abs(trade - lim_px(prev, -lp)) < 0.005:
            LD += 1
        try:
            amt = float(r.get('amount'))
            amt_ok = amt > 0
        except (TypeError, ValueError):
            amt, amt_ok = 0.0, False
        if not amt_ok:
            amt_bad += 1
        if diff > 0:
            A += 1
            AV += vol
            if amt_ok:
                AA += amt
        elif diff < 0:
            D += 1
            DV += vol
            if amt_ok:
                DA += amt
        else:
            F += 1
            FV += vol
            if amt_ok:
                FA += amt
        valid += 1

    if valid < 1000:
        raise SystemExit('有效股票仅 %d 只，判定数据未就绪' % valid)
    if not (A and D and AV and DV):
        raise SystemExit('单边市（A=%d D=%d），跳过' % (A, D))
    if amt_bad > valid * 0.03:
        AA = DA = FA = 0
    return {
        'cnt': cnt, 'pages': pages, 'rows': len(rows), 'valid': valid,
        'bj': bj, 'skip': skip, 'bad_pages': bad,
        'A': A, 'D': D, 'F': F,
        'AV': round(AV), 'DV': round(DV), 'FV': round(FV),
        'AA': round(AA, 2), 'DA': round(DA, 2), 'FA': round(FA, 2),
        'lu': LU, 'ld': LD,
    }


EM_CLIST = ('https://push2.eastmoney.com/api/qt/clist/get?pn={p}&pz=100&po=1&np=1'
            '&fltt=2&invt=2&fid=f3&fs=m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23'
            '&fields=f2,f3,f5,f6,f12,f18')


def em_num(v):
    try:
        x = float(v)
        return x if math.isfinite(x) and x > 0 else 0.0
    except (TypeError, ValueError):
        return 0.0


def fetch_snapshot_em():
    """备用源：东财 clist 分页。海外 runner 上 datacenter-web / push2 同域已实测可达。
    字段：f2 现价 / f18 前收 / f5 成交量(手) / f6 成交额(元) / f12 代码。
    只在新浪主源不可用时使用；口径与 fetch_snapshot 逐位一致。"""
    rows, total, p = [], None, 1
    while True:
        u = EM_CLIST.format(p=p)
        raw = http(u, timeout=25, headers={'Referer': 'https://quote.eastmoney.com/'})
        j = json.loads(raw.decode('utf-8', 'replace'))
        d = (j or {}).get('data') or {}
        if total is None:
            total = int(d.get('total') or 0)
            if total < 1000:
                raise SystemExit('东财股票总数异常: %s' % total)
        diff = d.get('diff') or []
        if isinstance(diff, dict):
            diff = list(diff.values())
        if not diff:
            break
        rows.extend(diff)
        if len(rows) >= total or p > 80:
            break
        p += 1
    log('东财 clist: 总数 %d，抓到 %d 行 / %d 页' % (total or 0, len(rows), p))
    if len(rows) < (total or 0) * 0.9:
        raise SystemExit('东财快照行数不足 %d/%d' % (len(rows), total or 0))

    A = D = F = AV = DV = FV = AA = DA = FA = 0.0
    LU = LD = 0
    amt_bad = valid = bj = skip = 0
    for r in rows:
        sym = str(r.get('f12') or '')
        if sym.startswith('bj') or sym[:1] in ('4', '8', '9'):
            bj += 1
            continue
        trade = em_num(r.get('f2'))
        prev = em_num(r.get('f18'))
        vol = em_num(r.get('f5'))
        if not (trade and prev and vol):
            skip += 1
            continue
        diff = trade - prev
        lp = 0.20 if sym[:3] in ('300', '301', '688', '689') else 0.10
        if abs(trade - lim_px(prev, lp)) < 0.005:
            LU += 1
        elif abs(trade - lim_px(prev, -lp)) < 0.005:
            LD += 1
        amt = em_num(r.get('f6'))
        if not amt:
            amt_bad += 1
        if diff > 0:
            A += 1
            AV += vol
            AA += amt
        elif diff < 0:
            D += 1
            DV += vol
            DA += amt
        else:
            F += 1
            FV += vol
            FA += amt
        valid += 1
    if valid < 1000:
        raise SystemExit('东财有效股票仅 %d 只' % valid)
    if not (A and D and AV and DV):
        raise SystemExit('东财单边市（A=%d D=%d），跳过' % (A, D))
    if amt_bad > valid * 0.03:
        AA = DA = FA = 0.0
    return {
        'cnt': total or valid, 'pages': p, 'rows': len(rows), 'valid': valid,
        'bj': bj, 'skip': skip, 'bad_pages': 0,
        'A': A, 'D': D, 'F': F,
        'AV': round(AV), 'DV': round(DV), 'FV': round(FV),
        'AA': round(AA, 2), 'DA': round(DA, 2), 'FA': round(FA, 2),
        'lu': LU, 'ld': LD,
    }


def derive(A, D, F, AV, DV, AA, DA, FV=0):
    adr = A / D
    vb = AV / (AV + DV)                       # 量平衡：分母只有涨+跌
    v = adr * (1 - vb) / vb                   # TRIN
    tot = AV + DV + FV
    vr = (AV / tot) if tot > 0 else None      # 涨量率：分母含平盘
    red = A / (A + D + F) * 100 if (A + D + F) else None
    abl = (AA / (AA + DA)) if (AA > 0 and DA > 0) else None
    v_amt = (adr * (1 - abl) / abl) if abl else None
    return {'adr': adr, 'vb': vb, 'vr': vr, 'v': v, 'red': red, 'abl': abl, 'vAmt': v_amt}


def score_at(days, idx, win=60, need=20):
    """与页面 trinScoreAt 同式：近 60 日 adr 分位 +（vb−0.5）×40，clamp 0–100，不足 20 点不出分。"""
    cur = days[idx]
    if cur.get('adr') is None or cur.get('vb') is None:
        return None
    sub = [d['adr'] for d in days[max(0, idx - win + 1): idx + 1] if d.get('adr') is not None]
    if len(sub) < need:
        return None
    rank = sum(1 for x in sub if x <= cur['adr']) / len(sub) * 100
    adj = (cur['vb'] - 0.5) * 40
    return int(round(max(0.0, min(100.0, rank + adj))))


def cloud_get(url, tok):
    r = http(url + '/get/' + urllib.parse.quote(KEY, safe=''),
             headers={'Authorization': 'Bearer ' + tok}, timeout=30)
    j = json.loads(r.decode('utf-8', 'replace'))
    if 'error' in j:
        raise SystemExit('upstash 读失败: %s' % j['error'])
    if not j.get('result'):
        return None
    return json.loads(j['result'])


def cloud_set(url, tok, payload):
    body = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    r = http(url + '/set/' + urllib.parse.quote(KEY, safe=''), data=body, method='POST',
             headers={'Authorization': 'Bearer ' + tok, 'Content-Type': 'application/json'},
             timeout=45)
    j = json.loads(r.decode('utf-8', 'replace'))
    if 'error' in j:
        raise SystemExit('upstash 写失败: %s' % j['error'])
    return len(body)


def run(force=False, dry=False, check=False, only_date=None):
    now = datetime.now(TZ)
    today = now.strftime('%Y-%m-%d')
    rep = {'mode': 'check' if check else ('dry' if dry else 'push'),
           'now': now.strftime('%Y-%m-%d %H:%M:%S'), 'today': today}

    cal = index_last_day()
    last_day, close = cal[-1]
    rep['index_last_day'] = last_day
    rep['index_close'] = close
    log('上证指数最近交易日 %s（收 %.2f），北京时间 %s' % (last_day, close, now.strftime('%Y-%m-%d %H:%M')))

    # 交易日判定三源：腾讯快照时间戳 / 上证日K / 同花顺 last.js。
    # 海外 runner 上腾讯可能返回旧日期、日K 15:20 前常缺当天，所以「任一源明确给出今天」即算；
    # 三个源都不给今天时 target 退回最近交易日，云端已有该行会跳过，不会写假数据。
    stamp = spot_stamp()
    ths_day = ths_last_day()
    rep['spot_stamp'] = stamp
    rep['ths_last_day'] = ths_day
    src_days = [x for x in ((stamp or '')[:10], last_day, ths_day or '')
                if re.match(r'^\d{4}-\d{2}-\d{2}$', x)]
    is_trade = today in src_days
    log('交易日判定 腾讯=%s / 上证日K=%s / 同花顺=%s → 今天%s交易日'
        % ((stamp or 'n/a')[:10], last_day, ths_day or 'n/a', '' if is_trade else '不是'))

    target = only_date or (today if is_trade else last_day)
    if not check:
        if only_date and only_date != target:
            rep['ok'] = True
            rep['skipped'] = '指定日期 %s 不是可取的交易日（应为 %s），快照接口只能取当日' % (only_date, target)
            log(rep['skipped'])
            return rep
        manual = bool(only_date and only_date == target)   # --date 显式指定时放行时间检查
        if not is_trade and not manual:
            rep['ok'] = True
            rep['skipped'] = '今天 %s 不是交易日（行情时间戳 %s，最近交易日 %s）' % (
                today, stamp or 'n/a', last_day)
            log(rep['skipped'])
            return rep
        if now.strftime('%H:%M') < MIN_CLOCK and not manual:
            rep['ok'] = True
            rep['skipped'] = '现在 %s 早于 %s，可能是盘中，不写' % (now.strftime('%H:%M'), MIN_CLOCK)
            log(rep['skipped'])
            return rep

    url, tok = cfg()

    old = cloud_get(url, tok) or {}
    old_days = [d for d in (old.get('days') or []) if d.get('d')]
    has_today = any(d['d'] == target for d in old_days)
    # 老行（v1.98 之前写的）没有 lu/ld，遇到这种就重写一次，免得涨跌停图缺这一天
    today_row = next((d for d in old_days if d['d'] == target), None)
    lacks_lim = bool(today_row) and (today_row.get('lu') is None or today_row.get('ld') is None)
    rep['lacks_lim'] = lacks_lim
    rep['cloud_days_before'] = len(old_days)
    rep['cloud_last_before'] = old_days[-1]['d'] if old_days else None
    log('云端现有 %d 天（%s ~ %s），含今天=%s'
        % (len(old_days), old_days[0]['d'] if old_days else '-',
           old_days[-1]['d'] if old_days else '-', has_today))

    if check:
        rep['ok'] = True
        rep['has_target_day'] = has_today
        return rep

    if has_today and not force and not lacks_lim:
        rep['ok'] = True
        rep['skipped'] = '云端已有 %s，跳过（--force 可重写）' % target
        log(rep['skipped'])
        return rep
    if has_today and lacks_lim:
        log('云端 %s 缺涨跌停字段，本轮补写' % target)

    try:
        s = fetch_snapshot()
        s['src'] = 'sina'
    except (Exception, SystemExit) as e:
        # fetch_snapshot 内部用 SystemExit 报「数据不完整」，它不是 Exception 子类，
        # 只写 except Exception 会让脚本直接退出、兜底源永远不触发。
        log('新浪全 A 快照不可用（%s）→ 改走东财 clist' % e)
        s = fetch_snapshot_em()
        s['src'] = 'eastmoney'
    rep['snap_src'] = s.get('src')
    dr = derive(s['A'], s['D'], s['F'], s['AV'], s['DV'], s['AA'], s['DA'], s['FV'])
    ms = int(time.time() * 1000)
    amt_tot = s['AA'] + s['DA'] + s['FA']
    ab = round(s['AA'] / amt_tot * 100, 2) if (amt_tot > 0 and s['AA'] > 0) else None
    row = {'d': target, 't': ms, 'v': dr['v'], 'adr': dr['adr'], 'vb': dr['vb'],
           'vr': dr['vr'], 'A': s['A'], 'D': s['D'], 'F': s['F'],
           'red': dr['red'], 'lu': s['lu'], 'ld': s['ld'], 'score': None,
           'ab': ab}       # 涨额比 = 上涨股成交额 ÷ 全市场总成交额 ×100

    days = [d for d in old_days if d['d'] != target]
    days.append(row)
    days.sort(key=lambda x: x['d'])
    days = days[-KEEP:]
    idx = len(days) - 1
    row['score'] = score_at(days, idx)

    snap = dict(s)
    snap.update({'day': target, 'ts': ms, 'v': dr['v'], 'trin': dr['v'], 'adr': dr['adr'],
                 'vb': dr['vb'], 'vr': dr['vr'], 'abl': dr['abl'], 'vAmt': dr['vAmt'],
                 'red': dr['red'], 'ab': ab, 'lu': s['lu'], 'ld': s['ld']})
    payload = {'v': 1, 'ts': ms, 'day': target, 'days': days, 'snap': snap}

    log('当日: A=%d D=%d F=%d  涨家占比 %.1f%%'
        % (s['A'], s['D'], s['F'], dr['red'] or 0))
    log('      涨跌停: 涨停 %d 家 / 跌停 %d 家（比值 %.2f）'
        % (s['lu'], s['ld'], (s['lu'] + 1.0) / (s['ld'] + 1.0)))
    log('      adr=%.4f vb=%.4f(%.2f%%) vr=%.4f RedTRIN=%.4f 额平衡=%s'
        % (dr['adr'], dr['vb'], dr['vb'] * 100, dr['vr'] or 0, dr['v'],
           ('%.4f' % dr['abl']) if dr['abl'] else 'n/a'))
    log('      评分=%s  云端合并后 %d 天（%s ~ %s）'
        % (row['score'], len(days), days[0]['d'], days[-1]['d']))

    rep.update({'ok': True, 'A': s['A'], 'D': s['D'], 'F': s['F'],
                'lu': s['lu'], 'ld': s['ld'],
                'adr': round(dr['adr'], 4), 'vb': round(dr['vb'], 4),
                'vr': (round(dr['vr'], 4) if dr['vr'] else None),
                'trin': round(dr['v'], 4), 'score': row['score'],
                'cloud_days_after': len(days),
                'cloud_first': days[0]['d'], 'cloud_last': days[-1]['d']})

    if dry:
        rep['dry'] = True
        log('干跑：未写入')
        return rep

    n = cloud_set(url, tok, payload)
    rep['bytes'] = n
    log('已写入 breadth:latest，%d 字节' % n)

    back = cloud_get(url, tok)
    if back and (back.get('days') or []) and back['days'][-1]['d'] == target:
        rep['verify'] = 'ok: 回读 %s / %d 天' % (back['days'][-1]['d'], len(back['days']))
    else:
        rep['verify'] = 'mismatch'
        rep['ok'] = False
    log('回读校验: ' + rep['verify'])
    return rep


def handler(event=None, context=None):
    """云函数入口（腾讯云 SCF / 其他平台通用）。

    SCF 处理程序填 index.main_handler；event 是定时触发器给的
    {"Type":"Timer","TriggerName":..,"Time":..}，这里不需要用到。
    """
    try:
        ev = event if isinstance(event, dict) else {}
        rep = run(force=bool(ev.get('force')), dry=bool(ev.get('dry')), check=bool(ev.get('check')))
        log(json.dumps(rep, ensure_ascii=False))
        return {'statusCode': 200, 'body': json.dumps(rep, ensure_ascii=False)}
    except SystemExit as e:
        log('中止: %s' % e)
        return {'statusCode': 500, 'body': str(e)}
    except Exception as e:
        log('异常: %s: %s' % (type(e).__name__, e))
        return {'statusCode': 500, 'body': '%s: %s' % (type(e).__name__, e)}


main_handler = handler          # 腾讯云 SCF 默认入口名


def main(argv):
    force = '--force' in argv
    dry = '--dry' in argv
    check = '--check' in argv
    only = None
    if '--date' in argv:
        i = argv.index('--date')
        if i + 1 < len(argv):
            only = argv[i + 1]
    rep = run(force=force, dry=dry, check=check, only_date=only)
    log(json.dumps(rep, ensure_ascii=False))
    if rep.get('ok') is False:
        sys.exit(1)


if __name__ == '__main__':
    main(sys.argv[1:])
