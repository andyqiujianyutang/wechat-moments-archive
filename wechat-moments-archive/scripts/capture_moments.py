"""微信朋友圈窗口半自动采集脚本（列表全屏滚动截图 + 逐条详情无损截图）。
需先在已解锁桌面由用户打开目标联系人的个人朋友圈相册页，再用 calibrate 校准客户区坐标写入 calib.json。
calib.json 示例（坐标均为窗口客户区相对像素坐标，可通过 make_calib_overlay 生成网格图读取）：
{
  "hwnd": 123456,
  "feed_box": [x0, y0, x1, y1],
  "detail_box": [x0, y0, x1, y1],
  "back_point": [x, y],
  "scroll_point": [x, y]
}
"""
import argparse
import json
import os
import time
import numpy as np

import win_ui

STOP_FILENAME = 'STOP_CAPTURE'


def load_calib(path):
    c = json.load(open(path, encoding='utf-8'))
    for k in ('hwnd', 'feed_box', 'detail_box', 'back_point', 'scroll_point'):
        if k not in c:
            raise ValueError(f'calib.json 缺少字段 {k}')
    return c


def view_diff(arr1, arr2):
    return float(np.abs(arr1.astype(np.int16) - arr2.astype(np.int16)).mean())


def is_detail_view(hwnd, calib):
    """判断当前是否处于详情页：返回按钮附近有小面积深色 V 形/箭头像素且周围为白底。
    采样框按显示器缩放倍数扩展，保证 100% 与 200% DPI 下逻辑窗口大小一致（50×50 逻辑像素）。"""
    bx, by = calib['back_point']
    half = max(12, int(round(25 * win_ui.detect_logical_scale(hwnd))))
    im = win_ui.grab_client_region(hwnd, [bx - half, by - half, bx + half, by + half])
    arr = np.asarray(im.convert('RGB'), dtype=np.int16)
    dark = int((arr.max(axis=2) < 150).sum())
    white = float((arr.min(axis=2) > 230).mean())
    return 12 <= dark <= int(600 * (half / 25.0) ** 2) and white > 0.45


def ensure_feed(hwnd, calib):
    for _ in range(4):
        if not is_detail_view(hwnd, calib):
            return True
        win_ui.bring_front(hwnd)
        win_ui.click_client(hwnd, *calib['back_point'])
        time.sleep(0.8)
    return not is_detail_view(hwnd, calib)


def scroll_to_top(hwnd, calib, max_rounds=8):
    prev = None
    same = 0
    for _ in range(max_rounds):
        win_ui.scroll_client(hwnd, *calib['scroll_point'], -350)
        time.sleep(0.9)
        arr = np.asarray(win_ui.grab_client_region(hwnd, calib['feed_box']).convert('RGB'))
        diff = view_diff(arr, prev) if prev is not None else 999
        same = same + 1 if diff < 0.05 else 0
        prev = arr
        if same >= 2:
            return True
    return True


def segment_posts(arr, min_h=55):
    """在 feed_box 截图（左上角为 0,0）中找出完整可见的帖子行段。"""
    sub = arr
    nonwhite = (255 - sub.max(axis=2)) > 8
    density = nonwhite.mean(axis=1)
    occ = density > 0.012
    runs, in_run, s = [], False, 0
    H = arr.shape[0]
    for i, v in enumerate(occ):
        if v and not in_run:
            s, in_run = i, True
        elif not v and in_run:
            runs.append([s, i])
            in_run = False
    if in_run:
        runs.append([s, H])
    merged = []
    for r in runs:
        if merged and r[0] - merged[-1][1] < 10:
            merged[-1][1] = r[1]
        else:
            merged.append(r)
    out = []
    for a, b in merged:
        if b - a < min_h or a < 4 or b > H - 6:
            continue
        sample = arr[a + 12, int(arr.shape[1] * 0.78)]
        is_grey = (235 <= int(sample.max()) <= 253) and (int(sample.max()) - int(sample.min()) < 6)
        out.append({'bbox': [0, a, arr.shape[1], b], 'is_grey': bool(is_grey)})
    return out


def cmd_feed_scan(calib, out_dir, max_screens=200, step_ticks=8):
    hwnd = calib['hwnd']
    win_ui.guard_input(hwnd, require_target_foreground=False)  # 置前前核验桌面；置前后由 bring_front 确认前台
    feed_out = os.path.join(out_dir, 'feed_screens')
    os.makedirs(feed_out, exist_ok=True)
    win_ui.bring_front(hwnd)
    assert ensure_feed(hwnd, calib), '未能返回朋友圈列表'
    scroll_to_top(hwnd, calib)
    manifest = []
    prev_arr = None
    same_bottom = 0
    for idx in range(max_screens):
        im = win_ui.grab_client_region(hwnd, calib['feed_box'])
        fn = f'feed_screens/screen_{idx:03d}.png'
        im.save(os.path.join(out_dir, fn))
        arr = np.asarray(im.convert('RGB'))
        diff = view_diff(arr, prev_arr) if prev_arr is not None else 999.0
        prev_arr = arr
        manifest.append({'idx': idx, 'file': fn, 'diff_prev': diff})
        same_bottom = same_bottom + 1 if diff < 0.05 and idx > 2 else 0
        if same_bottom >= 3:
            print(f'到达列表底部（连续 3 屏静止），共 {idx+1} 张截图')
            break
        win_ui.scroll_client(hwnd, *calib['scroll_point'], step_ticks)
        time.sleep(0.85)
    json.dump(manifest, open(os.path.join(out_dir, 'screens_manifest.json'), 'w', encoding='utf-8'),
              ensure_ascii=False, indent=1)
    print(f'feed-scan 完成：{len(manifest)} 张列表截图，输出于 {out_dir}')


def local_match_anchor(gray_arr, tpl_gray, center_cy, radius=260):
    th, _ = tpl_gray.shape
    H = gray_arr.shape[0]
    lo = max(0, center_cy - radius)
    hi = min(H - th, center_cy + radius)
    if hi <= lo:
        return center_cy, 1e9
    best_s, best_c = 1e9, center_cy
    for cy in range(lo, hi + 1, 2):
        sad = float(np.abs(gray_arr[cy:cy + th:2, ::2] - tpl_gray[::2, ::2]).mean())
        if sad < best_s:
            best_s, best_c = sad, cy
    full_best_s, full_best_c = best_s, best_c
    for cy in range(max(lo, best_c - 3), min(hi, best_c + 3) + 1):
        sad = float(np.abs(gray_arr[cy:cy + th] - tpl_gray).mean())
        if sad < full_best_s:
            full_best_s, full_best_c = sad, cy
    return full_best_c, full_best_s


def grab_detail_part(hwnd, calib):
    im = win_ui.grab_client_region(hwnd, calib['detail_box'])
    arr = np.asarray(im.convert('RGB'), dtype=np.int16)
    sub = arr[:, 40:max(50, arr.shape[1] - 60)]
    nonw = sub.min(axis=2) < 235
    rows = np.where(nonw.sum(axis=1) >= 5)[0]
    bmax = int(rows.max()) if len(rows) else 0
    return im, bmax


def capture_detail_full(hwnd, calib, pid, out_dir):
    parts_dir = os.path.join(out_dir, 'detail_parts')
    os.makedirs(parts_dir, exist_ok=True)
    parts = []
    im, bmax = grab_detail_part(hwnd, calib)
    p1 = os.path.join(parts_dir, f'post_{pid:04d}_a.png')
    im.save(p1, dpi=(96, 96))
    parts.append(p1)
    prev_arr = np.asarray(im, dtype=np.int16)
    H = im.height
    if bmax >= H - 35:
        for k in range(1, 8):
            # 详情内部向下滚动：用 detail_box 中心坐标
            cx = (calib['detail_box'][0] + calib['detail_box'][2]) // 2
            cy = (calib['detail_box'][1] + calib['detail_box'][3]) // 2
            win_ui.scroll_client(hwnd, cx, cy, 10)
            time.sleep(0.7)
            imN, bmaxN = grab_detail_part(hwnd, calib)
            arrN = np.asarray(imN, dtype=np.int16)
            diff = view_diff(arrN, prev_arr)
            prev_arr = arrN
            if diff < 1.0:
                break
            pn = os.path.join(parts_dir, f'post_{pid:04d}_p{k+1}.png')
            imN.save(pn, dpi=(96, 96))
            parts.append(pn)
            if bmaxN < H - 35:
                break
    return parts


def cmd_details(calib, out_dir, max_posts=100000, max_screens=500):
    hwnd = calib['hwnd']
    win_ui.guard_input(hwnd, require_target_foreground=False)  # 置前前核验桌面；置前后由 bring_front 确认前台
    os.makedirs(out_dir, exist_ok=True)
    log_path = os.path.join(out_dir, 'details_log.jsonl')
    stop_path = os.path.join(os.path.dirname(os.path.abspath(log_path)), STOP_FILENAME)
    if os.path.exists(stop_path):
        os.remove(stop_path)

    # 支持断点续跑：已有日志中成功完成的数量作为起始偏移（仅在未重开窗口、列表位置连续时安全）
    done_ids = set()
    if os.path.exists(log_path):
        for line in open(log_path, encoding='utf-8'):
            if line.strip():
                r = json.loads(line)
                if r.get('ok'):
                    done_ids.add(r.get('feed_key'))
    total_done = 0

    def append_log(obj):
        with open(log_path, 'a', encoding='utf-8') as f:
            f.write(json.dumps(obj, ensure_ascii=False) + '\n')

    win_ui.bring_front(hwnd)
    assert ensure_feed(hwnd, calib), '起始不在朋友圈列表'
    scroll_to_top(hwnd, calib)

    cur_below_y = 0
    for screen_num in range(max_screens):
        if total_done >= max_posts or os.path.exists(stop_path):
            break
        win_ui.bring_front(hwnd)
        ensure_feed(hwnd, calib)
        imS = win_ui.grab_client_region(hwnd, calib['feed_box'])
        arrS = np.asarray(imS.convert('RGB'), dtype=np.int16)
        grayS = arrS.mean(axis=2)
        segs = segment_posts(arrS)
        todo = [s for s in segs if s['bbox'][3] > cur_below_y + 6]
        if not todo and not segs:
            win_ui.scroll_client(hwnd, *calib['scroll_point'], 2)
            time.sleep(0.5)
            continue
        for seg in todo:
            if total_done >= max_posts or os.path.exists(stop_path):
                break
            used = {json.loads(l)['id'] for l in open(log_path, encoding='utf-8') if l.strip()} if os.path.exists(log_path) else set()
            pid = 0
            while pid in used:
                pid += 1
            bx0, by0, bx1, by1 = seg['bbox']
            # 点击帖内偏左上方正文/媒体区，避开右侧分享来源栏
            click_cx = calib['feed_box'][0] + min(160, (bx1 - bx0) // 4)
            click_cy = calib['feed_box'][1] + (by0 + by1) // 2
            px_client = click_cx
            py_client = click_cy
            win_ui.click_client(hwnd, px_client, py_client)
            time.sleep(0.8)

            tries = 0
            while not is_detail_view(hwnd, calib) and tries < 2:
                tries += 1
                win_ui.click_client(hwnd, *calib['back_point'])
                time.sleep(0.6)
                ensure_feed(hwnd, calib)
                win_ui.click_client(hwnd, min(px_client + 120, calib['feed_box'][2] - 30), py_client)
                time.sleep(0.8)

            if is_detail_view(hwnd, calib):
                parts = capture_detail_full(hwnd, calib, pid, out_dir)
                win_ui.click_client(hwnd, *calib['back_point'])
                time.sleep(0.7)
                back_ok = False
                for _ in range(3):
                    imAfter = win_ui.grab_client_region(hwnd, calib['feed_box'])
                    if not is_detail_view(hwnd, calib) and view_diff(arrS, np.asarray(imAfter.convert('RGB'), dtype=np.int16)) < 8.0:
                        back_ok = True
                        break
                    win_ui.click_client(hwnd, *calib['back_point'])
                    time.sleep(0.7)
                append_log({'id': pid, 'parts': parts, 'feed_bbox': seg['bbox'], 'is_grey': seg['is_grey'],
                            'back_ok': back_ok, 'scr': screen_num, 'ok': True})
                total_done += 1
                if total_done % 10 == 0:
                    print(f'已完成 {total_done} 条详情采集', flush=True)
                if not back_ok:
                    raise RuntimeError('从详情返回后列表位置发生变化，安全停止以保护断点位置')
            else:
                win_ui.click_client(hwnd, *calib['back_point'])
                time.sleep(0.6)
                ensure_feed(hwnd, calib)
                append_log({'id': pid, 'ok': False, 'reason': 'not_detail_after_retries', 'scr': screen_num})

        # 锚点滚动：跟踪最后一条帖子的下沿到屏幕偏上位置
        if not segs:
            continue
        anchor = segs[-1]['bbox']
        ax0, ay0, ax1, ay1 = anchor
        tpl_gray = grayS[ay0:ay1]
        th = ay1 - ay0
        target_cy = max(60, (calib['feed_box'][3] - calib['feed_box'][1]) // 5)
        predicted = ay0 - 200
        landed_cy = None
        prev_arrN = arrS.copy()
        for it in range(12):
            win_ui.scroll_client(hwnd, *calib['scroll_point'], 2)
            time.sleep(0.6)
            arrN = np.asarray(win_ui.grab_client_region(hwnd, calib['feed_box']).convert('RGB'), dtype=np.int16)
            bcy, bsad = local_match_anchor(arrN.mean(axis=2), tpl_gray, predicted, radius=260)
            if 20 <= bcy <= target_cy + 80 and bsad < 14.0:
                landed_cy = bcy
                break
            if it >= 2 and view_diff(arrN, prev_arrN) < 0.3:
                break  # 列表已静止（可能到达底部）
            prev_arrN = arrN
            predicted = bcy - 200 if bsad < 18 else predicted - 200
        if landed_cy is None:
            bcy, bsad = local_match_anchor(arrN.mean(axis=2), tpl_gray, (ay0 + th) // 2, radius=th + 400)
            if bsad < 14.0:
                landed_cy = bcy
            else:
                print('未找到列表锚点，安全停止（已保存进度，可检查列表位置后续跑）')
                break
        cur_below_y = landed_cy + th

    print(f'details 采集结束：本次处理 {total_done} 条，日志 {log_path}')


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('cmd', choices=['feed-scan', 'details'])
    ap.add_argument('--calib', required=True)
    ap.add_argument('--out', required=True, help='采集输出工作目录（如 archive_work/capture）')
    ap.add_argument('--max-posts', type=int, default=100000)
    ap.add_argument('--max-screens', type=int, default=500)
    args = ap.parse_args()
    cal = load_calib(args.calib)
    if args.cmd == 'feed-scan':
        cmd_feed_scan(cal, args.out, max_screens=args.max_screens)
    else:
        cmd_details(cal, args.out, max_posts=args.max_posts, max_screens=args.max_screens)
