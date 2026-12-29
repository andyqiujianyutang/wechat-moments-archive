"""第一阶段：原生物理像素全列表滚动扫描 + 位移链匹配 + 全局去重，建立可靠的帖子顺序索引。
适用场景：200% DPI 高分屏、同日多条连续发布（同日次条间隙可小至 16 物理像素）的相册。
相比在 0.5 降采样图上切行，原生物理像素保留 16px 干净帖间白缝（LANCZOS 会把缝糊成灰色导致合并两帖）。

用法：
  python feed_index.py --calib calib.json --out feed_index [--step-ticks 4] [--merge-gap 14]

calib.json 约定（与 make_calib_overlay 一致）：坐标为**物理客户区像素**（hwnd/feed_box/back_point/scroll_point）。
输出契约（供 collect_details_v2.py 使用）：
  <out>/screens/screen_XXX.png   原生物理列表视口截图（宽 FEED_W 高 FEED_H）
  <out>/refs/ref_XXXX.png        每个去重帖段的完整参考图（顺序从新到旧）
  <out>/feed_index.json          {feed_p, scale, positions, shifts, posts:[{index, doc_y0, doc_y1, scr, bbox_in_scr, ref_img, n_instances}]}
  <out>/index_sheet_XX.jpg       索引缩略核对图（可用 图片查看工具 目视核对分段是否 1 段 = 1 帖）
"""
import argparse
import json
import os
import time
import numpy as np
from PIL import Image, ImageDraw, ImageGrab

import win_ui
import capture_moments as cm


def grab_feed_phys(hwnd, feed_p):
    x0, y0 = win_ui.client_to_screen(hwnd, feed_p[0], feed_p[1])
    x1, y1 = win_ui.client_to_screen(hwnd, feed_p[2], feed_p[3])
    return ImageGrab.grab(bbox=(int(x0), int(y0), int(x1), int(y1))).convert('RGB')


def neutral_mouse(hwnd, feed_p):
    import ctypes
    # 移到 feed_box 左侧空白区，避免悬停视频缩略图触发预览
    mx = max(40, feed_p[0] // 3)
    my = max(40, feed_p[1] + min(600, feed_p[3] - feed_p[1] - 40))
    sx, sy = win_ui.client_to_screen(hwnd, mx, my)
    ctypes.windll.user32.SetCursorPos(int(sx), int(sy))


def step_shift(gray_prev, gray_cur):
    """在物理像素灰度图上测量相邻两屏向下滚动位移 s（>=0，物理像素），多模板带联合 SAD。"""
    H, W = gray_cur.shape
    bands = [int(H * r) for r in (0.03, 0.17, 0.30, 0.44, 0.57, 0.70)]
    th = max(60, int(round(H * 0.107)))
    tpls = []
    for ty in bands:
        if 0 <= ty and ty + th <= H:
            t = gray_prev[ty:ty + th, :]
            if float(t.std()) > 14:
                tpls.append((ty, t))
    if not tpls:
        return 0, 999.0
    cands = []
    max_s = min(1200, int(H * 0.85))
    for s in range(0, max_s, 2):
        tot, cnt = 0.0, 0
        for ty, t in tpls:
            cy = ty - s
            if cy < 0 or cy + th > H:
                continue
            tot += float(np.abs(gray_cur[cy:cy + th, ::2] - t[:, ::2]).mean())
            cnt += 1
        if cnt:
            cands.append((tot / cnt, s))
    if not cands:
        return 0, 999.0
    cands.sort()
    fine = set()
    for _, s in cands[:5]:
        for d in range(-3, 4):
            if 0 <= s + d <= max_s:
                fine.add(s + d)
    best_s, best_sum = 0, 1e9
    for s in sorted(fine):
        tot, cnt = 0.0, 0
        for ty, t in tpls:
            cy = ty - s
            if cy < 0 or cy + th > H:
                continue
            tot += float(np.abs(gray_cur[cy:cy + th] - t).mean())
            cnt += 1
        if cnt and tot / cnt < best_sum:
            best_sum = tot / cnt
            best_s = s
    return int(best_s), float(best_sum)


def segment_screen(arr, merge_gap):
    H, W, _ = arr.shape
    nonw = (255 - arr.max(axis=2)) > 8
    occ = nonw.mean(axis=1) > 0.012
    runs, in_r, s = [], False, 0
    for i, v in enumerate(occ):
        if v and not in_r:
            s, in_r = i, True
        elif not v and in_r:
            runs.append([s, i]); in_r = False
    if in_r:
        runs.append([s, H])
    merged = []
    for r in runs:
        if merged and r[0] - merged[-1][1] < merge_gap:
            merged[-1][1] = r[1]
        else:
            merged.append(r)
    min_h = max(24, int(round(merge_gap * 2.5)))
    out = []
    for a, b in merged:
        if b - a < min_h or a < 10 or b > H - 12:
            continue  # 丢弃贴视口边缘的不完整段（相邻屏重叠会补上完整实例）
        out.append([0, a, W, b])
    return out


def run(calib_path, out_dir, step_ticks=4, merge_gap=None, max_screens=400):
    os.makedirs(os.path.join(out_dir, 'screens'), exist_ok=True)
    os.makedirs(os.path.join(out_dir, 'refs'), exist_ok=True)
    cal = json.load(open(calib_path, encoding='utf-8'))
    hwnd = int(cal['hwnd'])
    scale = win_ui.detect_logical_scale(hwnd)
    if merge_gap is None:
        merge_gap = max(7, int(round(7 * scale)))
    # calib.json 中 feed_box 为物理客户区坐标；默认取 [x0, y0, x1, y1]，调用方应让 y0 避开顶部封面或首屏过滤
    feed_p = list(cal['feed_box'])
    x0, y0, x1, y1 = feed_p
    W, H = x1 - x0, y1 - y0
    sx_log = cal['scroll_point'][0] / scale
    sy_log = cal['scroll_point'][1] / scale

    # ensure_feed / scroll_to_top 使用 win_ui.grab_client_region（物理坐标），这里用物理版 calib：
    cal_phys = {'hwnd': hwnd, 'feed_box': feed_p, 'back_point': cal['back_point'], 'scroll_point': cal['scroll_point']}

    win_ui.bring_front(hwnd)
    assert cm.ensure_feed(hwnd, cal_phys), '起始不在朋友圈列表'
    # scroll_to_top 内部调用 win_ui.scroll_client（物理坐标）
    cm.scroll_to_top(hwnd, cal_phys)
    neutral_mouse(hwnd, feed_p)
    time.sleep(0.6)

    screens, shifts = [], []
    prev_gray = None
    zero_cnt = 0
    for idx in range(max_screens):
        im = grab_feed_phys(hwnd, feed_p)
        fn = f'screens/screen_{idx:03d}.png'
        im.save(os.path.join(out_dir, fn))
        g = np.asarray(im.convert('L'), dtype=np.float32)
        if idx == 0:
            s, sad = 0, 0.0
        else:
            s, sad = step_shift(prev_gray, g)
        shifts.append({'idx': idx, 'shift': int(s), 'sad': round(float(sad), 2)})
        prev_gray = g
        screens.append((idx, fn))
        if idx > 0:
            zero_cnt = zero_cnt + 1 if s <= 3 else 0
            if zero_cnt >= 3:
                print(f'到达列表底部（连续 3 屏位移≈0），共 {idx + 1} 屏', flush=True)
                break
        if idx % 10 == 0:
            print(f'扫描第 {idx} 屏，last shift={s}, sad={sad:.2f}', flush=True)
        neutral_mouse(hwnd, feed_p)
        win_ui.scroll_client(hwnd, cal['scroll_point'][0], cal['scroll_point'][1], step_ticks)
        time.sleep(0.8)

    positions = []
    pos = 0
    for i in range(len(shifts)):
        if i > 0:
            pos += shifts[i]['shift']
        positions.append(pos)

    cands = []
    for idx, fn in screens:
        arr = np.asarray(Image.open(os.path.join(out_dir, fn)).convert('RGB'), dtype=np.int16)
        for bx0, a, bx1, b in segment_screen(arr, merge_gap):
            margin = min(a - 10, H - 12 - b)
            cands.append({'scr': idx, 'bbox': [bx0, a, bx1, b], 'doc_y0': positions[idx] + a, 'doc_y1': positions[idx] + b, 'margin': margin})

    cands.sort(key=lambda c: c['doc_y0'])
    groups = []
    for c in cands:
        a0, a1 = c['doc_y0'], c['doc_y1']
        found = None
        for g in groups:
            rep = g['best']
            b0, b1 = rep['doc_y0'], rep['doc_y1']
            overlap = max(0, min(a1, b1) - max(a0, b0))
            if abs(a0 - b0) < max(24, merge_gap * 2) or overlap > 0.62 * min(a1 - a0, b1 - b0):
                found = g
                break
        if found is None:
            groups.append({'items': [c], 'best': c})
        else:
            found['items'].append(c)
            if c['margin'] > found['best']['margin']:
                found['best'] = c

    groups.sort(key=lambda g: g['best']['doc_y0'])
    posts = []
    for i, g in enumerate(groups):
        b = g['best']
        im = Image.open(os.path.join(out_dir, f"screens/screen_{b['scr']:03d}.png"))
        a, bb = b['bbox'][1], b['bbox'][3]
        rel_ref = f'refs/ref_{i:04d}.png'
        im.crop((0, a, W, bb)).save(os.path.join(out_dir, rel_ref))
        posts.append({'index': i, 'doc_y0': b['doc_y0'], 'doc_y1': b['doc_y1'], 'scr': b['scr'],
                      'bbox_in_scr': b['bbox'], 'ref_img': rel_ref, 'n_instances': len(g['items'])})

    # 覆盖完备性自检：所有屏的非空行块（放宽边缘过滤）是否都能与某索引帖区间重叠 >=50%
    unexplained = 0
    for idx, fn in screens:
        arr = np.asarray(Image.open(os.path.join(out_dir, fn)).convert('RGB'), dtype=np.int16)
        occ = (255 - arr.max(axis=2) > 8).mean(axis=1) > 0.012
        runs, in_r, s = [], False, 0
        for k, v in enumerate(occ):
            if v and not in_r:
                s, in_r = k, True
            elif not v and in_r:
                runs.append([s, k]); in_r = False
        if in_r:
            runs.append([s, H])
        m_runs = []
        for r in runs:
            if m_runs and r[0] - m_runs[-1][1] < merge_gap:
                m_runs[-1][1] = r[1]
            else:
                m_runs.append(list(r))
        for a, b in m_runs:
            if b - a < max(24, int(merge_gap * 2)):
                continue
            da, db = positions[idx] + a, positions[idx] + b
            best_ov = max((max(0, min(db, p['doc_y1']) - max(da, p['doc_y0'])) for p in posts), default=0)
            if best_ov / max(1, (db - da)) < 0.5:
                unexplained += 1

    json.dump({'feed_p': feed_p, 'scale': scale, 'positions': positions, 'shifts': shifts,
               'merge_gap': merge_gap, 'coverage_unexplained': unexplained, 'posts': posts},
              open(os.path.join(out_dir, 'feed_index.json'), 'w', encoding='utf-8'), ensure_ascii=False, indent=1)

    cols, rows = 6, 8
    per = cols * rows
    for s_idx in range(0, len(posts), per):
        chunk = posts[s_idx:s_idx + per]
        cw, ch = 180, 110
        sheet = Image.new('RGB', (cols * cw, rows * ch), 'white')
        d = ImageDraw.Draw(sheet)
        for k, p in enumerate(chunk):
            im = Image.open(os.path.join(out_dir, p['ref_img'])).convert('RGB')
            im.thumbnail((cw - 8, ch - 26))
            sheet.paste(im, ((k % cols) * cw + 4, (k // cols) * ch + 22))
            d.text(((k % cols) * cw + 4, (k // cols) * ch + 4),
                   f"#{p['index']} h={p['doc_y1'] - p['doc_y0']} y={p['doc_y0']}", fill='red')
        sheet.save(os.path.join(out_dir, f'index_sheet_{s_idx // per:02d}.jpg'), quality=88)

    print(f'feed_index 完成：{len(posts)} 个候选帖，覆盖自检未归属非空块数={unexplained}（应为 0，若 >0 请检查首屏封面混入或 merge_gap）', flush=True)
    return len(posts), unexplained


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--calib', required=True, help='物理客户区坐标 calib.json（含 hwnd/feed_box/back_point/scroll_point）')
    ap.add_argument('--out', default='feed_index')
    ap.add_argument('--step-ticks', type=int, default=4)
    ap.add_argument('--merge-gap', type=int, default=None, help='物理像素行合并间隙阈值：不填自动取 max(7, 7*DPI缩放)（200%% 屏为 14）')
    ap.add_argument('--max-screens', type=int, default=400)
    args = ap.parse_args()
    run(args.calib, args.out, args.step_ticks, args.merge_gap, args.max_screens)
