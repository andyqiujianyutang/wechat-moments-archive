"""下载/提取视频帖的原视频 MP4 并打包入库（Windows 微信 PC 4.x）。
原理：本地 cache/<YYYY-MM>/Sns/Video/ 只缓存**播放/下载过**的 mp4（未加密，月份为帖子发布月份）。未缓存的视频必须在微信里点播放让它落盘。
关键实战坑（已验证）：
- 点击详情视频封面中心会弹出独立顶层 Qt 窗口（标题“图片和视频”，类名含 Qt），不属于朋友圈 Chromium 窗口。
- 播放窗口尺寸随横竖屏变化（横屏窗口很宽，右上角 X 从竖屏的逻辑 x≈1247 移到 x≈1780）！**绝不能用固定坐标点 X 关播放器**，
  否则关不掉导致后续所有点击/列表定位全部被模态遮挡。必须按标题+类名找到窗口句柄发 WM_CLOSE（失败再按实时 GetWindowRect 算 X 位置）。
- 新视频先写 .tmp，完成后转为 .mp4；必须等新 .mp4 文件大小连续两轮不变且无新增 .tmp 才算下载完成（.tmp 也能被 ffmpeg 读出头部时长，易误判完整）。
- **立即持久化**：微信退出会清空 Sns/Video 缓存，故每个 mp4 一确认完整就 `.part → os.replace` 复制到 `<out>/downloaded_mp4/` 并校验 MD5，`videos_log.json` 只记录持久副本路径；绝不在映射里保存随时消失的微信缓存路径。
- 入库前每个 mp4 用 ffmpeg -v error -i f -f null - 全流解码到末尾，要求 returncode==0（.tmp 截断文件不可直接打包）；先写 staging，全部校验通过后才备份并替换旧 `视频文件/`。

用法：
  # 1) 播放并收集原视频 mp4（需解锁桌面，逐条播放）
  python download_videos.py collect --calib calib.json --index feed_index/feed_index.json --out vid_work --ids 0,3,4,7,8,14,16,21
  # --cache-root 不填自动选 Sns/Img 最多的 xwechat_files/<账号>/cache；已完成的 id 自动断点跳过（重采加 --force）

  # 2) 解码校验、复制原始字节入库、生成清单与视频 zip 和核对图（纯离线）
  python download_videos.py pack --archive-dir "<好友的朋友圈>" --map vid_work/videos_log.json --work vid_work
  # 完成后跑 render_archive.py 即可在网页中直接播放与下载原视频；--name-style 可选 datetime（默认）或 post。
"""
import argparse
import atomic_io
import csv
import hashlib
import ctypes
import json
import os
import re
import shutil
import subprocess
import time
import zipfile
from ctypes import wintypes as wt

import numpy as np
from PIL import Image, ImageDraw

import win_ui
import capture_moments as cm
from collect_details_v2 import DetailCollector

PLAYER_TITLE = '图片和视频'


def find_player_hwnds():
    return win_ui.find_windows_by_title(PLAYER_TITLE, class_contains='Qt')


def close_all_players(scale=2.0):
    hwnds = find_player_hwnds()
    for h in hwnds:
        win_ui.close_top_window(h)
    time.sleep(1.0)
    # 兜底：对仍未关闭的窗口按其实时矩形右上角 X 位置点击（宽度无关）
    for h in find_player_hwnds():
        r = wt.RECT()
        win_ui.user32.GetWindowRect(h, ctypes.byref(r))
        sx = int(r.right - int(14 * scale))
        sy = int(r.top + int(22 * scale))
        win_ui.guard_input(expected_hwnd=h)
        win_ui.user32.SetCursorPos(sx, sy)
        win_ui.user32.mouse_event(2, 0, 0, 0, 0)
        time.sleep(0.05)
        win_ui.user32.mouse_event(4, 0, 0, 0, 0)
        time.sleep(0.6)
    return len(find_player_hwnds()) == 0


def default_cache_root():
    base = os.path.join(os.path.expanduser('~'), 'Documents', 'xwechat_files')
    best, best_n = None, -1
    if os.path.isdir(base):
        for acc in os.listdir(base):
            c = os.path.join(base, acc, 'cache')
            if not os.path.isdir(c):
                continue
            n = 0
            for root, _dirs, files in os.walk(c):
                if 'Sns' in root:
                    n += len(files)
            if n > best_n:
                best, best_n = c, n
    return best


def snap_vids(cache_root):
    out = {}
    for root, _dirs, files in os.walk(cache_root):
        parts = os.path.normpath(root).split(os.sep)
        if 'Sns' in parts and 'Video' in parts:
            for fn in files:
                if fn.endswith(('.mp4', '.tmp')):
                    fp = os.path.join(root, fn)
                    try:
                        out[fp] = os.path.getsize(fp)
                    except OSError:
                        pass
    return out


def video_center_in_detail_log(col):
    im = win_ui.grab_logical_client_region(col.hwnd, col.detail_box_log, col.scale)
    arr = np.asarray(im, dtype=np.int16)
    H, W = im.height, im.width
    x_left = int(W * 0.14)
    sub = arr[138:H - 60, x_left - 4:x_left + 450]
    occ = (sub.min(axis=2) < 238).mean(axis=1) > 0.04
    runs, s = [], None
    for i, v in enumerate(occ):
        if v and s is None:
            s = i
        elif not v and s is not None:
            runs.append([s + 138, i + 138]); s = None
    if s is not None:
        runs.append([s + 138, H - 60])
    big = [r for r in runs if r[1] - r[0] >= 50]
    if big:
        my0, my1 = big[0]
        csub = arr[my0:my1, x_left - 10:x_left + 450]
        xs = np.where((csub.min(axis=2) < 238).mean(axis=0) > 0.2)[0]
        cx = (int(xs.min()) + int(xs.max())) // 2 + x_left - 10 if len(xs) else x_left + 120
        return col.detail_box_log[0] + cx, col.detail_box_log[1] + (my0 + my1) // 2
    return col.detail_box_log[0] + x_left + 120, col.detail_box_log[1] + 290


def persist_video(src, persist_dir, pid):
    """播放落盘后立刻复制到持久目录并校验 MD5，防止微信退出清空缓存导致映射失效。"""
    os.makedirs(persist_dir, exist_ok=True)
    src_md5 = atomic_io.md5_of(src)
    dst = os.path.join(persist_dir, f'pid_{pid:04d}_{os.path.basename(src)}')
    tmp = dst + '.part'
    try:
        got = atomic_io.copy_verified(src, tmp, src_md5)
    except Exception:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    os.replace(tmp, dst)
    return dst


def cmd_collect(args):
    cache_root = args.cache_root or default_cache_root()
    if not cache_root or not os.path.isdir(cache_root):
        raise SystemExit('未找到微信 cache 根目录，请用 --cache-root 指定 .../xwechat_files/<账号>/cache')
    col = DetailCollector(args.calib, args.index, args.collect_work_dir)
    map_path = os.path.join(args.out, 'videos_log.json')
    os.makedirs(args.out, exist_ok=True)
    results = json.load(open(map_path, encoding='utf-8')) if os.path.exists(map_path) else {}

    if args.ids:
        ids = [int(x) for x in args.ids.split(',') if x.strip()]
    else:
        raise SystemExit('请用 --ids 指定要下载原视频的帖子 index（如 0,3,4,7；对应 feed_index/posts.json 的 id）')

    win_ui.bring_front(col.hwnd)
    time.sleep(0.4)
    assert cm.ensure_feed(col.hwnd, col.cal_phys), '起始不在朋友圈列表'

    for pid in ids:
        key = str(pid)
        existing = [p for p in results.get(key, []) if os.path.exists(p)]
        if existing and not args.force:
            print(f'pid={pid} 已有下载记录（{len(existing)} 个文件），跳过（重采加 --force）', flush=True)
            continue
        close_all_players(col.scale)
        win_ui.bring_front(col.hwnd)
        time.sleep(0.3)
        if not cm.ensure_feed(col.hwnd, col.cal_phys):
            print(f'pid={pid} 不在列表页，跳过', flush=True)
            continue

        p = next((x for x in col.idx['posts'] if x['index'] == pid), None)
        if p is None:
            print(f'pid={pid} 不在 feed_index 中，跳过', flush=True)
            continue

        ok_detail = False
        for _tr in range(2):
            cy, th, found = col.locate_post(p)
            if not found:
                break
            cx_log = col.feed_p[0] / col.scale + min(50, int((col.feed_p[2] - col.feed_p[0]) / col.scale * 0.16))
            cy_log = int(round((col.fpy0 + cy + th // 2) / col.scale))
            win_ui.click_logical_client(col.hwnd, cx_log, cy_log, col.scale)
            time.sleep(1.2)
            if cm.is_detail_view(col.hwnd, col.cal_phys) and not find_player_hwnds():
                ok_detail = True
                break
            col.press_esc()
            time.sleep(0.5)
            close_all_players(col.scale)

        if not ok_detail:
            print(f'pid={pid} 未能打开详情页，跳过（不改动已有映射）', flush=True)
            close_all_players(col.scale)
            continue

        before = snap_vids(cache_root)
        before_mt = {}
        for fp in before:
            try:
                before_mt[fp] = os.path.getmtime(fp)
            except OSError:
                before_mt[fp] = 0
        vx, vy = video_center_in_detail_log(col)
        win_ui.click_logical_client(col.hwnd, vx, vy, col.scale)
        # 等待播放器窗口出现（最多 6 秒）
        t0 = time.time()
        while time.time() - t0 < 6 and not find_player_hwnds():
            time.sleep(0.5)

        last_sizes, stable_rounds, found_new = {}, 0, []
        t_start = time.time()
        while time.time() - t_start < args.max_wait:
            time.sleep(1.5)
            cur = snap_vids(cache_root)
            # 新增文件，或点击前已存在但本次播放被重新写入（mtime 晚于点击时刻）的文件
            changed = {}
            for k, v in cur.items():
                if k.endswith('.tmp'):
                    continue
                is_new = k not in before
                is_refreshed = (k in before and os.path.getmtime(k) > t_start - 3) if os.path.exists(k) else False
                if is_new or is_refreshed:
                    changed[k] = v
            tmp_present = []
            for k in cur:
                if k.endswith('.tmp') and k in cur and (k not in before or cur[k] != before[k] or os.path.getmtime(k) > t_start - 5):
                    tmp_present.append(k)
            mp4_items = {k: v for k, v in changed.items() if k.endswith('.mp4') and v > 100000}
            same = (mp4_items == last_sizes and len(mp4_items) > 0)
            stable_rounds = stable_rounds + 1 if same else 0
            last_sizes = dict(mp4_items)
            if mp4_items and stable_rounds >= 2 and not tmp_present:
                found_new = sorted(mp4_items.keys())
                break

        persist_dir = os.path.join(args.out, 'downloaded_mp4')
        persisted = []
        for src in found_new:
            try:
                persisted.append(persist_video(src, persist_dir, pid))
            except Exception as exc:
                print(f'[error] pid={pid} 视频即时持久化失败（不写入映射）：{src} -> {exc}', flush=True)
        if found_new and not persisted:
            print(f'[warn] pid={pid} 缓存视频未能持久化，跳过更新映射以免记录失效路径', flush=True)
        elif persisted:
            results[key] = persisted
            atomic_io.atomic_write_json(map_path, results)
        print(f'pid={pid} 新下载并持久化 mp4：{[(os.path.basename(x), round(last_sizes.get(x, 0) / 1024)) for x in found_new]} -> {len(persisted)} 个持久副本（耗时 {time.time() - t_start:.1f}s）', flush=True)

        close_all_players(col.scale)
        win_ui.bring_front(col.hwnd)
        time.sleep(0.4)
        bp_log = (col.cal['back_point'][0] / col.scale, col.cal['back_point'][1] / col.scale)
        for _ in range(3):
            if not cm.is_detail_view(col.hwnd, col.cal_phys):
                break
            win_ui.click_logical_client(col.hwnd, bp_log[0], bp_log[1], col.scale)
            time.sleep(0.8)
        col.neutral_mouse()

    ok_cnt = sum(1 for v in results.values() if v)
    print(f'collect 结束：已下载/记录 {ok_cnt} 个帖的视频，映射文件 {map_path}', flush=True)


def resolve_ffmpeg(explicit=None):
    if explicit and os.path.exists(explicit):
        return explicit
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        pass
    w = shutil.which('ffmpeg')
    if w:
        return w
    raise SystemExit('未找到 ffmpeg：请安装 imageio-ffmpeg（pip install imageio-ffmpeg）或用 --ffmpeg 指定路径')


def probe_ffmpeg(ffmpeg, path):
    p = subprocess.run([ffmpeg, '-hide_banner', '-i', path], capture_output=True, text=True, timeout=30)
    info = p.stderr
    m_dur = re.search(r'Duration:\s*(\d+):(\d+):([\d.]+)', info)
    m_wh = re.search(r'Video:.*?(\d{2,5})x(\d{2,5})', info)
    dur = int(m_dur.group(1)) * 3600 + int(m_dur.group(2)) * 60 + float(m_dur.group(3)) if m_dur else 0.0
    w, h = (int(m_wh.group(1)), int(m_wh.group(2))) if m_wh else (0, 0)
    return dur, w, h


def cmd_pack(args):
    if not args.map and not args.archive_dir:
        raise SystemExit('pack 需要 --archive-dir 与 --map')
    ffmpeg = resolve_ffmpeg(args.ffmpeg)
    with open(args.map, encoding='utf-8') as f:
        vmap = json.load(f)
    posts_path = os.path.join(args.archive_dir, 'posts.json')
    with open(posts_path, encoding='utf-8') as f:
        data = json.load(f)
    posts_by_id = {p['id']: p for p in data['posts']}

    vid_dir = os.path.join(args.archive_dir, '视频文件')
    frame_dir = os.path.join(args.work or os.path.dirname(os.path.abspath(args.map)), 'video_frames')
    os.makedirs(frame_dir, exist_ok=True)
    manifest, vinfo_for_sheet = [], []

    # 绝不预先清空 视频文件/：全部写入 staging 并校验成功后才作为同一事务替换
    stage_root = atomic_io.staging_dir(args.archive_dir, 'video_pack')
    stage_dir = os.path.join(stage_root, '视频文件')
    os.makedirs(stage_dir, exist_ok=True)
    zip_entries = []
    used_names = {}
    mapped_pids = set()
    try:
        for k in sorted(vmap.keys(), key=lambda x: int(x)):
            pid = int(k)
            p = posts_by_id.get(pid)
            if p is None:
                print(f'[warn] posts.json 中无 id={pid}，跳过')
                continue
            files = [f for f in vmap[k] if os.path.exists(f)]
            if not files:
                print(f'[warn] pid={pid} 没有已持久化 mp4 文件，跳过')
                continue
            mapped_pids.add(pid)
            entries = []
            for j, src in enumerate(files, start=1):
                # 全流解码完整性校验（任一失败即中止，旧归档完整保留）
                r = subprocess.run([ffmpeg, '-v', 'error', '-i', src, '-f', 'null', '-'],
                                   capture_output=True, text=True, timeout=240)
                if r.returncode != 0:
                    raise RuntimeError(f'视频解码不完整/损坏（rc={r.returncode}）：{src}\n{r.stderr[:300]}')
                dur, w, h = probe_ffmpeg(ffmpeg, src)
                dt = p.get('datetime') or ''
                stamp = dt.replace(' ', '_').replace(':', '-') if dt else f'post_{pid:04d}'
                suffix = '_video' if len(files) == 1 else f'_video{j}'
                if args.name_style == 'post':
                    dst_name = f'post_{pid:04d}{suffix}.mp4'
                else:
                    dst_name = f'{stamp}_p{pid:04d}{suffix}.mp4'
                if dst_name in used_names:
                    raise RuntimeError(f'视频目标名碰撞：{dst_name}')
                used_names[dst_name] = 'new'
                dst_abs = os.path.join(stage_dir, dst_name)
                dst_rel = f'视频文件/{dst_name}'
                md5 = atomic_io.copy_verified(src, dst_abs)
                entries.append({'path': dst_rel, 'w': w, 'h': h, 'duration_s': round(dur, 2),
                                'bytes': os.path.getsize(dst_abs), 'md5': md5,
                                'codec_note': '原视频 MP4（原始字节复制，未转码）'})
                manifest.append({'文件路径': dst_rel, '帖子编号': pid + 1, '朋友圈时间': dt,
                                 '时长秒': round(dur, 2), '分辨率': f'{w}x{h}',
                                 '文件大小MB': round(os.path.getsize(dst_abs) / 1048576, 2), '格式': 'MP4',
                                 'MD5': md5, '正文摘要': (p.get('comment') or '').replace('\n', ' ')[:50]})
                zip_entries.append((dst_abs, dst_rel))

                # 抽取 0.1s 帧用于与封面目视核对
                fr_path = os.path.join(frame_dir, f'pid_{pid:04d}_{j}.jpg')
                subprocess.run([ffmpeg, '-y', '-v', 'error', '-ss', '0.1', '-i', src, '-frames:v', '1', fr_path],
                               capture_output=True, timeout=60)
                vinfo_for_sheet.append((pid, entries[-1], fr_path))

            p['videos'] = entries

        # 未出现在本次映射里的帖子：旧视频校验后带入 staging，确保替换目录后其引用仍有效
        for p in data['posts']:
            if p['id'] in mapped_pids:
                continue
            carried = []
            for v in p.get('videos') or []:
                rel = v['path']
                fn = os.path.basename(rel)
                old_abs = os.path.join(vid_dir, fn)
                if not os.path.isfile(old_abs):
                    raise RuntimeError(f'未映射帖子 id={p["id"]} 的现有视频缺失，拒绝提交：{rel}')
                md5 = atomic_io.md5_of(old_abs)
                if md5 != v.get('md5'):
                    raise RuntimeError(f'未映射帖子 id={p["id"]} 的现有视频 MD5 不符，拒绝提交：{rel}')
                if fn in used_names:
                    raise RuntimeError(f'带入旧视频与目标名冲突：{fn}')
                used_names[fn] = 'carried'
                dst_abs = os.path.join(stage_dir, fn)
                atomic_io.copy_verified(old_abs, dst_abs, md5)
                carried.append(v)
                manifest.append({'文件路径': f'视频文件/{fn}', '帖子编号': p['id'] + 1,
                                 '朋友圈时间': p.get('datetime') or '',
                                 '时长秒': v.get('duration_s', ''),
                                 '分辨率': f"{v.get('w', 0)}x{v.get('h', 0)}",
                                 '文件大小MB': round(os.path.getsize(dst_abs) / 1048576, 2), '格式': 'MP4',
                                 'MD5': md5, '正文摘要': (p.get('comment') or '').replace('\n', ' ')[:50]})
                zip_entries.append((dst_abs, f'视频文件/{fn}'))
            p['videos'] = carried

        if not manifest:
            print(json.dumps({'packed_videos': 0, 'warning': '映射为空或文件缺失；未改动任何现有视频文件与 ZIP'},
                             ensure_ascii=False, indent=1))
            return

        # 提交前全量校验：posts.json 中每个视频引用在 staging 都存在且 MD5 相符
        for p in data['posts']:
            for v in p.get('videos') or []:
                rel = v['path']
                st_abs = os.path.join(stage_dir, os.path.basename(rel))
                if not os.path.isfile(st_abs) or atomic_io.md5_of(st_abs) != v.get('md5'):
                    raise RuntimeError(f'提交前视频引用校验失败：{rel}')

        fields = ['文件路径', '帖子编号', '朋友圈时间', '时长秒', '分辨率', '文件大小MB', '格式', 'MD5', '正文摘要']
        csv_path = os.path.join(stage_dir, '视频文件清单.csv')
        json_path = os.path.join(stage_dir, '视频文件清单.json')
        with open(csv_path, 'w', encoding='utf-8-sig', newline='') as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            w.writerows(manifest)
        atomic_io.atomic_write_json(json_path, manifest)
        zip_entries.append((csv_path, '视频文件/视频文件清单.csv'))
        zip_entries.append((json_path, '视频文件/视频文件清单.json'))

        vzip = os.path.join(args.archive_dir, '原视频文件_打包.zip')
        stage_zip = os.path.join(stage_root, '原视频文件_打包.zip')
        atomic_io.pack_zip_from_manifest(stage_zip, zip_entries, compression=zipfile.ZIP_STORED)
        stage_posts = os.path.join(stage_root, 'posts.json')
        atomic_io.atomic_write_json(stage_posts, data)
        atomic_io.commit_replacements([
            ('dir', vid_dir, stage_dir),
            ('file', vzip, stage_zip),
            ('file', posts_path, stage_posts),
        ], args.archive_dir)
    finally:
        if os.path.isdir(stage_root) and not os.listdir(stage_root):
            os.rmdir(stage_root)
        elif os.path.isdir(stage_root):
            print(f'[warn] 原子打包未完成，暂存目录已保留供排查：{stage_root}')

    # 生成封面（左）vs mp4 0.1s 帧（右）核对图，供 图片查看工具 人工确认对应关系
    per = 8
    sheets = []
    for s in range(0, len(vinfo_for_sheet), per):
        chunk = vinfo_for_sheet[s:s + per]
        cols = 2
        rows = (len(chunk) + 1) // 2
        cw, ch = 800, 330
        sheet = Image.new('RGB', (cols * cw, rows * ch), 'white')
        dr = ImageDraw.Draw(sheet)
        for i, (pid, ent, fr) in enumerate(chunk):
            p = posts_by_id[pid]
            x = (i % cols) * cw + 8
            y = (i // cols) * ch + 26
            dr.text((x, y - 20), f"pid={pid} {p.get('datetime')} dur={ent['duration_s']}s {ent['w']}x{ent['h']} {round(ent['bytes']/1048576,2)}MB", fill='red')
            if p.get('media') and os.path.exists(os.path.join(args.archive_dir, p['media'])):
                cov = Image.open(os.path.join(args.archive_dir, p['media'])).convert('RGB')
                cov.thumbnail((350, 295))
                sheet.paste(cov, (x, y + 4))
            if os.path.exists(fr):
                frm = Image.open(fr).convert('RGB')
                frm.thumbnail((350, 295))
                sheet.paste(frm, (x + 390, y + 4))
        fp = os.path.join(args.work or frame_dir, f'video_verify_{s // per:02d}.jpg')
        sheet.save(fp, quality=92)
        sheets.append(fp)

    print(json.dumps({
        'packed_videos': len(manifest), 'video_posts': len(vinfo_for_sheet),
        'video_zip': vzip, 'video_zip_mb': round(os.path.getsize(vzip) / 1048576, 2),
        'verify_sheets': sheets,
        'next': '请用 图片查看工具 查看 verify_sheets 核对封面与视频帧场景一致（不同瞬间帧画面会有差异属正常），再运行 render_archive.py 生成带内嵌播放器的网页。',
    }, ensure_ascii=False, indent=1))


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest='cmd', required=True)

    c = sub.add_parser('collect', help='播放视频并下载原片到本地缓存（需桌面解锁）')
    c.add_argument('--calib', required=True)
    c.add_argument('--index', default='feed_index/feed_index.json')
    c.add_argument('--out', default='vid_work', help='videos_log.json 输出目录')
    c.add_argument('--collect-work-dir', default='capture_work', help='复用详情采集工作目录以读取已有列表位置缓存（只读索引）')
    c.add_argument('--ids', required=True, help='逗号分隔的帖子 index（如 0,3,4,7,8,14,16,21）')
    c.add_argument('--cache-root', default=None)
    c.add_argument('--max-wait', type=float, default=40.0)
    c.add_argument('--force', action='store_true', help='忽略已有记录强制重新播放下载')

    k = sub.add_parser('pack', help='解码校验 mp4 并原字节入库、生成清单/zip/核对图（纯离线）')
    k.add_argument('--archive-dir', required=True)
    k.add_argument('--map', required=True, help='collect 生成的 videos_log.json')
    k.add_argument('--work', default=None, help='核对图与抽帧工作目录（默认 map 所在目录）')
    k.add_argument('--ffmpeg', default=None)
    k.add_argument('--name-style', choices=['datetime', 'post'], default='datetime')
    args = ap.parse_args()
    if args.cmd == 'collect':
        cmd_collect(args)
    else:
        cmd_pack(args)
