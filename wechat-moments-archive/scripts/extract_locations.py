"""从详情整页截图中恢复蓝色地理位置链接文字（微信 #576b95）。

原始 extract_details 会把蓝色带整行跳过，导致位置信息从未进入 posts.json。
本脚本独立重扫 details/ 详情截图，蓝色增强 + 放大 OCR 提取地点，
写入 posts.json 的 `location` / `location_raw` 字段与 `位置信息清单.csv`。

用法：
  python extract_locations.py --archive-dir "<好友的朋友圈>" [--write] [--limit 20]
"""
import argparse
import atomic_io
import csv
import json
import os
import re
import time
import uuid

import numpy as np
from PIL import Image

from win_ocr import OCRServer

GEO_WORDS = re.compile(r'(市|省|区|县|镇|乡|州|盟|村|路|街|巷|大道|酒店|宾馆|饭店|餐厅|景区|公园|广场|机场|车站|码头|大学|医院|商场|大厦|中心|馆|寺|庙|山|湖|湾|岛|Hotel|·|・|•)')
TIME_WORDS = re.compile(r'(昨天|今天|前天|星期|周[一二三四五六日]|上午|下午|凌晨|\d{1,2}:\d{2}|年|月|\d{2}-\d{2})')


def get_bands(arr, x_lo=40, x_hi=None):
    """按非白像素行投影切出文本/媒体带，返回 [(y0, y1), ...]。"""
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
            runs.append([s, i])
            s = None
    if s is not None:
        runs.append([s, len(occ)])
    merged = []
    for r in runs:
        if merged and r[0] - merged[-1][1] <= 5:
            merged[-1][1] = r[1]
        else:
            merged.append(r)
    return merged


def is_wechat_blue(arr, b, x_left, H, W):
    """检测微信链接蓝 #576b95 的文字带：左缘贴近 x_left、高度 10..24、蓝像素足够多。"""
    y0, y1 = max(0, b[0] - 2), min(H, b[1] + 2)
    x0, x1 = max(0, x_left - 8), min(W, x_left + 760)
    reg = arr[y0:y1, x0:x1]
    if reg.size == 0:
        return False
    R, G, B = reg[:, :, 0], reg[:, :, 1], reg[:, :, 2]
    blue = (B - R > 34) & (B - G > 16) & (B > 100) & (R < 145) & (G < 165)
    nb = int(blue.sum())
    if nb < 22:
        return False
    left = blue[:, :min(60, blue.shape[1])]
    if int(left.sum()) < 4:
        return False
    dark = (reg.mean(axis=2) < 215)
    if dark.sum() == 0:
        return False
    return nb / max(1, int(dark.sum())) >= 0.38


def ocr_blue_band(im, b, x_left, ocr_srv, tmp_dir, mode='raw'):
    """放大 4 倍后 OCR；raw=彩色原图，soft=蓝字保灰度转黑。实测 raw 准确率最高。"""
    H, W = im.height, im.width
    box = (max(0, x_left - 12), max(0, b[0] - 8), min(W, x_left + 860), min(H, b[1] + 8))
    crop = im.crop(box).convert('RGB')
    if mode == 'soft':
        a = np.asarray(crop, dtype=np.int16)
        R, G, B = a[:, :, 0], a[:, :, 1], a[:, :, 2]
        blue = (B - R > 24) & (B - G > 10) & (B > 90)
        strength = np.clip((B - R) * 4, 0, 255).astype(np.uint8)
        lum = np.mean(a, axis=2)
        gray = np.where(blue, 255 - np.maximum(strength, 255 - lum), 255).astype(np.uint8)
        crop = Image.fromarray(np.stack([gray, gray, gray], axis=2))
    os.makedirs(tmp_dir, exist_ok=True)
    p = os.path.join(os.path.abspath(tmp_dir), f'loc_{uuid.uuid4().hex[:10]}.png')
    up = crop.resize((crop.width * 4, crop.height * 4), Image.LANCZOS)
    up.save(p, dpi=(96, 96))
    lines = ocr_srv.ocr(p).get('lines', [])
    lines.sort(key=lambda l: l['x'])
    return ''.join(l['text'].strip() for l in lines).strip()


def clean_location(s):
    s = re.sub(r'\s+', '', s or '')
    s = s.strip('·・•.,，。:;：|｜-—_')
    s = re.sub(r'^[·・•、，,。]+', '', s)
    s = re.sub(r'[，,、．・•/｜|~～^_=+*]', '·', s)
    s = re.sub(r'·{2,}', '·', s).strip('·')
    if len(s) < 3 or len(s) > 70:
        return ''
    if TIME_WORDS.search(s) and not GEO_WORDS.search(s):
        return ''
    if len(re.findall(r'[\u4e00-\u9fff]', s)) < 2:
        return ''
    # 常见“自治州”等 OCR 确定性错字；如需扩充请按实测样本追加
    return s.replace('自氵台州', '自治州').replace('自氵治州', '自治州').replace('自动州', '自治州')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--archive-dir', required=True)
    ap.add_argument('--work', default='loc_tmp', help='OCR 临时图与提取 JSON 输出目录')
    ap.add_argument('--out', default=None, help='位置清单 CSV 路径（默认 <archive-dir>/位置信息清单.csv）')
    ap.add_argument('--limit', type=int, default=0)
    ap.add_argument('--write', action='store_true', help='写回 posts.json 的 location / location_raw（原子替换）')
    args = ap.parse_args()

    root = os.path.abspath(args.archive_dir)
    t0 = time.time()
    data = json.load(open(os.path.join(root, 'posts.json'), encoding='utf-8'))
    posts = data['posts']
    if args.limit:
        posts = posts[:args.limit]
    ocr = OCRServer()
    tmp = args.work
    os.makedirs(tmp, exist_ok=True)

    results, raws = {}, {}
    for i, p in enumerate(posts):
        im = Image.open(os.path.join(root, p['detail_img'])).convert('RGB')
        arr = np.asarray(im, dtype=np.int16)
        H, W = arr.shape[:2]
        x_left = max(10, int(W * 0.14))
        bands = get_bands(arr, x_lo=x_left - 4, x_hi=min(W - 20, x_left + int(W * 0.55)))
        cands = [b for b in bands if 9 <= b[1] - b[0] <= 26 and b[0] > 140 and is_wechat_blue(arr, b, x_left, H, W)]
        best, best_raw, best_score = '', '', -1
        for b in cands:
            raw = ocr_blue_band(im, b, x_left, ocr, tmp, 'raw')
            loc = clean_location(raw)
            if (not GEO_WORDS.search(loc) or len(loc) < 6):
                raw2 = ocr_blue_band(im, b, x_left, ocr, tmp, 'soft')
                loc2 = clean_location(raw2)
                sc2 = (3 if GEO_WORDS.search(loc2) else 0) + min(len(loc2), 30) / 30
                sc1 = (3 if GEO_WORDS.search(loc) else 0) + min(len(loc), 30) / 30
                if sc2 > sc1:
                    raw, loc = raw2, loc2
            if not loc:
                continue
            score = (3 if GEO_WORDS.search(loc) else 0) + min(len(loc), 30) / 30
            if score > best_score:
                best_score, best, best_raw = score, loc, raw
        results[p['id']] = best
        raws[p['id']] = best_raw
        if (i + 1) % 200 == 0:
            print('  已扫', i + 1, '/', len(posts), '命中', sum(1 for v in results.values() if v),
                  f'({time.time()-t0:.0f}s)', flush=True)

    hit = {k: v for k, v in results.items() if v}
    print('扫描完成：', len(hit), '/', len(posts), '命中位置', f'({time.time()-t0:.0f}s)', flush=True)
    atomic_io.atomic_write_json(os.path.join(tmp, 'locations_extracted.json'), {str(k): v for k, v in results.items()})
    atomic_io.atomic_write_json(os.path.join(tmp, 'locations_extracted_raw.json'), {str(k): v for k, v in raws.items()})

    csv_path = args.out or os.path.join(root, '位置信息清单.csv')
    with open(csv_path, 'w', encoding='utf-8-sig', newline='') as f:
        w = csv.DictWriter(f, fieldnames=['帖子编号', '位置', '原文'])
        w.writeheader()
        for p in data['posts']:
            loc = results.get(p['id'], '')
            if loc:
                w.writerow({'帖子编号': p['id'] + 1, '位置': loc, '原文': raws.get(p['id'], '')})

    if args.write:
        for p in data['posts']:
            p['location'] = results.get(p['id'], '')
            if raws.get(p['id']):
                p['location_raw'] = raws[p['id']]
        atomic_io.atomic_write_json(os.path.join(root, 'posts.json'), data)
        print('已原子写回 posts.json；位置清单:', csv_path, flush=True)


if __name__ == '__main__':
    main()
