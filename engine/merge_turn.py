# -*- coding: utf-8 -*-
"""把 gen_turn_hist.py 产出的 _turn_hist.json 合并进云端 turn:hist。

为什么要单独一个脚本：gen_turn_hist.py 只负责抓同花顺、落一份本地 JSON，
它不知道云端的 payload 形状（本机是 scheduler.py 里的 _turn_chain 替它写的）。
搬到 GitHub Actions 后没有 scheduler，所以把那段逻辑原样搬到这里。

合并口径与 scheduler._turn_chain 完全一致：
  · 以日期为键，同一天以本次抓到的为准（交易所可能修订）
  · 只保留最后 250 行
  · 合并后不足 60 行就拒绝写入（防止抓取出错时把云端削短）
"""
import io
import json
import os
import sys
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, '_turn_hist.json')
KEY = 'turn:hist'
KEEP = 250
MIN = 60


def cred():
    u = (os.environ.get('UPSTASH_REDIS_REST_URL') or os.environ.get('UPSTASH_URL') or '').strip()
    t = (os.environ.get('UPSTASH_REDIS_REST_TOKEN') or os.environ.get('UPSTASH_TOKEN') or '').strip()
    if not (u and t):
        raise SystemExit('缺少 UPSTASH_REDIS_REST_URL / UPSTASH_REDIS_REST_TOKEN')
    return u.rstrip('/'), t


def kv_get(url, tok):
    r = urllib.request.Request(url + '/get/' + urllib.parse.quote(KEY, safe=''),
                               headers={'Authorization': 'Bearer ' + tok})
    j = json.loads(urllib.request.urlopen(r, timeout=20).read().decode('utf-8'))
    if not j.get('result'):
        return None
    try:
        return json.loads(j['result'])
    except Exception:
        return None


def kv_set(url, tok, payload):
    body = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    r = urllib.request.Request(url + '/set/' + urllib.parse.quote(KEY, safe=''),
                               data=body, method='POST',
                               headers={'Authorization': 'Bearer ' + tok,
                                        'Content-Type': 'text/plain'})
    return urllib.request.urlopen(r, timeout=20).read().decode('utf-8')


def main():
    if not os.path.exists(SRC):
        raise SystemExit('找不到 %s（gen_turn_hist.py 没产出？）' % SRC)
    rows = json.loads(io.open(SRC, 'r', encoding='utf-8').read())
    if not rows:
        raise SystemExit('_turn_hist.json 是空的')

    url, tok = cred()
    try:
        cur = kv_get(url, tok)
    except Exception as e:
        raise SystemExit('读云端失败，一个字都不写：%s' % e)   # 与红线一致：读不到就不写

    base = {}
    for r in ((cur or {}).get('rows') or []):
        if isinstance(r, list) and len(r) >= 3:
            try:
                base[str(r[0])] = [str(r[0]), float(r[1]), float(r[2])]
            except Exception:
                pass
    before = len(base)
    for r in rows:
        base[str(r[0])] = [str(r[0]), float(r[1]), float(r[2])]

    merged = [base[k] for k in sorted(base)][-KEEP:]
    if len(merged) < MIN:
        raise SystemExit('合并后只有 %d 行 < %d，拒绝写入' % (len(merged), MIN))

    if '--dry' in sys.argv:
        print('dry：合并后 %d 行（云端原有 %d，本次 %d），末日 %s，不写云端'
              % (len(merged), before, len(rows), merged[-1][0]))
        return

    kv_set(url, tok, {'v': 1, 'ts': int(time.time() * 1000),
                      'day': merged[-1][0], 'rows': merged})
    back = kv_get(url, tok) or {}
    br = back.get('rows') or []
    last = br[-1] if br else ['?', 0, 0]
    print('turn:hist 写入 %d 行（云端原有 %d，本次 %d），回读末日 %s = 沪 %.1f 深 %.1f 总 %.1f'
          % (len(merged), before, len(rows), last[0], last[1], last[2], last[1] + last[2]))


if __name__ == '__main__':
    main()
