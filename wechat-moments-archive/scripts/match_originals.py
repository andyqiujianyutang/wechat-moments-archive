"""把帖子里的每一张图与微信原图池做高置信匹配，并将原图文件按原始字节导出（不二次编码/裁剪原图）。

核心经验（已实战验证）：
1. 详情/网格里的展示格子常是原图的中心裁切或带播放按钮遮罩。匹配时必须把池图 crop_ar 到格子的宽高比再算 NCC，
   不能惩罚宽高比差，也不能裁掉中心圆（只在遮罩变体里单独算一份再取 max 以排除视频播放按钮干扰）。
2. 同一画面在池里可能有 276x276 方缩略图、540x720 浏览图、1440x1920 原图等多个版本：先按视觉相似度找到同图集合，
   再在 ncc >= max(min_ncc, best_s - 0.012) 的候选中选像素数 w*h 最大、字节数最大的那份。
3. 低置信结果绝不盲目导出：自动尝试多种切分候选救援，剩余低于 min_ncc 的生成核对图供人工目视确认，
   可通过 overrides.json 指定/修正某帖的原图文件列表，或用 --accept-low-ncc 在人工核对后放行。
4. 内存安全：预加载池图片前检查可用物理内存；矩阵流式构建即用即弃（不缓存大量矩阵），NCC 整块向量化计算。
"""
import argparse
import csv
import hashlib
import io
import json
import math
import os
import zipfile
from PIL import Image, ImageDraw
import numpy as np

SZ = 48


def avail_phys_gb():
    try:
        import ctypes

        class M(ctypes.Structure):
            _fields_ = [('dwLength', ctypes.c_ulong), ('dwMemoryLoad', ctypes.c_ulong),
                        ('ullTotalPhys', ctypes.c_ulonglong), ('ullAvailPhys', ctypes.c_ulonglong),
                        ('a1', ctypes.c_ulonglong), ('a2', ctypes.c_ulonglong),
                        ('a3', ctypes.c_ulonglong), ('a4', ctypes.c_ulonglong), ('a5', ctypes.c_ulonglong)]
        m = M(); m.dwLength = ctypes.sizeof(M)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
        return m.ullAvailPhys / 1e9
    except Exception:
        return 8.0


class Pool:
    def __init__(self, pool_dirs, preload=True):
        files_map = {}
        for d in pool_dirs:
            if not os.path.isdir(d):
                print(f'[warn] 池目录不存在：{d}')
                continue
            for fn in sorted(os.listdir(d)):
                fp = os.path.join(d, fn)
                if not os.path.isfile(fp):
                    continue
                with open(fp, 'rb') as f:
                    head = f.read(4)
                if not (head[:3] == b'\xff\xd8\xff' or head[:4] == b'\x89PNG'):
                    continue  # 跳过 pool_index.json / 清单等非图片文件
                h = hashlib.md5(open(fp, 'rb').read()).hexdigest()
                if h not in files_map:
                    files_map[h] = (fp, os.path.getsize(fp), h)
        self.paths, self.w, self.h, self.sz = [], [], [], []
        self.ims = []
        est_gb = len(files_map) * 0.0025
        do_preload = preload and avail_phys_gb() > max(6.0, est_gb * 1.8)
        print(f'池去重后文件数：{len(files_map)}，可用物理内存 {avail_phys_gb():.1f}GB，预加载解码图={do_preload}', flush=True)
        for fp, sz, h in files_map.values():
            try:
                im = Image.open(fp)
                im.load()
                im = im.convert('RGB')
                self.paths.append(fp); self.w.append(im.width); self.h.append(im.height); self.sz.append(sz)
                self.ims.append(im if do_preload else fp)
            except Exception:
                continue
        self.n = len(self.paths)
        if self.n == 0:
            raise ValueError(
                f'原图池为空：{list(pool_dirs)} 中未找到任何可读的 JPG/PNG 图片。'
                '请先用 sns_cache.py decrypt / chromium_jpegs.py 建立原图池，并核对 --pool 目录')
        # 匹配专用小缩略图（最大边 192px）：极小内存、极快裁切；导出时仍用完整原始文件
        self.thumbs = [self.get_im(i).copy() for i in range(self.n)]
        for t in self.thumbs:
            t.thumbnail((192, 192), Image.BILINEAR)
        self.w_arr = np.array(self.w)
        self.h_arr = np.array(self.h)
        self.sz_arr = np.array(self.sz)

    def get_im(self, i):
        it = self.ims[i]
        if isinstance(it, str):
            return Image.open(it).convert('RGB')
        return it


def crop_ar(im, ar_t, off=0.5):
    w, h = im.size
    ar = w / h
    if abs(ar - ar_t) < 0.003:
        return im
    if ar > ar_t:
        nw = max(8, int(round(h * ar_t))); mx = w - nw
        x0 = int(round(mx * off))
        return im.crop((x0, 0, x0 + nw, h))
    nh = max(8, int(round(w / ar_t))); my = h - nh
    y0 = int(round(my * off))
    return im.crop((0, y0, w, y0 + nh))


def make_vecs(A, mode='full'):
    n = A.shape[0]
    if mode == 'play':
        yy, xx = np.mgrid[0:SZ, 0:SZ]
        m2 = (xx >= 1) & (xx < SZ - 1) & (yy >= 1) & (yy < SZ - 1) & (
            ((xx - (SZ - 1) / 2) ** 2 + (yy - (SZ - 1) / 2) ** 2) / (SZ * SZ) > 0.27 ** 2)
        m3 = np.broadcast_to(m2[:, :, None], (SZ, SZ, 3)).reshape(-1)
        v = A.reshape(n, -1)[:, m3].astype(np.float32)
    else:
        v = A[:, 1:SZ - 1, 1:SZ - 1, :].reshape(n, -1).astype(np.float32)
    v -= v.mean(axis=1, keepdims=True)
    v /= (np.linalg.norm(v, axis=1, keepdims=True) + 1e-6)
    return v


# 44 档对数等距标准宽高比（相邻比约 1.05，最大拉伸畸变 <3%，对 NCC 影响极小，矩阵桶数恒定）
AR_GRID = np.exp(np.linspace(np.log(0.35), np.log(2.8), 44))


def snap_ar(ar):
    return float(AR_GRID[int(np.argmin(np.abs(np.log(AR_GRID) - np.log(max(0.05, ar)))))])


def match_cells_stream(pool, cells, min_ncc=0.96, thorough=False, refine=True):
    """两阶段匹配（query × pool 双分块，内存上限可控）：
    A. 流式分块矩阵：直接拉伸(full/play 双掩码) + 44 档标准宽高比中心裁切；
      任一时刻仅驻留 ≤64MB 的相似度块与一个池批向量，绝不构建 (nq × pool.n) 全量矩阵。
    B. 对仍未达标（或 thorough=True）的格子，在各自前 300 名候选上按精确宽高比与多偏移精修。
    耗时只随池子规模和未达标格子数线性增长，与格子宽高比种类无关。
    """
    if not cells:
        return []
    nq, P = len(cells), pool.n
    # 单块矩阵上限约 64MB(float32)，池向量批上限约 48MB
    qb = max(16, min(256, (64 * 1024 * 1024) // max(1, P * 4)))
    pb = max(128, min(2048, (48 * 1024 * 1024) // (SZ * SZ * 3 * 4)))
    buckets = sorted({snap_ar(c.width / c.height) for c in cells})
    b_of_q = [buckets.index(snap_ar(c.width / c.height)) for c in cells]

    best_idx_list, best_ncc_list, best_sim_max = [], [], []
    for qs in range(0, nq, qb):
        qe = min(nq, qs + qb)
        sub_cells = cells[qs:qe]
        q_imgs = np.stack([np.asarray(c.resize((SZ, SZ), Image.BILINEAR), dtype=np.float32) for c in sub_cells])
        q_full, q_play = make_vecs(q_imgs, 'full'), make_vecs(q_imgs, 'play')
        bs = np.zeros((qe - qs, P), dtype=np.float32)
        rows_by_bucket = {bi: np.array([q - qs for q in range(qs, qe) if b_of_q[q] == bi], dtype=int)
                          for bi in range(len(buckets))}
        for ps in range(0, P, pb):
            pe = min(P, ps + pb)
            A_pc = np.empty((pe - ps, SZ, SZ, 3), dtype=np.float32)
            for k, j in enumerate(range(ps, pe)):
                A_pc[k] = np.asarray(pool.thumbs[j].resize((SZ, SZ), Image.BILINEAR), dtype=np.float32)
            Vf, Vp = make_vecs(A_pc, 'full'), make_vecs(A_pc, 'play')
            bs[:, ps:pe] = np.maximum(bs[:, ps:pe], (Vf @ q_full.T).T)
            bs[:, ps:pe] = np.maximum(bs[:, ps:pe], (Vp @ q_play.T).T)
            Vb = None
            for bi, ar_t in enumerate(buckets):
                rows = rows_by_bucket[bi]
                if len(rows) == 0:
                    continue
                for k, j in enumerate(range(ps, pe)):
                    A_pc[k] = np.asarray(crop_ar(pool.thumbs[j], ar_t, 0.5).resize((SZ, SZ), Image.BILINEAR), dtype=np.float32)
                Vb = make_vecs(A_pc, 'full')
                sim = (Vb @ q_full[rows].T).T
                view = bs[:, ps:pe]
                view[rows] = np.maximum(view[rows], sim)
            del A_pc, Vf, Vp, Vb

        for li in range(qe - qs):
            sim = bs[li]
            b_s = float(sim.max())
            thr = b_s - 0.012 if b_s < min_ncc else max(min_ncc, b_s - 0.012)
            good = np.where(sim >= thr)[0]
            if len(good) == 0:
                good = np.array([int(np.argmax(sim))])
            areas = pool.w_arr[good].astype(np.int64) * pool.h_arr[good].astype(np.int64)
            bidx = int(good[np.argmax(areas * 100000 + pool.sz_arr[good])])
            best_idx_list.append(bidx)
            best_ncc_list.append(float(sim[bidx]))
            best_sim_max.append(b_s)

        # B. 精确宽高比 + 多偏移精修：只在本批前 300 名池候选上计算
        if refine and (thorough or any(best_sim_max[i] < min_ncc for i in range(qs, qe))):
            for li in range(qe - qs):
                qi = qs + li
                if not thorough and best_sim_max[qi] >= min_ncc:
                    continue
                cell = cells[qi].convert('RGB')
                exact_ar = cell.width / cell.height
                a64 = np.asarray(cell.resize((SZ, SZ), Image.BILINEAR), dtype=np.float32)[None, ...]
                vf, vp = make_vecs(a64, 'full')[0], make_vecs(a64, 'play')[0]
                top_c = np.argsort(-bs[li])[:300]
                cand_sims = bs[li, top_c].copy()
                A_loc = np.empty((len(top_c), SZ, SZ, 3), dtype=np.float32)
                for af in (0.96, 1.0, 1.04):
                    ar_t = exact_ar * af
                    for off in (0.5, 0.3, 0.7):
                        for k, pi in enumerate(top_c):
                            A_loc[k] = np.asarray(crop_ar(pool.thumbs[pi], ar_t, off).resize((SZ, SZ), Image.BILINEAR), dtype=np.float32)
                        s_loc = np.maximum(make_vecs(A_loc, 'full') @ vf, make_vecs(A_loc, 'play') @ vp)
                        cand_sims = np.maximum(cand_sims, s_loc)
                del A_loc
                lb_s = float(cand_sims.max())
                if lb_s > best_sim_max[qi] or lb_s >= min_ncc:
                    thr = lb_s - 0.012 if lb_s < min_ncc else max(min_ncc, lb_s - 0.012)
                    good_k = np.where(cand_sims >= thr)[0]
                    if len(good_k) == 0:
                        good_k = np.array([int(np.argmax(cand_sims))])
                    t_areas = pool.w_arr[top_c[good_k]].astype(np.int64) * pool.h_arr[top_c[good_k]].astype(np.int64)
                    pick_k = int(good_k[np.argmax(t_areas * 100000 + pool.sz_arr[top_c[good_k]])])
                    if cand_sims[pick_k] >= best_ncc_list[qi] or best_ncc_list[qi] < min_ncc:
                        best_idx_list[qi] = int(top_c[pick_k])
                        best_ncc_list[qi] = float(cand_sims[pick_k])
                        best_sim_max[qi] = max(best_sim_max[qi], float(cand_sims[pick_k]))
        del bs, q_full, q_play, q_imgs

    return [{'idx': best_idx_list[i], 'ncc': round(float(best_ncc_list[i]), 4),
             'best_sim': round(float(best_sim_max[i]), 4)} for i in range(nq)]


def split_cells_grid(mim):
    arr = np.asarray(mim.convert('RGB'), dtype=np.float32)
    H, W = arr.shape[:2]
    row_mean = arr.mean(axis=(1, 2))
    non_gutter_row = row_mean < 243.0

    def runs_of(mask, min_len=30):
        out, s = [], None
        for i, v in enumerate(mask):
            if v and s is None:
                s = i
            elif not v and s is not None:
                if i - s >= min_len:
                    out.append((s, i))
                s = None
        if s is not None and len(mask) - s >= min_len:
            out.append((s, len(mask)))
        return out

    row_runs = runs_of(non_gutter_row, 30) or [(0, H)]
    raw_cells = []
    for r0, r1 in row_runs:
        band = arr[r0:r1]
        col_mean = band.mean(axis=(0, 2))
        cruns = runs_of(col_mean < 243.0, 30) or [(0, W)]
        for c0, c1 in cruns:
            cw, ch = c1 - c0, r1 - r0
            if cw >= 140 and ch >= 140 and cw / ch < 2.4 and ch / cw < 2.4:
                raw_cells.append((c0, r0, c1, r1))
    if len(raw_cells) > 1:
        max_area = max((c[2] - c[0]) * (c[3] - c[1]) for c in raw_cells)
        filtered = [c for c in raw_cells if (c[2] - c[0]) * (c[3] - c[1]) >= 0.20 * max_area]
        keep = []
        for i, a in enumerate(filtered):
            overlap_bad = False
            for j, b in enumerate(filtered):
                if i == j:
                    continue
                ix0, iy0 = max(a[0], b[0]), max(a[1], b[1])
                ix1, iy1 = min(a[2], b[2]), min(a[3], b[3])
                inter = max(0, ix1 - ix0) * max(0, iy1 - iy0)
                aa = (a[2] - a[0]) * (a[3] - a[1]); ba = (b[2] - b[0]) * (b[3] - b[1])
                if inter / min(aa, ba) > 0.6 and ba >= aa:
                    overlap_bad = True
                    break
            if not overlap_bad:
                keep.append(a)
        raw_cells = keep
    if not raw_cells:
        raw_cells = [(0, 0, W, H)]
    return [mim.crop(c) for c in raw_cells]


def tight_nonwhite_box(im, white_thr=244, frac=0.10):
    arr = np.asarray(im.convert('RGB'), dtype=np.float32)
    nonw = arr.min(axis=2) < white_thr
    rows = np.where(nonw.mean(axis=1) > frac)[0]
    if not len(rows):
        return (0, 0, im.width, im.height)
    ry0, ry1 = int(rows[0]), int(rows[-1]) + 1
    cols = np.where(nonw[rows[0]:rows[-1] + 1].mean(axis=0) > frac)[0]
    if not len(cols):
        return (0, ry0, im.width, ry1)
    return (int(cols[0]), ry0, int(cols[-1]) + 1, ry1)


def white_gutter_cols(im, min_w=95, white_thr=250, col_white_frac=0.012):
    arr = np.asarray(im.convert('RGB'), dtype=np.float32)
    nonw = arr.min(axis=2) < white_thr
    is_content = nonw.mean(axis=0) > col_white_frac
    runs, s = [], None
    W = arr.shape[1]
    for x, v in enumerate(is_content):
        if v and s is None:
            s = x
        elif not v and s is not None:
            if x - s >= min_w:
                runs.append((s, x))
            s = None
    if s is not None and W - s >= min_w:
        runs.append((s, W))
    merged = []
    for r in runs:
        if merged and r[0] - merged[-1][1] < 6:
            merged[-1] = (merged[-1][0], r[1])
        else:
            merged.append(list(r))
    out = []
    for c0, c1 in merged:
        band = arr[:, c0:c1]
        ys = np.where((band.min(axis=2) < white_thr).mean(axis=1) > col_white_frac)[0]
        if len(ys):
            out.append(im.crop((c0, int(ys[0]), c1, int(ys[-1]) + 1)))
    return out


def detail_media_bands(post, archive_dir):
    """从无损详情图中提取正文与时间戳之间的候选媒体行带（不依赖固定 y 坐标）。"""
    dp = post.get('detail_img')
    if not dp:
        return []
    fp = os.path.join(archive_dir, dp)
    if not os.path.exists(fp):
        return []
    im = Image.open(fp).convert('RGB')
    H, W = im.size
    y_end = (post['ts_y'] - 14) if post.get('ts_y') else H - 30
    y_start_lo = 190 if H < 700 else 180
    if post.get('media_top_hint'):
        y_start_lo = max(170, min(y_end - 80, int(post['media_top_hint']) - 120))
    arr = np.asarray(im.crop((0, y_start_lo, W, y_end)), dtype=np.float32)
    # 整行白间隔（允许 >98.5% 像素 >=248）切行段，合并间隔小于 12px 的相邻行段
    is_white_row = (arr.min(axis=2) >= 247).mean(axis=1) >= 0.985
    runs, s = [], None
    L = arr.shape[0]
    for i, ws in enumerate(is_white_row):
        if not ws and s is None:
            s = i
        elif ws and s is not None:
            runs.append([s + y_start_lo, i + y_start_lo])
            s = None
    if s is not None:
        runs.append([s + y_start_lo, y_end])
    merged = []
    for r in runs:
        if merged and r[0] - merged[-1][1] <= 12:
            merged[-1][1] = r[1]
        else:
            merged.append(r)
    # 按面积/高度过滤小文字碎片行，优先取最后 3 个高度 >= 70 的块以及包含大块的下界并集
    big = [r for r in merged if r[1] - r[0] >= 70]
    cands = []
    for r0, r1 in big[-3:]:
        crop = im.crop((int(W * 0.13), r0, int(W * 0.95), r1))
        tb = tight_nonwhite_box(crop, frac=0.06)
        if tb[3] - tb[1] >= 60 and tb[2] - tb[0] >= 60:
            cands.append(crop.crop(tb))
    # 若最后几个块连起来像一张完整白底大图（如表格/讲义），也加一个合并候选
    if len(big) >= 2:
        r0, r1 = big[-min(len(big), 3)][0], big[-1][1]
        crop = im.crop((int(W * 0.13), r0, int(W * 0.95), r1))
        tb = tight_nonwhite_box(crop, frac=0.015)
        if tb[3] - tb[1] >= 90:
            cands.append(crop.crop(tb))
    # 去重尺寸完全相同的候选
    uniq, seen_sz = [], set()
    for c in cands:
        if c.size not in seen_sz:
            seen_sz.add(c.size)
            uniq.append(c)
    return uniq[:5]


def candidate_layouts(post, archive_dir):
    """为一个帖子生成多套候选切分（用于低置信救援）。"""
    layouts = []
    mfp = post.get('media')
    if mfp and os.path.exists(os.path.join(archive_dir, mfp)):
        mim = Image.open(os.path.join(archive_dir, mfp)).convert('RGB')
        layouts.append(('media_whole', [mim]))
        layouts.append(('media_grid', split_cells_grid(mim)))
        tb = mim.crop(tight_nonwhite_box(mim))
        w, h = tb.size
        for k in (2, 3):
            if w > k * 110 and h >= 100 and w / h < k * 1.2:
                cw = w // k
                layouts.append((f'media_{k}col', [tb.crop((i * cw + (2 if i else 0), 0, (i + 1) * cw - (2 if i < k - 1 else 0), h)) for i in range(k)]))
    # 文章/引用卡片：宽条卡片只取左侧方形小缩略图
    src = post.get('source') or ''
    if '公众号' in src:
        for name, cs in list(layouts):
            if cs and cs[0].width / max(1, cs[0].height) > 2.5:
                c0 = cs[0]
                layouts.append(('card_left_sq', [c0.crop((0, 0, min(c0.width, c0.height), c0.height))]))

    for b in detail_media_bands(post, archive_dir):
        w, h = b.size
        layouts.append(('detail_band_whole', [b]))
        cols = white_gutter_cols(b)
        if len(cols) >= 2:
            layouts.append((f'gutter_{len(cols)}col', cols))
        for k in (2, 3):
            if w >= k * 95 and h >= 90:
                cw = w // k
                layouts.append((f'band_{k}col', [b.crop((i * cw + (2 if i else 0), 0, (i + 1) * cw - (2 if i < k - 1 else 0), h)) for i in range(k)]))
        if w / max(1, h) > 3.0 and h >= 60:
            layouts.append(('band_card_sq', [b.crop((0, 0, min(w, h), min(w, h)))]))

    # 去重（按每个格子的尺寸+首像素哈希粗去重）
    uniq_layouts, seen = [], set()
    for name, cs in layouts:
        if not cs:
            continue
        sig = tuple((c.width, c.height, hash(c.tobytes()[:2000])) for c in cs)
        if sig not in seen:
            seen.add(sig)
            uniq_layouts.append((name, cs))
    return uniq_layouts


def classify(w, h):
    m = max(w, h)
    if m >= 1000:
        return '高清原图(≥1000px)'
    if m >= 500:
        return '浏览尺寸原文件(500-999px)'
    return '缩略尺寸原文件(<500px)'


def save_review_sheets(pairs, out_dir, prefix="review"):
    """pairs: [(label, cell_im_or_None, orig_path)]"""
    if not pairs:
        return []
    saved = []
    per_sheet = 20
    for s_idx in range(0, len(pairs), per_sheet):
        chunk = pairs[s_idx:s_idx + per_sheet]
        cols = 4
        rows = (len(chunk) + cols - 1) // cols
        sheet = Image.new('RGB', (cols * 560, rows * 275), 'white')
        d = ImageDraw.Draw(sheet)
        for k, (lbl, cim, opath) in enumerate(chunk):
            cx, cy = (k % cols) * 560, (k // cols) * 275
            if cim is not None:
                c2 = cim.copy(); c2.thumbnail((240, 205))
                sheet.paste(c2, (cx + 5, cy + 50))
            o = Image.open(opath).convert('RGB'); o.thumbnail((240, 205))
            sheet.paste(o, (cx + 290, cy + 50))
            d.text((cx + 5, cy + 10), f'#{s_idx + k} {lbl}', fill='black')
            d.text((cx + 5, cy + 28), f'orig {Image.open(opath).size}', fill='gray')
        sp = os.path.join(out_dir, f'{prefix}_sheet_{s_idx//per_sheet:02d}.jpg')
        sheet.save(sp, quality=85)
        saved.append(sp)
    return saved


def run_match(archive_dir, pool_dirs, work_dir, min_ncc=0.96, thorough=False, accept_low_ncc=False, overrides_path=None):
    os.makedirs(work_dir, exist_ok=True)
    posts_file = os.path.join(archive_dir, 'posts.json')
    data = json.load(open(posts_file, encoding='utf-8'))
    posts = data['posts']
    pool = Pool(pool_dirs, preload=True)

    overrides = {'posts': {}, 'exclude': []}
    if overrides_path and os.path.exists(overrides_path):
        overrides = json.load(open(overrides_path, encoding='utf-8'))
    ov_posts = {int(k): v for k, v in overrides.get('posts', {}).items()}
    excl_set = set(overrides.get('exclude', []))

    active_posts = [p for p in posts if p['id'] not in ov_posts and p['id'] not in excl_set]

    # ---------- 1) 主批次：每个帖子的网格切分格子 + 整图候选，一次性去重后流式匹配 ----------
    query_cells = []
    cell_key_to_qidx = {}

    def qid_of(cell_im):
        key = (cell_im.width, cell_im.height, hashlib.md5(cell_im.tobytes()).hexdigest())
        if key not in cell_key_to_qidx:
            cell_key_to_qidx[key] = len(query_cells)
            query_cells.append(cell_im)
        return cell_key_to_qidx[key]

    per_post_q = {}
    for p in active_posts:
        pid = p['id']
        mfp = p.get('media')
        if mfp and os.path.exists(os.path.join(archive_dir, mfp)):
            mim = Image.open(os.path.join(archive_dir, mfp)).convert('RGB')
            cells = split_cells_grid(mim)
            per_post_q[pid] = ('cells', [qid_of(c) for c in cells], qid_of(mim), mim)
        else:
            per_post_q[pid] = ('none', [], None, None)

    print(f'主批次唯一待匹配格子数：{len(query_cells)}，开始流式匹配...', flush=True)
    prim_res = match_cells_stream(pool, query_cells, min_ncc=min_ncc, thorough=thorough)

    def make_chosen(qids):
        out = []
        for qi in qids:
            r = prim_res[qi]
            out.append({'path': pool.paths[r['idx']], 'w': pool.w[r['idx']], 'h': pool.h[r['idx']],
                        'ncc': r['ncc'], 'cell_im': query_cells[qi]})
        return out

    final_cells = {}
    need_rescue = []
    for p in active_posts:
        pid = p['id']
        kind, qids, whole_q, mim = per_post_q[pid]
        chosen = make_chosen(qids) if kind == 'cells' else []
        # 整图单图捷径：分割 <=2 格且整图自身匹配极好（>=0.985）且宽高比吻合时，视为单张原图
        if whole_q is not None and len(qids) <= 2:
            rw = prim_res[whole_q]
            wr, hr = pool.w[rw['idx']], pool.h[rw['idx']]
            mar = mim.width / mim.height
            if rw['ncc'] >= 0.985 and abs((wr / hr) / mar - 1.0) < 0.08:
                chosen = [{'path': pool.paths[rw['idx']], 'w': wr, 'h': hr, 'ncc': rw['ncc'], 'cell_im': mim}]
        final_cells[pid] = chosen
        min_n = min((c['ncc'] for c in chosen), default=0.0)
        if min_n < min_ncc or not chosen:
            need_rescue.append(p)

    print(f'主批次达标 {len(active_posts) - len(need_rescue)} 帖；自动多候选救援 {len(need_rescue)} 帖...', flush=True)

    # ---------- 2) 救援批次：所有候选布局的格子全局去重后只跑一次批匹配 ----------
    if need_rescue:
        res_layouts = {}
        uniq_res_cells, res_key_to_idx = [], {}

        def rq_of(cell_im):
            key = (cell_im.width, cell_im.height, hashlib.md5(cell_im.tobytes()).hexdigest())
            if key not in res_key_to_idx:
                res_key_to_idx[key] = len(uniq_res_cells)
                uniq_res_cells.append(cell_im)
            return res_key_to_idx[key]

        for p in need_rescue:
            lays = candidate_layouts(p, archive_dir)
            spans = []
            for name, cs in lays:
                qids = [rq_of(c) for c in cs]
                spans.append((name, qids, cs))
            res_layouts[p['id']] = spans

        print(f'救援候选唯一格子数：{len(uniq_res_cells)}，开始粗匹配选布局...', flush=True)
        res_scores = match_cells_stream(pool, uniq_res_cells, min_ncc=min_ncc, thorough=False, refine=False)

        chosen_from_layouts = []
        layout_best_for_pid = {}
        for p in need_rescue:
            pid = p['id']
            best_layout = None
            for name, qids, cs in res_layouts[pid]:
                rs = [res_scores[qi] for qi in qids]
                nccs = [r['ncc'] for r in rs]
                hi_cnt = sum(1 for n in nccs if n >= min_ncc)
                mean_hi = sum(n for n in nccs if n >= min_ncc) / max(1, hi_cnt)
                min_n = min(nccs)
                score = (1 if hi_cnt == len(nccs) else 0, round(hi_cnt / len(nccs), 3), round(min_n, 3), round(mean_hi, 3))
                if best_layout is None or score > best_layout[0]:
                    best_layout = (score, name, qids, cs)
            layout_best_for_pid[pid] = best_layout
            for qi, c_im in zip(best_layout[2], best_layout[3]):
                chosen_from_layouts.append((pid, qi, c_im))

        # 仅对选中的布局格子做统一精修（数量很少）
        print(f'对选中布局的 {len(chosen_from_layouts)} 个格子统一精修...', flush=True)
        refined_cells_im = [c_im for (_pid, _qi, c_im) in chosen_from_layouts]
        ref_res = match_cells_stream(pool, refined_cells_im, min_ncc=min_ncc, thorough=False, refine=True) if refined_cells_im else []
        by_pid_new = {}
        for (pid, _qi, c_im), r in zip(chosen_from_layouts, ref_res):
            by_pid_new.setdefault(pid, []).append({'path': pool.paths[r['idx']], 'w': pool.w[r['idx']], 'h': pool.h[r['idx']],
                                                  'ncc': r['ncc'], 'cell_im': c_im})
        for p in need_rescue:
            pid = p['id']
            new_chosen = by_pid_new.get(pid, [])
            old_min = min((c['ncc'] for c in final_cells.get(pid, [])), default=0.0)
            if new_chosen and (not final_cells.get(pid) or min(c['ncc'] for c in new_chosen) >= old_min):
                final_cells[pid] = new_chosen

    # ---------- 3) 人工覆写 ----------
    manual_notes = {}
    for pid, spec in ov_posts.items():
        chosen = []
        for fp in spec.get('files', []):
            if not os.path.exists(fp):
                raise FileNotFoundError(f'overrides 指定的文件不存在：{fp}')
            with Image.open(fp) as im:
                w, h = im.size
            chosen.append({'path': os.path.abspath(fp), 'w': w, 'h': h, 'ncc': 1.0, 'cell_im': None, 'manual': True})
        final_cells[pid] = chosen
        if spec.get('note'):
            manual_notes[pid] = spec['note']

    # ---------- 4) 生成报告、核对图与导出清单数据 ----------
    result_counts = {}
    review_pairs = []
    hi_sample = []
    for p in posts:
        pid = p['id']
        if pid in excl_set:
            p.pop('_src_for_export', None)
            continue
        chosen = final_cells.get(pid, [])
        good_chosen = [c for c in chosen if c['ncc'] >= min_ncc or c.get('manual') or accept_low_ncc]
        for j, c in enumerate(chosen):
            if c['ncc'] < min_ncc and not accept_low_ncc and not c.get('manual'):
                review_pairs.append((f"pid={pid} cell#{j} ncc={c['ncc']} (<{min_ncc})", c['cell_im'], c['path']))
        for c in chosen:
            if c['ncc'] >= 0.985 and c['cell_im'] is not None:
                hi_sample.append((f"pid={pid} hi ncc={c['ncc']}", c['cell_im'], c['path']))
        p.pop('_src_for_export', None)
        p['_src_for_export'] = [(c['path'], c['w'], c['h'], c['ncc']) for c in good_chosen]
        result_counts[pid] = len(good_chosen)
        if manual_notes.get(pid):
            p['original_note'] = manual_notes[pid]
        elif good_chosen and len(good_chosen) < len(chosen):
            p['original_note'] = f'本条部分图片已匹配缓存原文件（{len(good_chosen)}/{len(chosen)}），其余未找到高置信缓存原文件。'
        elif not good_chosen and chosen:
            p['original_note'] = f'候选图片未达置信阈值（最高 NCC={max(c["ncc"] for c in chosen):.3f}），已保留详情参考图，请核对后通过 overrides.json 确认导出。'
        elif not good_chosen:
            p['original_note'] = '未匹配到已确认的独立原图文件（详见详情参考图或核对报告）。'
        else:
            p.pop('original_note', None)

    import random
    rng = random.Random(42)
    rng.shuffle(hi_sample)
    low_sheets = save_review_sheets(review_pairs, work_dir, prefix='review_low')
    hi_sheets = save_review_sheets(hi_sample[:40], work_dir, prefix='review_hi')
    # 核对图左上角 #N 对应 review_index.json 中的 index=N，直接查出候选原文件绝对路径用于 overrides
    review_index = []
    for gi, (lbl, _cim, opath) in enumerate(review_pairs):
        review_index.append({
            'index': gi, 'sheet': os.path.join(work_dir, f'review_low_sheet_{gi // 20:02d}.jpg'),
            'slot_in_sheet': gi % 20, 'label': lbl, 'candidate_path': os.path.abspath(opath),
        })
    json.dump(review_index, open(os.path.join(work_dir, 'review_index.json'), 'w', encoding='utf-8'),
              ensure_ascii=False, indent=1)
    chosen_all = {str(p['id']): [{'path': os.path.abspath(c['path']), 'w': c['w'], 'h': c['h'], 'ncc': c['ncc']}
                                 for c in final_cells.get(p['id'], [])]
                  for p in posts if p['id'] not in excl_set}
    json.dump(chosen_all, open(os.path.join(work_dir, 'chosen_candidates.json'), 'w', encoding='utf-8'),
              ensure_ascii=False, indent=1)

    summary = {
        'min_ncc': min_ncc,
        'posts_total': len(posts),
        'posts_with_good_matches': sum(1 for n in result_counts.values() if n > 0),
        'good_matched_cells': sum(result_counts.values()),
        'low_or_rejected_cells_for_review': len(review_pairs),
        'review_sheets_low': low_sheets,
        'review_sheets_hi_sample': hi_sheets,
        'review_index_file': os.path.join(work_dir, 'review_index.json'),
        'chosen_candidates_file': os.path.join(work_dir, 'chosen_candidates.json'),
    }
    return data, posts, summary


def do_export(data, posts, archive_dir, summary, accept_partial_notes=True):
    """原子导出：全部写入 staging 并校验通过后才备份并替换现有交付目录与 posts.json。

    任何源文件缺失、图像损坏或打包失败都不会破坏已有 原图文件/ 与 ZIP。
    """
    import atomic_io
    orig_dir = os.path.join(archive_dir, '原图文件')
    stage_root = atomic_io.staging_dir(archive_dir, 'orig_export')
    stage_dir = os.path.join(stage_root, '原图文件')
    os.makedirs(stage_dir, exist_ok=True)
    manifest = []
    zip_entries = []
    exported_files = 0
    posts_with_export = 0
    try:
        for p in posts:
            items = p.pop('_src_for_export', [])
            orig_list = []
            for j, (src, _w0, _h0, ncc) in enumerate(items, start=1):
                if not os.path.isfile(src):
                    raise FileNotFoundError(f'原图源文件缺失，已中止原子导出：{src}')
                with open(src, 'rb') as fin:
                    raw = fin.read()
                if raw[:2] == b'\xff\xd8':
                    ext = '.jpg'
                elif raw[:4] == b'\x89PNG':
                    ext = '.png'
                else:
                    with Image.open(src) as tim:
                        ext = '.png' if tim.format == 'PNG' else '.jpg'
                fn = f"post_{p['id']:04d}_img{j}{ext}"
                rel = f'原图文件/{fn}'
                dst = os.path.join(stage_dir, fn)
                atomic_io.atomic_write_bytes(dst, raw)  # 原字节写出，绝不重编码
                with Image.open(dst) as vim:
                    vim.load()
                    w, h = vim.size
                md5 = hashlib.md5(raw).hexdigest()
                assert atomic_io.md5_of(dst) == md5, f'导出字节校验失败：{dst}'
                sz = os.path.getsize(dst)
                kind = classify(w, h)
                orig_list.append({'path': rel, 'w': w, 'h': h, 'bytes': sz, 'kind': kind, 'md5': md5})
                manifest.append({'文件路径': rel, '帖子编号': p['id'] + 1, '朋友圈时间': p.get('datetime') or '',
                                 '来源': p.get('source') or '', '分辨率': f'{w}x{h}', '文件大小KB': round(sz / 1024, 1),
                                 '格式': ext[1:].upper(), '分类': kind, '正文摘要': (p.get('comment') or '').replace('\n', ' ')[:50]})
                zip_entries.append((dst, rel))
            p['original_images'] = orig_list
            if orig_list:
                posts_with_export += 1
            elif 'original_note' not in p:
                p['original_note'] = '未匹配到已确认的原图文件；下方保留详情参考截图（如有）。'
            exported_files += len(orig_list)

        csv_fields = ['文件路径', '帖子编号', '朋友圈时间', '来源', '分辨率', '文件大小KB', '格式', '分类', '正文摘要']
        with open(os.path.join(stage_dir, '原图文件清单.csv'), 'w', encoding='utf-8-sig', newline='') as f:
            wcsv = csv.DictWriter(f, fieldnames=csv_fields)
            wcsv.writeheader()
            wcsv.writerows(manifest)
        atomic_io.atomic_write_json(os.path.join(stage_dir, '原图文件清单.json'), manifest)
        zip_entries.append((os.path.join(stage_dir, '原图文件清单.csv'), '原图文件/原图文件清单.csv'))
        zip_entries.append((os.path.join(stage_dir, '原图文件清单.json'), '原图文件/原图文件清单.json'))

        zpath = os.path.join(archive_dir, '原图文件_独立打包.zip')
        stage_zip = os.path.join(stage_root, '原图文件_独立打包.zip')
        atomic_io.pack_zip_from_manifest(stage_zip, zip_entries)

        # 全部校验通过：目录、ZIP、posts.json 作为同一事务提交，任一交接点失败即整体回滚
        stage_posts = os.path.join(stage_root, 'posts.json')
        atomic_io.atomic_write_json(stage_posts, data)
        backup_dir = atomic_io.commit_replacements([
            ('dir', orig_dir, stage_dir),
            ('file', zpath, stage_zip),
            ('file', os.path.join(archive_dir, 'posts.json'), stage_posts),
        ], archive_dir)
    finally:
        # 成功时内部目录/ZIP 已 rename 走，仅余空壳；失败时保留 staging 供排查，不自动批量删除
        if os.path.isdir(stage_root) and not os.listdir(stage_root):
            os.rmdir(stage_root)
        elif os.path.isdir(stage_root):
            print(f'[warn] 原子导出未完成，暂存目录已保留供排查：{stage_root}')

    hi = sum(1 for m in manifest if m['分类'].startswith('高清'))
    mid = sum(1 for m in manifest if m['分类'].startswith('浏览'))
    lo = sum(1 for m in manifest if m['分类'].startswith('缩略'))
    summary.update({'exported_posts': posts_with_export, 'exported_files': exported_files,
                    'hi_ge1000': hi, 'mid_500_999': mid, 'lo_lt500': lo,
                    'zero_orig_post_ids': [p['id'] for p in posts if not p['original_images']],
                    'backup_dir': backup_dir})
    return summary


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--archive-dir', required=True)
    ap.add_argument('--pool', action='append', required=True, help='原图池目录（可重复多次指定多个池目录）')
    ap.add_argument('--work', default=None, help='匹配报告与核对图输出目录（默认系统临时/工作目录下 match_work）')
    ap.add_argument('--min-ncc', type=float, default=0.96)
    ap.add_argument('--thorough', action='store_true', help='首轮也启用多偏移/宽高比细匹配（更慢）')
    ap.add_argument('--accept-low-ncc', action='store_true', help='人工核对核对图后放行低 NCC 匹配一起导出')
    ap.add_argument('--overrides', default=None, help='人工覆写 JSON：{"posts": {"123": {"files": [...], "note": "..."}}, "exclude": []}')
    ap.add_argument('--export', action='store_true', help='写出 原图文件/、更新 posts.json、生成清单和独立压缩包')
    args = ap.parse_args()
    work = args.work or os.path.join(os.getcwd(), 'match_work')
    data, posts, summary = run_match(
        args.archive_dir, args.pool, work, min_ncc=args.min_ncc, thorough=args.thorough,
        accept_low_ncc=args.accept_low_ncc, overrides_path=args.overrides)
    if args.export:
        summary = do_export(data, posts, args.archive_dir, summary)
        with open(os.path.join(work, 'match_summary.json'), 'w', encoding='utf-8') as f:
            json.dump(summary, f, ensure_ascii=False, indent=1)
    else:
        # 非导出模式不污染内存中 posts 的临时字段，仅写报告摘要
        for p in posts:
            p.pop('_src_for_export', None)
        with open(os.path.join(work, 'match_summary.json'), 'w', encoding='utf-8') as f:
            json.dump(summary, f, ensure_ascii=False, indent=1)
    print(json.dumps(summary, ensure_ascii=False, indent=1))
