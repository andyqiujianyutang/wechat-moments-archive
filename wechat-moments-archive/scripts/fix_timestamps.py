"""基于抓取顺序单调性与 OCR 容错，修复 posts.json 中被误解析的时间戳。

核心依据：
- 按 detail_img 的原始抓取编号 cap_id 升序，朋友圈真实时间严格递减（1005 条干净时间 0 逆序验证）。
- 年份 OCR 误识 token 可归一化（巧/S→5，m→01，分隔符→1）。
- 51 条 ts_raw 为空的帖子，其主时间戳实际被整页 OCR 写入 comment 的首个独立时间行。
"""
import argparse
import atomic_io
import csv
import datetime as dt
import json
import os
import re
import sys
from collections import Counter

WEEK_CN = ['一', '二', '三', '四', '五', '六', '日']

# 显式映射：观测到的 43 种年份 token -> 4 位年份
YEAR_TOKEN_MAP = {
    '2026': 2026, '202S': 2025, '2024': 2024, '2021': 2021,
    '2m4': 2014, '2022': 2022, '2014': 2014, '20、巧': 2015,
    '2016': 2016, '20巧': 2015, '2023': 2023, '2015': 2015,
    '2018': 2018, '20．巧': 2015, '2017': 2017, '2019': 2019,
    '2020': 2020, '2m6': 2016, '20、14': 2014, '2013': 2013,
    '201S': 2015, '20、15': 2015, "202'1": 2021, '20．16': 2016,
    '2025': 2025, '20、17': 2017, '20、16': 2016, "20'16": 2016,
    '2m8': 2018, '2m9': 2019, '20．15': 2015, '20．19': 2019,
    '2m7': 2017, '20．18': 2018, '20．13': 2013, '20、13': 2013,
    "20'巧": 2015, '20、18': 2018, "20'19": 2019, '202:1': 2021,
    '20．14': 2014,
}


def norm_year_token(tok, max_year=None):
    """把 OCR 年份 token 归一为 4 位整数；失败返回 None。"""
    max_year = max_year or (dt.date.today().year + 1)
    s = re.sub(r'\s+', '', tok)
    if s in YEAR_TOKEN_MAP:
        return YEAR_TOKEN_MAP[s]
    # 通用规则
    s = s.replace('巧', '5').replace('S', '5').replace('s', '5')
    s = s.replace(']', '1').replace('、', '1').replace('．', '1')
    s = s.replace('.', '1').replace("'", '1').replace('|', '1').replace('，', '1')
    m = re.match(r'^2m(\d)$', s)
    if m:
        y = 2000 + int('1' + m.group(1))
        return y if 2010 <= y <= max_year else None
    if len(s) == 5 and s.startswith('2021'):
        return 2021
    if re.fullmatch(r'\d{4}', s):
        y = int(s)
        return y if 2000 <= y <= max_year else None
    return None


def normalize_time_tail(s):
    """归一化 '日' 之后的时间串，返回 (hh, mm) 或 None。"""
    s = s.replace('巧', '15').replace(']', '1')
    s = s.replace('O', '0').replace('o', '0').replace('I', '1').replace('l', '1')
    s = s.replace('住', '2').replace('在', '2')
    s = (s.replace('：', ':').replace('．', ':').replace('、', ':')
          .replace('。', ':').replace('，', ':').replace('；', ':')
          .replace('·', ':').replace('℃', ':').replace('之', ':'))
    s = re.sub(r'\s+', '', s)
    # 仅取时间起始的连续数字/分隔符片段，避免吞入后面的公众号或评论文字
    lead = re.match(r'^[\d:．。、，·℃之巧\]OoIl住在了]+', s)
    seg = lead.group(0) if lead else ''
    digits = re.sub(r'\D', '', seg)
    if len(digits) >= 4:
        hh, mm = int(digits[:2]), int(digits[2:4])
    elif len(digits) == 3:
        hh, mm = int(digits[0]), int(digits[1:3])
    else:
        return None
    if 0 <= hh <= 23 and 0 <= mm <= 59:
        return hh, mm
    return None


def parse_ocr_ts(raw, archive_date, allow_relative=True):
    """解析含 OCR 噪声的中文日期串，返回 datetime 或 None。"""
    if not raw:
        return None
    s = raw.strip()
    if '回复' in s:
        return None
    # 归一化：数字间空格、年后的误识分隔符、' ] ]' 月份等
    s = re.sub(r'(?<=\d)\s+(?=\d)', '', s)
    s = re.sub(r'(?<=年)\s*[、\'．.,:：]\s*', '', s)
    s = re.sub(r'(?<=年)\s*\] ?\]', '11', s)
    s = re.sub(r"\s*'\s*", '', s)
    # 取第一个 (可选年份)年 月 日 结构
    m = re.search(r'(?:(.{1,14}?)\s*年)?\s*(\d{1,2}|/|巧|\])\s*月\s*(\d{1,2}|巧|1\s*5)\s*日\s*(.{0,24})', s)
    if not m:
        if allow_relative:
            m2 = re.match(r'^\s*(今天|昨天)\s*(\d{1,2})\s*[:：]\s*(\d{2})', s)
            if m2:
                w, hh, mm = m2.group(1), int(m2.group(2)), int(m2.group(3))
                base = archive_date if w == '今天' else archive_date - dt.timedelta(days=1)
                return dt.datetime(base.year, base.month, base.day, hh, mm)
            m3 = re.match(r'^\s*(\d{1,2})\s*[:：]\s*(\d{2})', s)
            if m3:
                return dt.datetime(archive_date.year, archive_date.month, archive_date.day,
                                   int(m3.group(1)), int(m3.group(2)))
        return None
    ytok, mo_s, d_s, tail = m.group(1), m.group(2), m.group(3), m.group(4)
    if ytok is None:
        return None  # 缺年份一律需人工确认，禁止用 archive_date.year 静默兜底
    y = norm_year_token(ytok, archive_date.year + 1)
    if y is None:
        return None
    mo_s = mo_s.strip()
    if mo_s == '/':
        return None  # 月份完全误识，交给邻近单调插值
    try:
        mo = int(mo_s)
    except ValueError:
        return None
    d_s = re.sub(r'\s+', '', d_s).replace("'", '').replace('巧', '15').replace('1 5', '15')
    try:
        dd = int(d_s)
    except ValueError:
        return None
    tm = normalize_time_tail(tail)
    if tm is None:
        return None
    hh, mm = tm
    try:
        return dt.datetime(y, mo, dd, hh, mm)
    except ValueError:
        return None


def cap_id_of(post):
    m = re.search(r'post_(\d+)', post.get('detail_img') or '')
    return int(m.group(1)) if m else 10 ** 9


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--archive-dir', required=True)
    ap.add_argument('--overrides', default=None,
                    help='目视核对覆写 JSON：{"manual_by_cap": {}, "manual_by_old_id": {}, "drop_old_ids": []}')
    ap.add_argument('--report', default=None, help='时间返工报告路径（默认 <archive-dir>/timefix_report.json）')
    ap.add_argument('--dry-run', action='store_true')
    args = ap.parse_args()

    ov = json.load(open(args.overrides, encoding='utf-8')) if args.overrides else {}
    MANUAL_BY_CAP = {int(k): v for k, v in (ov.get('manual_by_cap') or {}).items()}
    MANUAL_BY_OLD_ID = {int(k): v for k, v in (ov.get('manual_by_old_id') or {}).items()}
    DROP_OLD_IDS = {int(x) for x in (ov.get('drop_old_ids') or [])}
    root = args.archive_dir
    data = json.load(open(os.path.join(root, 'posts.json'), encoding='utf-8'))
    posts = data['posts']
    archive_date = dt.date.fromisoformat(data['archive_date'])
    raw_before = {p['id']: p.get('datetime') for p in posts}

    # 初始化候选与来源
    cands = {}
    for p in posts:
        pid = p['id']
        c = parse_ocr_ts(p.get('ts_raw') or '', archive_date)
        src = 'ts_raw' if c else ''
        # 对 ts_raw 为空或疑似评论污染的帖子，尝试从 comment 中找首个独立时间行
        if not c or '回复' in (p.get('ts_raw') or '') or p.get('ts_estimated'):
            for ln in (p.get('comment') or '').split('\n'):
                ln = ln.strip()
                if not ln:
                    continue
                if re.search(r'(回复|公众号|@|：|:)', ln) and not re.match(r'^\s*(20|2m)', ln):
                    continue
                cc = parse_ocr_ts(ln, archive_date, allow_relative=False)
                if cc:
                    c = cc
                    src = 'comment_line'
                    break
        cands[pid] = (c, src)

    # 应用目视确认的精确值
    for p in posts:
        cap = cap_id_of(p)
        manual = MANUAL_BY_CAP.get(cap) or MANUAL_BY_OLD_ID.get(p['id'])
        if manual:
            cands[p['id']] = (dt.datetime.strptime(manual, '%Y-%m-%d %H:%M'), 'manual_visual')

    by_cap = sorted(posts, key=lambda p: cap_id_of(p))
    # 单调性校验：cap_id 升序 => 时间递减（排除待删除重复帖）
    last, last_info, viol = None, None, []
    for p in by_cap:
        if p['id'] in DROP_OLD_IDS:
            continue
        c, src = cands[p['id']]
        if c is None:
            continue
        if last is not None and c > last:
            viol.append((cap_id_of(p), p['id'], last, last_info, c, src, p.get('ts_raw')))
        else:
            last = c
            last_info = (cap_id_of(p), p['id'], src)

    unresolved = [p for p in posts if p['id'] not in DROP_OLD_IDS and cands[p['id']][0] is None]
    print('总帖数:', len(posts), '可解析:', len(posts) - len(unresolved) - len(DROP_OLD_IDS),
          '未解析:', len(unresolved), '单调违例:', len(viol), '待去重:', len(DROP_OLD_IDS))
    print('来源分布:', Counter(s for _, s in cands.values()))
    print('年份分布:', Counter(c.year for c, _ in cands.values() if c))
    for v in viol[:20]:
        print('  VIOLATION cap', v[0], 'id', v[1], 'prev', v[2], v[3], '->', v[4], v[5], repr(v[6])[:60])
    for p in unresolved[:20]:
        print('  UNRESOLVED cap', cap_id_of(p), 'id', p['id'], repr(p.get('ts_raw'))[:60])

    if args.dry_run:
        return
    if viol or unresolved:
        raise SystemExit('存在未解析或单调违例，拒绝写入')

    # 备份原 posts.json
    backup = os.path.join(root, 'posts_pre_timefix.json')
    if not os.path.exists(backup):
        with open(os.path.join(root, 'posts.json'), 'rb') as fi, open(backup, 'wb') as fo:
            fo.write(fi.read())

    changes = []
    keep = [p for p in posts if p['id'] not in DROP_OLD_IDS]
    for p in keep:
        c, src = cands[p['id']]
        old_dt = raw_before.get(p['id'])
        if p.get('ts_estimated') and not p.get('ts_raw'):
            # 保留恢复出的原始时间串作为溯源
            for ln in (p.get('comment') or '').split('\n'):
                ln = ln.strip()
                if ln and parse_ocr_ts(ln, archive_date, allow_relative=False):
                    p['ts_raw_recovered'] = ln
                    break
        p.pop('ts_estimated', None)
        s = c.strftime('%Y-%m-%d %H:%M')
        p['datetime'] = s
        p['date'] = c.strftime('%Y-%m-%d')
        p['time'] = c.strftime('%H:%M')
        p['weekday'] = '星期' + WEEK_CN[c.weekday()]
        if src != 'ts_raw':
            p['ts_source'] = src
        if old_dt != s:
            changes.append({'old_id': p['id'], 'cap_id': cap_id_of(p),
                            'old': old_dt, 'new': s, 'source': src,
                            'ts_raw': (p.get('ts_raw') or '')[:80]})

    # 先按 cap_id 升序排（同级时间并列时保留抓取先后），再按 datetime 降序稳定排序
    keep.sort(key=lambda p: cap_id_of(p))
    keep.sort(key=lambda p: p['datetime'], reverse=True)
    for i, p in enumerate(keep):
        p['id'] = i

    inv = sum(1 for a, b in zip(keep, keep[1:]) if a['datetime'] < b['datetime'])
    data['posts'] = keep
    data['generated_at'] = dt.datetime.now().isoformat(timespec='seconds')
    data['stats'] = {
        'posts': len(keep),
        'raw_captures': len(posts),
        'duplicates_removed': len(posts) - len(keep),
        'with_datetime': len(keep),
        'estimated_datetime': 0,
        'datetime_inversions': inv,
        'date_range': [keep[-1]['date'], keep[0]['date']],
        'year_distribution': dict(sorted(Counter(p['date'][:4] for p in keep).items())),
        'timefix_applied': True,
        'timefix_changed_posts': len(changes),
    }
    atomic_io.atomic_write_json(os.path.join(root, 'posts.json'), data)
    report_path = args.report or os.path.join(root, 'timefix_report.json')
    atomic_io.atomic_write_json(report_path, {'stats': data['stats'], 'changes': changes})
    print('已写入 posts.json；修改帖子:', len(changes), '统计:', data['stats'], '报告:', report_path)


if __name__ == '__main__':
    main()
