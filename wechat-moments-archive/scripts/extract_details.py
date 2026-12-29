"""将采集到的详情分片拼接、OCR 并生成标准 posts.json + 详情图 + 媒体参考裁剪。
用法：
  python extract_details.py --capture-dir <capture_out> --out <archive_dir> --owner <好友名> --archive-date 2026-12-26
输出契约（后续 match_originals.py / grid_cell_match.py / render_archive.py 直接消费，不要手工改文件名）：
  posts.json: {"owner": ..., "archive_date": ..., "stats": ..., "posts": [{id, datetime, date, time, weekday,
               ts_raw, source, comment, media, detail_img, detail_md5, duplicate_of, ts_y, media_top_hint, ...}]}
  details/post_XXXX.png：无损详情整图或 SAD 重叠拼接长图
  images/post_XXXX_media.jpg：媒体参考裁剪（仅用于原图匹配，不作为最终原图交付）

本版针对 Windows.Media.Ocr 与高分屏逻辑缩放实测改进：
- detail_box 应按 100% 版面像素比例抓取（200% 屏由 collect_details_v2.py 抓物理后 0.5 LANCZOS 降采样到约 1150px 宽）。
- 时间戳文字带高度可能只有 11px（默认 12 下限会漏掉），tbands 下限放宽到 9。
- name_band 用「左缘对齐 x_left」识别作者名字带，避免把居中的“详情”标题带当成名字带导致 top_cut 过低、正文混入昵称。
- 主时间戳在名字带下方**自顶向下**找第一个能解析为日期的带（作者自评卡在主帖下方还有自评时间，自底向上会误选自评时间）。
- 正文用多路互补 OCR：整页原生 1x + 单行字带紧贴裁剪 1.6x / 2.5x LANCZOS（整页大留白图会漏掉 2-6 字短评论；二值化会毁掉字形不可用）。
- 蓝色定位链接文字（暗像素 B-R 均值 > 18）从正文与媒体参考框中排除；日志按 id 去重，补抓的 ok 记录覆盖旧失败占位。
"""
import argparse
import glob
import hashlib
import json
import os
import re
import shutil
import uuid
from datetime import date, datetime, timedelta
import numpy as np
from PIL import Image

from win_ocr import OCRServer

WEEK_CN = ['一', '二', '三', '四', '五', '六', '日']


def get_bands(arr, x_lo=40, x_hi=None):
    if x_hi is None:
        x_hi = arr.shape[1] - 80
    sub = arr[:, x_lo:x_hi]
    nonw = sub.min(axis=2) < 235
    occ = nonw.sum(axis=1) >= 5
    runs, s = [], None
    for i, v in enumerate(occ):
        if v and s is None:
            s = i
        elif not v and s is not None:
            runs.append([s, i]); s = None
    if s is not None:
        runs.append([s, len(occ)])
    merged = []
    for r in runs:
        if merged and r[0] - merged[-1][1] <= 5:
            merged[-1][1] = r[1]
        else:
            merged.append(r)
    return merged


def find_overlap_offset(prev_pil, next_pil):
    a = np.asarray(prev_pil.convert('L'), dtype=np.float32)
    b = np.asarray(next_pil.convert('L'), dtype=np.float32)
    best_std, ty = -1.0, prev_pil.height - 320
    for cand_y in range(max(100, prev_pil.height - 550), prev_pil.height - 180, 30):
        s = a[cand_y:cand_y + 150, 40:a.shape[1] - 60].std()
        if s > best_std:
            best_std, ty = s, cand_y
    th = 150
    tpl = a[ty:ty + th, 40:a.shape[1] - 60]
    best_s, best_cy = 1e9, 0
    for cy in range(10, b.shape[0] - th, 2):
        sad = float(np.abs(b[cy:cy + th:2, 40:b.shape[1] - 60:2] - tpl[::2, ::2]).mean())
        if sad < best_s:
            best_s, best_cy = sad, cy
    for cy in range(max(0, best_cy - 3), min(b.shape[0] - th, best_cy + 4)):
        sad = float(np.abs(b[cy:cy + th, 40:b.shape[1] - 60] - tpl).mean())
        if sad < best_s:
            best_s, best_cy = sad, cy
    off = ty - best_cy
    ok = (50 <= off <= prev_pil.height - 40 and best_s < 8.0)
    return (off if ok else None), best_s


def stitch_parts(part_paths, out_path):
    ims = [Image.open(p).convert('RGB') for p in part_paths]
    cur = ims[0]
    for nxt in ims[1:]:
        a_arr = np.asarray(cur, dtype=np.int16)
        b_arr = np.asarray(nxt, dtype=np.int16)
        if abs(a_arr.shape[0] - b_arr.shape[0]) < 5 and float(np.abs(a_arr - b_arr).mean()) < 3.0:
            continue
        off, _sad = find_overlap_offset(cur, nxt)
        if off is None:
            continue  # 重叠不确定时宁可少拼，绝不把整张重复拼上去
        H = max(cur.height, off + nxt.height)
        canvas = Image.new('RGB', (cur.width, H), 'white')
        canvas.paste(cur, (0, 0))
        canvas.paste(nxt, (0, off))
        cur = canvas
    cur.save(out_path, dpi=(96, 96))
    return cur


def normalize_ts(raw):
    s = re.sub(r'\s+', ' ', raw).strip()
    s = s.replace('℃', ':').replace('：', ':')
    s = re.sub(r'\s*:\s*', ':', s)
    s = re.sub(r'(?<=\d)\s+(?=\d)', '', s)
    for wrong in ('礻见频号', '礻賜页号', '视步页号', '礻页号', '见页号'):
        s = s.replace(wrong, '视频号')
    if '视频号' not in s and '频号' in s:
        s = s.replace('频号', '视频号')
    return s.strip()


def parse_ts_robust(raw, archive_date):
    """对 OCR 把 15:56 误读为 '1，S6'/'1之14' 等情况的容错解析（仅在标准 ts_to_iso 失败后兜底）。
    严格规则：年份位数异常或缺失一律返回“需人工确认”，**绝不用 archive_date.year 静默替换**，
    以免生成看似合法的错误时间（如 '202年12月26日15:56' 被写成 2026-12-26 15:56）。
    """
    s = re.sub(r'\s+', '', raw.strip())
    s = (s.replace('℃', ':').replace('：', ':').replace('之', ':')
         .replace('，', ':').replace('；', ':').replace(';', ':'))
    if re.search(r'(?<!\d)\d{1,3}年', s) or re.search(r'(?<!\d)\d{5,}年', s):
        return None, None, '需人工确认：年份位数异常'
    m = re.search(r'(\d{4})年(\d{1,2})月(\d{1,2})日(.*)$', s)
    if not m:
        return None, None, '需人工确认：缺少年份，禁止用归档年份兜底'
    y, mo, d, tail = int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(4)
    trans = str.maketrans({'S': '5', 's': '5', 'O': '0', 'o': '0', 'I': '1', 'l': '1', '|': '1', 'B': '8'})
    tail_c = tail.translate(trans)
    m2 = re.search(r'(\d{1,2})\s*[:.]\s*(\d{1,2})', tail_c)
    if m2:
        hh, mm = int(m2.group(1)), int(m2.group(2))
    else:
        digits = re.sub(r'\D', '', tail_c)
        if len(digits) >= 4:
            hh, mm = int(digits[-4:-2]), int(digits[-2:])
        else:
            return None, None, ''
    try:
        dt_obj = datetime(y, mo, d, hh, mm)
    except ValueError:
        return None, None, '需人工确认：日期或时间数值非法'
    dt = dt_obj.strftime('%Y-%m-%d %H:%M')
    return dt, f'{hh:02d}:{mm:02d}', ''


def ts_to_iso(ts_norm, archive_date):
    s = ts_norm.replace('℃', ':').replace('：', ':')
    s = re.sub(r'(?<=\d)\s*:\s*(\d{1,2})\b', lambda m: f':{int(m.group(1)):02d}', s)
    compact = re.sub(r'\s+', '', s).replace('℃', ':')
    compact = re.sub(r'(?<=\d)[Oo](?=\d)', '0', compact)
    if re.search(r'(?<!\d)\d{1,3}年', compact) or re.search(r'(?<!\d)\d{5,}年', compact):
        return None, None, '需人工确认：年份位数异常'
    m = re.match(r'^(\d{4})年(\d{1,2})月(\d{1,2})日(\d{1,2}):(\d{2})(.*)$', compact)
    if m:
        y, mo, d, hh, mm, rest = m.groups()
        try:
            datetime(int(y), int(mo), int(d), int(hh), int(mm))
        except ValueError:
            return None, None, '需人工确认：日期或时间数值非法'
        return f'{y}-{int(mo):02d}-{int(d):02d} {int(hh):02d}:{int(mm):02d}', f'{int(hh):02d}:{int(mm):02d}', rest.strip()
    m = re.match(r'^(\d{1,2})月(\d{1,2})日(\d{1,2}):(\d{2})(.*)$', compact)
    if m:
        return None, None, '需人工确认：缺少年份，禁止用归档年份兜底'
    m = re.match(r'^(今天|昨天)(\d{1,2}):(\d{2})(.*)$', compact)
    if m:
        which, hh, mm, rest = m.groups()
        dt = archive_date if which == '今天' else archive_date - timedelta(days=1)
        return f'{dt.isoformat()} {int(hh):02d}:{int(mm):02d}', f'{int(hh):02d}:{int(mm):02d}', rest.strip()
    m = re.match(r'^(\d{1,2}):(\d{1,2})(.*)$', compact)
    if m:
        hh, mm, rest = m.groups()
        return f'{archive_date.isoformat()} {int(hh):02d}:{int(mm):02d}', f'{int(hh):02d}:{int(mm):02d}', rest.strip()
    return None, None, None


def clean_comment_text(comment):
    comment = ''.join(ch for ch in comment if ch in ('\n', '\t') or ord(ch) >= 32)
    comment = re.sub(r'\s+([，。！？、；：）】])', r'\1', comment)
    comment = re.sub(r'([（【])\s+', r'\1', comment)
    comment = comment.replace('扌巴', '把').replace('亻十么', '什么').replace('大东白', '大东北').replace('亻尔', '你')
    comment = re.sub(r'\n{3,}', '\n\n', comment)
    return comment.strip()


def ocr_crop_upscaled(im, box, scale, work_dir, ocr_srv):
    c = im.crop(box)
    if abs(scale - 1.0) > 1e-6:
        c = c.resize((max(1, int(round(c.width * scale))), max(1, int(round(c.height * scale)))), Image.LANCZOS)
    p = os.path.join(work_dir, f'crop_{uuid.uuid4().hex[:8]}.png')
    c.save(p, dpi=(96, 96))
    try:
        d = ocr_srv.ocr(p)
    finally:
        try:
            os.remove(p)
        except OSError:
            pass
    out = []
    for l in d.get('lines', []):
        nl = dict(l)
        nl['x'] = box[0] + l['x'] / scale
        nl['y'] = box[1] + l['y'] / scale
        nl['w'] = l['w'] / scale
        nl['h'] = l['h'] / scale
        out.append(nl)
    return out


def is_blue_location_band(arr, b, x_left, H):
    """纯蓝定位链接文字带：暗像素中蓝像素(B-R>40)占比通常 >55%；
    普通黑字评论末尾带蓝色 emoji（如雪花）时蓝像素占比仅 ~25-30%，不会误判。"""
    reg = arr[max(0, b[0] - 2):min(H, b[1] + 2), max(0, x_left - 6):x_left + 380]
    if reg.size == 0:
        return False
    dark = reg[reg.mean(axis=2) < 205]
    if len(dark) == 0:
        return False
    blue_frac = float(((dark[:, 2].astype(float) - dark[:, 0].astype(float)) > 40).mean())
    return blue_frac >= 0.45 and float((dark[:, 2].astype(float) - dark[:, 0].astype(float)).mean()) > 18


def extract_one(stitched_im, ts_work_dir, ocr_srv, archive_date):
    arr = np.asarray(stitched_im, dtype=np.int16)
    H, W = stitched_im.height, stitched_im.width
    x_left = max(10, int(W * 0.14))   # 约 161（1150 宽详情框），文字左缘约 163
    x_right = int(W * 0.94)
    # 分带右界限制在 x_left+38%W，避开右侧 x≈600 处的 '...' 灰色胶囊产生干扰带
    bands = get_bands(arr, x_lo=x_left - 4, x_hi=min(x_right - 20, x_left + int(W * 0.38)))
    tbands = [b for b in bands if 9 <= b[1] - b[0] <= 44]

    def band_left_x(b):
        # 排除左侧头像实心右缘（列暗像素占比近 100%）：只取笔画列（4% < 暗占比 < 85%）
        x_lo_b = max(0, x_left - 16)
        sub = arr[b[0]:b[1], x_lo_b:x_left + 500]
        darkfrac = (sub.min(axis=2) < 235).mean(axis=0)
        cols = np.where((darkfrac > 0.04) & (darkfrac < 0.85))[0]
        return int(x_lo_b + cols[0]) if len(cols) else x_left

    # 作者名字带：左缘紧贴 x_left（居中的“详情”标题带左缘在 W/2 附近，会被此条件排除）
    name_band = next((b for b in tbands if 20 <= b[0] <= 350 and abs(band_left_x(b) - x_left) <= 15), None)
    name_top_cut = (name_band[1] + 3) if name_band else max(100, int(H * 0.13))

    # 主时间戳：名字带下方自顶向下找第一个解析成功的带（避免选到下方作者自评卡里的时间）
    ts_band, ts_norm, iso_dt, time_str, source, ts_review = None, '', None, '', '', ''
    ts_min_y = (name_band[1] + 30) if name_band else int(H * 0.15)
    for cand in tbands:
        if cand[0] < ts_min_y:
            continue
        b0, b1 = max(0, cand[0] - 10), min(H, cand[1] + 10)
        for scale in (2.2, 2.6):
            ls = ocr_crop_upscaled(stitched_im, (max(0, x_left - 14), b0, x_right, b1), scale, ts_work_dir, ocr_srv)
            ls = sorted(ls, key=lambda l: (round(l['y'] / (30 * scale)), l['x']))
            if ls and (ls[0]['x'] - max(0, x_left - 14)) > 65:
                continue
            cand_ts = normalize_ts(' '.join(l['text'] for l in ls))
            if not cand_ts:
                continue
            cand_iso, cand_time, cand_src = ts_to_iso(cand_ts, archive_date)
            if not cand_iso:
                cand_iso, cand_time, _r = parse_ts_robust(cand_ts, archive_date)
            if cand_iso:
                ts_band, ts_norm, iso_dt, time_str = cand, cand_ts, cand_iso, cand_time
                source = cand_src or ''
                ts_review = ''
                break
            if _r and '需人工确认' in _r:
                ts_review = _r
        if iso_dt:
            break
    if not iso_dt and ts_norm and not ts_review:
        ts_review = '需人工确认：时间无法解析'

    # 全文原生 1x OCR（超高图切片防 Windows OCR 尺寸上限）
    ls_all = []
    full_boxes = []
    if H <= 8500:
        full_boxes.append((0, stitched_im.crop((0, 0, W, H)), 0))
    else:
        mid = H // 2
        full_boxes.append((0, stitched_im.crop((0, 0, W, mid + 300)), 0))
        full_boxes.append((mid, stitched_im.crop((0, mid, W, H)), mid))
    for _off, sub_im, y_off in full_boxes:
        p = os.path.join(ts_work_dir, f'full_{uuid.uuid4().hex[:8]}.png')
        sub_im.save(p, dpi=(96, 96))
        try:
            lines = ocr_srv.ocr(p).get('lines', [])
        finally:
            try:
                os.remove(p)
            except OSError:
                pass
        for l in lines:
            nl = dict(l)
            nl['y'] += y_off
            ls_all.append(nl)

    top_cut = name_top_cut
    bot_cut = (ts_band[0] - 3) if ts_band else H - 10

    def pass_a_text_for_band(b):
        pa = [l for l in ls_all if b[0] - 4 <= l['y'] + l['h'] * 0.5 <= b[1] + 4 and x_left - 15 <= l['x'] <= x_left + 80]
        pa.sort(key=lambda l: l['x'])
        parts = []
        for l in pa:
            y0, y1 = max(0, int(l['y']) - 3), min(H, int(l['y'] + l['h']) + 3)
            x0, x1 = max(0, int(l['x']) - 4), min(W, int(l['x'] + l['w']) + 4)
            box = arr[y0:y1, x0:x1]
            if box.size and float((box.min(axis=2) >= 248).mean()) >= 0.55:
                parts.append(l['text'].strip())
        return ''.join(parts).strip()

    cbands = [b for b in bands if b[0] >= top_cut and b[1] <= bot_cut and 8 <= b[1] - b[0] <= 40]
    band_items = []  # (b0, b1, text, lx)
    location_band_top = None
    for b in cbands:
        if is_blue_location_band(arr, b, x_left, H):
            location_band_top = b[0] if location_band_top is None else min(location_band_top, b[0])
            continue
        # 该带本身的背景白底率（排除图片内部小文字块）
        reg = arr[max(0, b[0] - 2):min(H, b[1] + 2), max(0, x_left - 6):x_left + 380]
        wr = float((reg.min(axis=2) >= 240).mean()) if reg.size else 1.0
        if wr < 0.52:
            continue

        cands = []
        tpa = pass_a_text_for_band(b)
        if tpa:
            cands.append((tpa, 0))
        y0c, y1c = max(top_cut, b[0] - 8), min(bot_cut, b[1] + 8)
        # 紧贴该行实际文字右缘裁剪（去掉右侧几百像素白边），再加白边改善宽高比，短评论识别率显著提升
        row_reg = arr[max(0, b[0] - 3):min(H, b[1] + 3), x_left - 3:min(W, x_left + 700)]
        col_ok = (row_reg.min(axis=2) < 235).mean(axis=0) > 0.03
        xs_ok = np.where(col_ok)[0]
        x_text_end = min(W, x_left - 3 + int(xs_ok.max()) + 6) if len(xs_ok) else min(W, x_left + 500)
        for pr, scale in ((1, 1.6), (2, 2.5), (3, 3.2)):
            sub_c = stitched_im.crop((x_left - 8, y0c, x_text_end, y1c))
            sc_w, sc_h = int(round(sub_c.width * scale)), int(round(sub_c.height * scale))
            sub_c = sub_c.resize((sc_w, sc_h), Image.LANCZOS)
            canvas = Image.new('RGB', (sc_w + 80, max(sc_h + 80, 140)), 'white')
            canvas.paste(sub_c, (40, 40))
            p_pad = os.path.join(ts_work_dir, f'pad_{uuid.uuid4().hex[:8]}.png')
            canvas.save(p_pad, dpi=(96, 96))
            try:
                ls = ocr_srv.ocr(p_pad).get('lines', [])
            finally:
                try:
                    os.remove(p_pad)
                except OSError:
                    pass
            ls = sorted(ls, key=lambda l: (round(l['y'] / 60), l['x']))
            t = ' '.join(l['text'] for l in ls).strip()
            if t:
                cands.append((t, pr))
        if not cands:
            continue

        def score(ct):
            text, pr = ct
            cjk = len(re.findall(r'[\u4e00-\u9fff]', text))
            noise = len(re.findall(r'[·•．#*@]+', text))
            return (cjk - noise * 0.5, -pr)

        cands.sort(key=score, reverse=True)
        best = cands[0][0]
        best = re.sub(r'(\s*[·•．#*]+\s*)+$', '', best).strip()
        if best:
            band_items.append((b[0], b[1], best, band_left_x(b)))

    band_items.sort(key=lambda t: t[0])
    paras, cur, last_b1 = [], '', None
    for b0, b1, t, lx in band_items:
        if cur and ((b0 - last_b1) > 16 or lx > x_left + 24):
            paras.append(cur); cur = t
        else:
            cur += t
        last_b1 = b1
    if cur:
        paras.append(cur)
    comment = clean_comment_text('\n\n'.join(paras))

    if source:
        source = re.sub(r'^视频号[，,·\s]*', '', source)
        source = ('视频号 · ' + source) if source else ''
    if '公众号' in ts_norm and '视频号' not in ts_norm:
        m_gzh = re.search(r'公众号[·\s]*(.+)$', ts_norm)
        if m_gzh:
            source = '公众号 · ' + m_gzh.group(1).strip()

    ts_y = ts_band[0] if ts_band else None
    comment_bottom = max((b1 for _, b1, t, _ in band_items if t), default=top_cut)
    media_top_hint = int(comment_bottom + 8 if band_items else top_cut - 2)
    return {
        'datetime': iso_dt, 'time': time_str or '', 'source': source or '', 'ts_raw': ts_norm,
        'ts_review': ts_review,
        'comment': comment, 'ts_y': int(ts_y) if ts_y else None,
        'media_top_hint': media_top_hint, 'top_cut': int(top_cut),
        'location_band_top': int(location_band_top) if location_band_top is not None else None,
    }


def compute_media_crop(im, info):
    """从详情图切出干净媒体参考框：选正文下方到时间戳上方高度 >=45 逻辑像素的大媒体块，
    排除底部蓝色定位链接带，避免把正文行或定位文字裁进参考图影响格子切分。"""
    arr_im = np.asarray(im, dtype=np.int16)
    H, W = im.height, im.width
    ts_y = info['ts_y'] or H - 20
    mbot_lim = min(H - 10, ts_y - 5)
    if info.get('location_band_top') and info['location_band_top'] - 4 < mbot_lim:
        mbot_lim = info['location_band_top'] - 4
    y_start = max(0, min(info.get('top_cut', 141) - 4, 138))
    xa, xb = int(W * 0.135), int(W * 0.85)
    if mbot_lim <= y_start + 20:
        return None

    sub = arr_im[y_start:mbot_lim, xa:xb]
    occ = (sub.min(axis=2) < 235).mean(axis=1) > 0.04
    runs, s = [], None
    for i, v in enumerate(occ):
        if v and s is None:
            s = i
        elif not v and s is not None:
            runs.append([s + y_start, i + y_start]); s = None
    if s is not None:
        runs.append([s + y_start, mbot_lim])
    merged = []
    for r in runs:
        if merged and r[0] - merged[-1][1] < 6:
            merged[-1][1] = r[1]
        else:
            merged.append(r)
    big = [r for r in merged if r[1] - r[0] >= 45]
    if not big:
        return None
    mtop, mbot = big[0][0], min(big[-1][1], mbot_lim)
    msub = arr_im[mtop:mbot, int(W * 0.12):int(W * 0.94)]
    col_ok = (msub.min(axis=2) < 242).mean(axis=0) > 0.05
    xs = np.where(col_ok)[0]
    if not len(xs):
        return None
    x0 = max(0, int(W * 0.12) + int(xs.min()) - 3)
    x1 = min(W, int(W * 0.12) + int(xs.max()) + 4)
    y0, y1 = max(0, mtop - 3), min(mbot + 4, mbot_lim)
    if y1 - y0 < 35 or x1 - x0 < 40:
        return None
    return (x0, y0, x1, y1)


def build_posts(capture_dir, out_dir, owner, archive_date_str):
    os.makedirs(os.path.join(out_dir, 'details'), exist_ok=True)
    os.makedirs(os.path.join(out_dir, 'images'), exist_ok=True)
    os.makedirs(os.path.join(out_dir, 'feed_screens'), exist_ok=True)
    tmp_dir = os.path.join(capture_dir, 'tmp_ocr')
    os.makedirs(tmp_dir, exist_ok=True)
    archive_date = datetime.strptime(archive_date_str, '%Y-%m-%d').date()

    log_path = os.path.join(capture_dir, 'details_log.jsonl')
    logs = [json.loads(l) for l in open(log_path, encoding='utf-8') if l.strip()]
    # 按 id 去重：优先 ok=True（多次成功取最新），只为没有任何 ok 记录的 id 生成 failed 占位
    by_id = {}
    for r in logs:
        pid = r['id']
        prev = by_id.get(pid)
        if prev is None or (r.get('ok') and not prev.get('ok')) or (r.get('ok') and prev.get('ok')) or (not r.get('ok') and not prev.get('ok')):
            by_id[pid] = r
    ok_logs = sorted([r for r in by_id.values() if r.get('ok')], key=lambda r: r['id'])
    fail_logs = sorted([r for r in by_id.values() if not r.get('ok')], key=lambda r: r['id'])

    posts = []
    seen_md5 = {}
    avatar_saved = False
    with OCRServer() as srv:
        for rec in ok_logs:
            pid = rec['id']
            st_path = os.path.join(out_dir, 'details', f'post_{pid:04d}.png')
            im = stitch_parts(rec['parts'], st_path)
            md5 = hashlib.md5(open(st_path, 'rb').read()).hexdigest()
            info = extract_one(im, tmp_dir, srv, archive_date)

            if not avatar_saved:
                arr_im = np.asarray(im.convert('RGB'), dtype=np.int16)
                av_region = arr_im[120:215, 35:155]
                nonw = av_region.min(axis=2) < 235
                ys, xs = np.where(nonw)
                if len(xs):
                    bx0, bx1 = max(0, int(xs.min()) + 35 - 2), min(im.width, int(xs.max()) + 35 + 3)
                    by0, by1 = max(0, int(ys.min()) + 120 - 2), min(im.height, int(ys.max()) + 120 + 3)
                    im.crop((bx0, by0, bx1, by1)).save(os.path.join(out_dir, 'images', 'avatar.jpg'), quality=95)
                    avatar_saved = True

            dt = info['datetime']
            weekday, date_part, time_part = '', '', ''
            if dt:
                d0 = datetime.strptime(dt, '%Y-%m-%d %H:%M')
                weekday = '星期' + WEEK_CN[d0.weekday()]
                date_part, time_part = dt[:10], dt[11:]

            media_file = None
            mc_box = compute_media_crop(im, info)
            if mc_box:
                rel_m = f'images/post_{pid:04d}_media.jpg'
                im.crop(mc_box).save(os.path.join(out_dir, rel_m), quality=94)
                media_file = rel_m
            info.pop('location_band_top', None)

            dup_of = seen_md5.get(md5)
            seen_md5.setdefault(md5, pid)
            posts.append({
                'id': pid, 'datetime': dt, 'date': date_part, 'time': time_part, 'weekday': weekday,
                'ts_raw': info['ts_raw'], 'ts_review': info.get('ts_review', ''),
                'source': info['source'], 'comment': info['comment'],
                'media': media_file, 'detail_img': f'details/post_{pid:04d}.png',
                'ts_y': info['ts_y'], 'media_top_hint': info['media_top_hint'],
                'detail_md5': md5, 'duplicate_of': dup_of, 'feed_bbox': rec.get('feed_bbox'),
            })

    for r in fail_logs:
        pid = r['id']
        posts.append({'id': pid, 'datetime': None, 'date': '', 'time': '', 'weekday': '',
                      'ts_raw': '', 'source': '', 'comment': '', 'media': None,
                      'detail_img': None, 'failed': True})
    posts.sort(key=lambda p: p['id'])

    src_feed = os.path.join(capture_dir, 'feed_screens')
    if os.path.isdir(src_feed):
        for fp in glob.glob(os.path.join(src_feed, '*.png')):
            dst = os.path.join(out_dir, 'feed_screens', os.path.basename(fp))
            if not os.path.exists(dst):
                shutil.copy2(fp, dst)

    dts = [p['datetime'] for p in posts if p['datetime']]
    inversions = sum(1 for i in range(1, len(dts)) if dts[i] > dts[i - 1])
    out = {
        'owner': owner, 'archive_date': archive_date_str, 'generated_at': datetime.now().isoformat(timespec='seconds'),
        'stats': {'posts': len(posts), 'with_datetime': len(dts), 'datetime_inversions': inversions,
                  'exact_duplicate_details': sum(1 for p in posts if p.get('duplicate_of') is not None)},
        'posts': posts,
    }
    with open(os.path.join(out_dir, 'posts.json'), 'w', encoding='utf-8') as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print('posts.json 已生成：', out['stats'], '输出目录：', out_dir)


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--capture-dir', required=True)
    ap.add_argument('--out', required=True)
    ap.add_argument('--owner', required=True)
    ap.add_argument('--archive-date', default=date.today().isoformat())
    args = ap.parse_args()
    build_posts(args.capture_dir, args.out, args.owner, args.archive_date)
