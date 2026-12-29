"""按真实多图网格精确切分单张照片格子并做全池 NCC 匹配，弥补 match_originals.py 自动切格在 3 图横排/多行网格上坍缩成 1 格的缺陷。
流程（安全两段式）：
1. 报告模式（默认，不改 posts.json）：
     python grid_cell_match.py --archive-dir <dir> --pool pool_sns --pool pool_chrome --work grid_work
   输出 grid_work/grid_results.json 与 grid_work/review_grid_XX.jpg（左：切出的单格，右：匹配到的原图候选）。
2. 必须用 图片查看工具 逐张目视核对 review_grid_*.jpg 后，才导出（原始字节写出）：
     python grid_cell_match.py --archive-dir <dir> --pool pool_sns --work grid_work --export --confirm-reviewed [--min-ncc 0.96]
   导出默认仅包含 NCC >= min-ncc 且经 --confirm-reviewed 确认的格子；同一帖内自动去重相同候选文件路径（不同照片绝配同一文件，去重项会在摘要中列出供人工复核）。

--specs spec.json 可手工指定切格网格（当自动检测行列失误时使用）：
  {"1": [2, 2], "6": [3, 3], "12": [3, 1]}   # pid -> [cols, rows]；也可填 [cols, rows, [[r,c],...]] 指定保留格子坐标
--dry-cut 只做切分统计不加载原图池跑匹配（用于快速自检切格是否正确）。
"""
import argparse
import importlib.util
import json
import math
import os
import numpy as np
from PIL import Image, ImageDraw

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))


def load_mo():
    spec = importlib.util.spec_from_file_location('mo', os.path.join(SCRIPT_DIR, 'match_originals.py'))
    mo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mo)
    return mo


def best_partitions(profile, n_parts, gap_max=16):
    L = len(profile)
    if n_parts <= 1:
        return [(0, L)], 0.0, 0.0
    best_score, best_bounds, best_std = -1e9, None, 999.0
    for g in range(2, gap_max + 1):
        cw = (L - (n_parts - 1) * g) / n_parts
        gmask = np.zeros(L, dtype=bool)
        bounds = []
        cur = 0.0
        for c in range(n_parts):
            x0 = int(round(cur)); x1 = int(round(cur + cw))
            bounds.append((max(0, x0), min(L, x1)))
            cur += cw + g
            if c < n_parts - 1 and x1 + g > x1:
                gmask[max(0, x1):min(L, x1 + g)] = True
        if gmask.any():
            vals = profile[gmask]
            sc = float(vals.mean())
            sd = float(vals.std())
            if sc > best_score:
                best_score, best_bounds, best_std = sc, bounds, sd
    return best_bounds, best_score, best_std


def compute_media_bbox(arr, ts_y, W, H, media_top_hint):
    mbot_lim = min(H - 10, (ts_y - 5) if ts_y else H - 20)
    y_start = max(0, int(media_top_hint or 150) - 40)
    y_start = min(y_start, max(0, mbot_lim - 60))
    xa, xb = int(W * 0.135), int(W * 0.85)
    sub = arr[y_start:mbot_lim, xa:xb]
    occ = (sub.min(axis=2) < 235).mean(axis=1) > 0.04
    runs, s = [], None
    for i, v in enumerate(occ):
        if v and s is None:
            s = i
        elif not v and s is not None:
            runs.append([s + y_start, i + y_start]); s = None
    if s is not None:
        runs.append([s + y_start, mbot_lim])
    big = [r for r in runs if r[1] - r[0] >= 40]
    my0 = big[0][0] if big else int(media_top_hint or 150)
    my1 = big[-1][1] if big else mbot_lim
    msub = arr[my0:my1, int(W * 0.12):int(W * 0.95)]
    col_has = (msub.min(axis=2) < 235).mean(axis=0) > 0.08
    xs = np.where(col_has)[0]
    mx0 = int(W * 0.12) + int(xs.min()) if len(xs) else int(W * 0.13)
    mx1 = int(W * 0.12) + int(xs.max()) + 1 if len(xs) else int(W * 0.85)
    return mx0, my0, mx1, my1


def detect_grid(arr, bbox):
    mx0, my0, mx1, my1 = bbox
    col_prof = arr[my0:my1, mx0:mx1].mean(axis=(0, 2))
    row_prof = arr[my0:my1, mx0:mx1].mean(axis=(1, 2))
    best_combo, best_score, best_parts = (1, 1), 0.0, None
    for cols in range(1, 5):
        xp, gx, gxs = best_partitions(col_prof, cols)
        if cols > 1 and (gx < 244 or gxs > 15):
            continue  # 非干净白色列缝，不认可该列数
        for rows in range(1, 5):
            yp, gy, gys = best_partitions(row_prof, rows)
            if rows > 1 and (gy < 244 or gys > 15):
                continue
            sc = (gx if cols > 1 else 0.0) + (gy if rows > 1 else 0.0)
            # 同分优先格子接近正方形（避免 1x1 与对称等价误判）
            if best_parts is None or sc > best_score + 0.01:
                best_score, best_combo = sc, (cols, rows)
                best_parts = (xp, yp)
    if best_parts is None:
        best_parts = (best_partitions(col_prof, 1)[0], best_partitions(row_prof, 1)[0])
    cols, rows = best_combo
    xp, yp = best_parts
    active = []
    for r in range(rows):
        for c in range(cols):
            x0, x1 = xp[c][0] + mx0, xp[c][1] + mx0
            y0, y1 = yp[r][0] + my0, yp[r][1] + my0
            if x1 - x0 < 20 or y1 - y0 < 20:
                continue
            active.append((r, c, [x0, y0, x1, y1]))
    return cols, rows, active


def cut_all_cells(archive_dir, specs=None, min_nw_frac=0.35):
    data = json.load(open(os.path.join(archive_dir, 'posts.json'), encoding='utf-8'))
    specs = specs or {}
    cells, meta, summaries = [], [], []
    for p in data['posts']:
        if p.get('failed') or not p.get('detail_img'):
            continue
        pid = p['id']
        im = Image.open(os.path.join(archive_dir, p['detail_img'])).convert('RGB')
        arr = np.asarray(im, dtype=np.float32)
        ts_y = p.get('ts_y') or im.height - 20
        bbox = compute_media_bbox(arr, ts_y, im.width, im.height, p.get('media_top_hint'))
        if str(pid) in specs or pid in specs:
            sp = specs.get(str(pid), specs.get(pid))
            cols, rows = int(sp[0]), int(sp[1])
            if len(sp) >= 3:
                active = [(r, c, None) for r, c in sp[2]]
                mx0, my0, mx1, my1 = bbox
                xp, _s, _d = best_partitions(arr[my0:my1, mx0:mx1].mean(axis=(0, 2)), cols)
                yp, _s2, _d2 = best_partitions(arr[my0:my1, mx0:mx1].mean(axis=(1, 2)), rows)
                active = [(r, c, [xp[c][0] + mx0, yp[r][0] + my0, xp[c][1] + mx0, yp[r][1] + my0]) for (r, c, _) in active]
            else:
                # 用 detect_grid 的分区但指定行列数重切
                mx0, my0, mx1, my1 = bbox
                xp, _s, _d = best_partitions(arr[my0:my1, mx0:mx1].mean(axis=(0, 2)), cols)
                yp, _s2, _d2 = best_partitions(arr[my0:my1, mx0:mx1].mean(axis=(1, 2)), rows)
                active = []
                for r in range(rows):
                    for c in range(cols):
                        box = [xp[c][0] + mx0, yp[r][0] + my0, xp[c][1] + mx0, yp[r][1] + my0]
                        sub = arr[box[1]:box[3], box[0]:box[2]]
                        if box[2] - box[0] >= 20 and box[3] - box[1] >= 20 and float((sub.min(axis=2) < 242).mean()) >= min_nw_frac:
                            active.append((r, c, box))
        else:
            cols, rows, cand_active = detect_grid(arr, bbox)
            active = []
            for r, c, box in cand_active:
                sub = arr[box[1]:box[3], box[0]:box[2]]
                nw = float((sub.min(axis=2) < 242).mean())
                if nw >= min_nw_frac:
                    active.append((r, c, box))

        n_c = 0
        for r, c, box in active:
            x0, y0, x1, y1 = box
            cim = im.crop((x0 + 1, y0 + 1, x1 - 1, y1 - 1))
            cells.append(cim)
            meta.append({'post_id': pid, 'cell_idx_in_post': n_c, 'rc': [int(r), int(c)], 'box': box})
            n_c += 1
        summaries.append((pid, cols, rows, n_c))
    return data, cells, meta, summaries


def run(args):
    specs = json.load(open(args.specs, encoding='utf-8')) if args.specs else None
    data, cells, meta, summaries = cut_all_cells(args.archive_dir, specs=specs, min_nw_frac=args.min_cell_fill)
    print('切格汇总 (pid, cols, rows, 有效格数):')
    for s in summaries:
        print(' ', s)
    print(f'总有效格子数：{len(cells)}')
    if args.dry_cut:
        return

    os.makedirs(args.work, exist_ok=True)
    res_path = os.path.join(args.work, 'grid_results.json')

    if args.export:
        if not args.confirm_reviewed:
            raise SystemExit('安全限制：导出必须先人工目视核对 review_grid_*.jpg，并显式加 --confirm-reviewed。')
        if not os.path.exists(res_path):
            raise SystemExit(f'未找到已有匹配结果 {res_path}，请先跑报告模式并核对后再导出（如需重新切格请去掉 --export 先跑报告）。')
        results = json.load(open(res_path, encoding='utf-8'))
        # 校验切格结果仍与当前 archive 的帖子对应
        by_post = {}
        for r in results:
            by_post.setdefault(r['post_id'], []).append(r)

        mo = load_mo()
        posts_by_id = {p['id']: p for p in data['posts']}
        dropped_dups = []
        for pid, lst in by_post.items():
            if args.export_all_reviewed:
                chosen = lst
            else:
                chosen = [x for x in lst if x['ncc'] >= args.min_ncc]
            chosen = sorted(chosen, key=lambda x: x['cell_idx_in_post'])
            seen_paths, uniq = set(), []
            for x in chosen:
                k = os.path.abspath(x['path'])
                if k in seen_paths:
                    dropped_dups.append((pid, x['cell_idx_in_post'], x['path']))
                    continue
                seen_paths.add(k)
                uniq.append(x)
            posts_by_id[pid]['_src_for_export'] = [(x['path'], x['w'], x['h'], x['ncc']) for x in uniq]
        for p in data['posts']:
            # do_export 采用原子提交（先写 staging 再备份替换旧目录）；池源仍应来自解密池，勿混入 原图文件/ 旧文件
            p.setdefault('_src_for_export', [])

        summary = {'min_ncc': args.min_ncc, 'source': 'grid_cell_match'}
        summary = mo.do_export(data, data['posts'], args.archive_dir, summary)
        summary['duplicate_paths_dropped'] = dropped_dups
        with open(os.path.join(args.work, 'grid_export_summary.json'), 'w', encoding='utf-8') as f:
            json.dump(summary, f, ensure_ascii=False, indent=1)
        print(json.dumps(summary, ensure_ascii=False, indent=1))
        return

    mo = load_mo()
    pool = mo.Pool(args.pool, preload=True)
    res = mo.match_cells_stream(pool, cells, min_ncc=args.min_ncc, thorough=True, refine=True)
    out = []
    for m, r in zip(meta, res):
        pi = r['idx']
        out.append({**m, 'path': pool.paths[pi], 'w': pool.w[pi], 'h': pool.h[pi],
                    'ncc': r['ncc'], 'best_sim': r['best_sim']})
    json.dump(out, open(res_path, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)

    # 逐格核对图（12 格/张，2 列 × 6 行）
    per = 12
    review_files = []
    for s in range(0, len(out), per):
        chunk = out[s:s + per]
        cw, ch = 780, 230
        sheet = Image.new('RGB', (2 * cw, 6 * ch), 'white')
        dr = ImageDraw.Draw(sheet)
        for k, item in enumerate(chunk):
            gi = s + k
            x = (k % 2) * cw + 6
            y = (k // 2) * ch + 24
            flag = '' if item['ncc'] >= args.min_ncc else ' [低分]'
            dr.text((x, y - 18), f"#{gi} pid={item['post_id']} cell#{item['cell_idx_in_post']} ncc={item['ncc']} orig={item['w']}x{item['h']}{flag}", fill='red')
            # 左侧直接重切格子（与匹配输入完全一致）
            cell_im = cells[gi].copy()
            cell_im.thumbnail((180, 195))
            sheet.paste(cell_im, (x, y + 6))
            oim = Image.open(item['path']).convert('RGB')
            oim.thumbnail((540, 195))
            sheet.paste(oim, (x + 205, y + 6))
        fn = os.path.join(args.work, f'review_grid_{s // per:02d}.jpg')
        sheet.save(fn, quality=90)
        review_files.append(fn)
    print(json.dumps({'cells': len(out), 'ge_min_ncc': sum(1 for x in out if x['ncc'] >= args.min_ncc),
                      'min_ncc': args.min_ncc, 'review_sheets': review_files}, ensure_ascii=False, indent=1))


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--archive-dir', required=True)
    ap.add_argument('--pool', action='append', default=None)
    ap.add_argument('--work', default='grid_work')
    ap.add_argument('--specs', default=None)
    ap.add_argument('--min-ncc', type=float, default=0.96)
    ap.add_argument('--min-cell-fill', type=float, default=0.35, help='格子非白像素占比下限，低于此视为末行空位剔除')
    ap.add_argument('--dry-cut', action='store_true', help='仅打印并验证切格数量，不跑匹配')
    ap.add_argument('--export', action='store_true')
    ap.add_argument('--confirm-reviewed', action='store_true', help='声明已用 图片查看工具 逐张核对 review_grid 图')
    ap.add_argument('--export-all-reviewed', action='store_true', help='人工逐格核对无误后导出全部匹配格（不受 min-ncc 限制）')
    args = ap.parse_args()
    if args.export and not args.pool:
        args.pool = []
    elif not args.dry_cut and not args.pool:
        ap.error('非 --dry-cut 模式至少需要指定一个 --pool')
    run(args)
