"""用多帧 NCC 与所有帖子媒体格子直接匹配，重新建立 mp4 -> 帖子映射（一对一贪心）。

滚动序列推断在长相册中会系统性错位；本脚本用已持久化的 mp4 多时间点抽帧
与帖子媒体格做 32x32 归一化互相关，再做全局一对一分配。

用法：
  python remap_videos_by_frames.py --archive-dir "<好友的朋友圈>" \
      --mp4-dir vid_work/downloaded_mp4 --out vid_map_frames.json
"""
import argparse
import atomic_io
import glob
import io
import json
import os
import shutil
import subprocess

import numpy as np
from PIL import Image

import match_originals as mo

SZ = 32


def vec(im, mask_center=False):
    im = im.convert('RGB')
    w, h = im.size
    s = min(w, h)
    im = im.crop(((w - s) // 2, (h - s) // 2, (w + s) // 2, (h + s) // 2))
    a = np.asarray(im.resize((SZ, SZ), Image.Resampling.LANCZOS), dtype=np.float32)
    if mask_center:
        b = a.copy()
        c = SZ // 2
        r = int(SZ * 0.18)
        yy, xx = np.ogrid[:SZ, :SZ]
        m = (yy - c) ** 2 + (xx - c) ** 2 <= r * r
        b[m] = b[~m].mean(axis=0)
        a = b
    v = (a - a.mean()) / (a.std() + 1e-6)
    return v.reshape(-1)


def resolve_ffmpeg(explicit=None):
    if explicit and os.path.exists(explicit):
        return explicit
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        pass
    w = shutil.which('ffmpeg')
    if not w:
        raise SystemExit('未找到 ffmpeg：请安装 imageio-ffmpeg 或用 --ffmpeg 指定路径')
    return w


def grab_frame(ffmpeg, mp4, t):
    cmd = [ffmpeg, '-v', 'error', '-ss', str(round(t, 2)), '-i', mp4,
           '-frames:v', '1', '-f', 'image2pipe', '-vcodec', 'mjpeg', '-']
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60)
    if p.returncode != 0 or not p.stdout:
        return None
    try:
        return Image.open(io.BytesIO(p.stdout))
    except Exception:
        return None


def duration(ffmpeg, mp4):
    p = subprocess.run([ffmpeg, '-hide_banner', '-i', mp4], capture_output=True, text=True, timeout=30)
    import re
    m = re.search(r'Duration:\s*(\d+):(\d+):([\d.]+)', p.stderr)
    if not m:
        return 5.0
    return max(0.2, int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)))


def assign_videos(scores, fvecs_map, C, Cm, cell_pid, cell_slot, pid_arr, posts, slot_cap, threshold=0.68):
    """按「帖子 + 媒体槽位」一对一贪心分配；同一帖子可占用多个不同槽位。"""
    assigned = {p['id']: set() for p in posts}
    result = {}
    for s, src in scores:
        if s < threshold:
            continue
        bp = (-1.0, None, None)  # (score, pid, slot)
        for v, v2 in fvecs_map[src]:
            csim = (C @ v) / (SZ * SZ * 3)
            for ci in np.argsort(-csim)[:30]:
                pid, slot = int(cell_pid[ci]), int(cell_slot[ci])
                if (slot not in assigned[pid] and len(assigned[pid]) < slot_cap[pid]
                        and float(csim[ci]) > bp[0]):
                    bp = (float(csim[ci]), pid, slot)
            s2 = (Cm @ v2) / (SZ * SZ * 3)
            for pi in np.argsort(-s2)[:10]:
                pid = int(posts[pi]['id'])
                slot = slot_cap[pid] - 1  # 整图槽位
                if (slot not in assigned[pid] and len(assigned[pid]) < slot_cap[pid]
                        and float(s2[pi]) > bp[0]):
                    bp = (float(s2[pi]), pid, slot)
        if bp[1] is None or bp[0] < threshold:
            continue
        assigned[bp[1]].add(bp[2])
        result.setdefault(str(bp[1]), []).append(src)
    return result


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--archive-dir', required=True)
    ap.add_argument('--mp4-dir', required=True, help='已持久化 mp4 所在目录（如 vid_work/downloaded_mp4 或 视频文件/）')
    ap.add_argument('--out', default='vid_map_frames.json')
    ap.add_argument('--scores-out', default=None)
    ap.add_argument('--ffmpeg', default=None)
    args = ap.parse_args()

    ffmpeg = resolve_ffmpeg(args.ffmpeg)
    root = os.path.abspath(args.archive_dir)
    data = json.load(open(os.path.join(root, 'posts.json'), encoding='utf-8'))
    posts = data['posts']
    cell_vecs, cell_pid, cell_slot = [], [], []
    slot_cap = {p['id']: max(1, len(p.get('videos') or [])) for p in posts}
    for p in posts:
        rel = p.get('media')
        if not rel:
            continue
        fp = os.path.join(root, rel)
        if not os.path.exists(fp):
            continue
        im0 = Image.open(fp).convert('RGB')
        im = im0.resize((im0.width * 3, im0.height * 3), Image.Resampling.LANCZOS)
        cells = mo.split_cells_grid(im)
        for k, c in enumerate(cells):
            cell_vecs.append(vec(c))
            cell_pid.append(p['id'])
            cell_slot.append(k)
        # 整图作为额外槽位，允许同一帖子的多个视频分别落在媒体格与整图上
        cell_vecs.append(vec(im0))
        cell_pid.append(p['id'])
        cell_slot.append(len(cells))
        slot_cap[p['id']] = max(slot_cap[p['id']], len(cells) + 1)
    if not cell_vecs:
        raise SystemExit('无可匹配媒体格：请检查 posts.json 的 media 路径与详情参考图是否存在')
    C = np.ascontiguousarray(np.stack(cell_vecs), dtype=np.float32)
    Cm = np.stack([vec(Image.open(os.path.join(root, p['media'])).convert('RGB'), mask_center=True)
                   if p.get('media') and os.path.exists(os.path.join(root, p['media']))
                   else np.zeros(SZ * SZ * 3, dtype=np.float32) for p in posts])
    print(f'帖子格子向量 {C.shape}', flush=True)
    pid_arr = np.array(cell_pid)
    slot_arr = np.array(cell_slot)

    mp4s = sorted(glob.glob(os.path.join(args.mp4_dir, '*.mp4')))
    fvecs_map, scores = {}, []
    for i, src in enumerate(mp4s):
        d = duration(ffmpeg, src)
        fvecs = []
        best = -1.0
        for t in (0.1, d * 0.1, d * 0.25, d * 0.45, d * 0.65, d * 0.85, d * 0.95):
            fr = grab_frame(ffmpeg, src, t)
            if fr is None:
                continue
            v, v2 = vec(fr), vec(fr, mask_center=True)
            fvecs.append((v, v2))
            best = max(best, float((C @ v).max()) / (SZ * SZ * 3), float((Cm @ v2).max()) / (SZ * SZ * 3))
        fvecs_map[src] = fvecs
        scores.append((best, src))
        if (i + 1) % 20 == 0:
            print(f'[{i+1}/{len(mp4s)}] 最近 {best:.3f}', flush=True)
    scores.sort(reverse=True)
    result = assign_videos(scores, fvecs_map, C, Cm, cell_pid, cell_slot, pid_arr, posts, slot_cap)
    atomic_io.atomic_write_json(args.out, result)
    print(f'视频帧映射完成：{len(result)} 帖，{sum(len(v) for v in result.values())} 个 mp4 -> {args.out}')
    scores_out = args.scores_out or (os.path.splitext(args.out)[0] + '_scores.json')
    atomic_io.atomic_write_json(scores_out, [[round(s, 3), os.path.basename(f)] for s, f in scores])


if __name__ == '__main__':
    main()
