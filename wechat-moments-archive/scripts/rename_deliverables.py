"""将已导出的图片原文件与视频原文件批量改为按发布日期时间命名，并同步 posts.json、清单、HTML/MD 与全部压缩包。

命名格式（Windows 文件名禁用冒号，故时分用 '-'；加入稳定 post_id 避免同分钟帖子碰撞）：
  图片：<YYYY-MM-DD_HH-MM>_p<post_id:04d>_img<N>.<ext>
  视频：<YYYY-MM-DD_HH-MM>_p<post_id:04d>_video.mp4   （同帖多视频时 _video1/_video2...）

用法：
  python rename_deliverables.py --archive-dir <dir> [--full-zip] [--full-zip-path out.zip]

安全保证（原子提交，无半成品状态）：
  1. 预检全部源文件 MD5 与目标名唯一性；
  2. 全部产物先复制到同卷 staging 目录并逐个校验 MD5；
  3. 清单驱动生成 ZIP 并做 CRC 校验；
  4. 全部成功后才备份并替换旧目录/ZIP/posts.json；失败则旧归档完全不变。
"""
import argparse
import csv
import json
import os
import zipfile

import atomic_io
from render_archive import render


def write_csv(path, rows, fields):
    with open(path, 'w', encoding='utf-8-sig', newline='') as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


def _build_manifests(data, archive_dir):
    img_manifest, vid_manifest = [], []
    for p in data['posts']:
        for oi in p.get('original_images') or []:
            ext = os.path.splitext(oi['path'])[1][1:].upper()
            img_manifest.append({
                '文件路径': oi['path'], '帖子编号': p['id'] + 1, '朋友圈时间': p.get('datetime') or '',
                '分辨率': f"{oi['w']}x{oi['h']}", '文件大小KB': round(oi['bytes'] / 1024, 1),
                '格式': ext, '分类': oi.get('kind', ''), '正文摘要': (p.get('comment') or '').replace('\n', ' ')[:50],
                'MD5': oi['md5'],
            })
        for v in p.get('videos') or []:
            vid_manifest.append({
                '文件路径': v['path'], '帖子编号': p['id'] + 1, '朋友圈时间': p.get('datetime') or '',
                '时长秒': v.get('duration_s', ''), '分辨率': f"{v['w']}x{v['h']}",
                '文件大小MB': round(v['bytes'] / 1048576, 2), '格式': 'MP4', 'MD5': v['md5'],
                '正文摘要': (p.get('comment') or '').replace('\n', ' ')[:50],
            })
    return img_manifest, vid_manifest


def _full_zip_entries(data, archive_dir):
    """按 posts.json 引用清单 + 必要元数据构造完整存档 ZIP 条目（绝不用 os.listdir 打包整目录）。"""
    entries = []
    seen = set()

    def add(rel):
        rel = rel.replace('\\', '/')
        abs_p = os.path.join(archive_dir, rel)
        if rel not in seen and os.path.isfile(abs_p):
            seen.add(rel)
            entries.append((abs_p, os.path.basename(os.path.abspath(archive_dir)) + '/' + rel))

    add('posts.json')
    owner = data.get('owner') or (data['posts'][0].get('owner') if data.get('posts') else None) or '好友'
    add(f'{owner}的朋友圈.html')
    add(f'{owner}的朋友圈.md')
    add('images/avatar.jpg')
    for p in data['posts']:
        for oi in p.get('original_images') or []:
            add(oi['path'])
        for v in p.get('videos') or []:
            add(v['path'])
        if p.get('media'):
            add(p['media'])
        if p.get('detail_img'):
            add(p['detail_img'])
    for d in ('原图文件', '视频文件'):
        for fn in ('原图文件清单.csv', '原图文件清单.json', '视频文件清单.csv', '视频文件清单.json', '位置信息清单.csv'):
            add(f'{d}/{fn}')
    for fn in ('位置信息清单.csv', '原图文件_独立打包.zip', '原视频文件_打包.zip'):
        add(fn)
    return entries


def run(archive_dir, full_zip=False, full_zip_path=None):
    archive_dir = os.path.abspath(archive_dir)
    posts_path = os.path.join(archive_dir, 'posts.json')
    with open(posts_path, encoding='utf-8') as f:
        data = json.load(f)

    # 1) 预检：构造全部目标名并验证唯一性、源文件 MD5、目标不与未参与改名的文件冲突
    plan = []
    old_abs_set = set()
    new_rel_set = set()
    for p in data['posts']:
        dt = p.get('datetime') or ''
        stamp = dt.replace(' ', '_').replace(':', '-') if dt else f"post_{p['id']:04d}"
        for j, oi in enumerate(p.get('original_images') or [], start=1):
            old_rel = oi['path']
            ext = os.path.splitext(old_rel)[1].lower() or '.jpg'
            new_rel = f'原图文件/{stamp}_p{p["id"]:04d}_img{j}{ext}'
            plan.append((p, 'original_images', j - 1, old_rel, new_rel, oi['md5']))
        vids = p.get('videos') or []
        for j, v in enumerate(vids, start=1):
            suffix = '_video' if len(vids) == 1 else f'_video{j}'
            new_rel = f'视频文件/{stamp}_p{p["id"]:04d}{suffix}.mp4'
            plan.append((p, 'videos', j - 1, v['path'], new_rel, v['md5']))

    for _p, _key, _idx, old_rel, new_rel, expected_md5 in plan:
        old_abs = os.path.join(archive_dir, old_rel)
        if not os.path.isfile(old_abs):
            raise FileNotFoundError(f'预检失败，源文件不存在：{old_abs}')
        old_abs_set.add(os.path.normcase(os.path.abspath(old_abs)))
        if new_rel in new_rel_set:
            raise ValueError(f'预检失败，目标名碰撞：{new_rel}')
        new_rel_set.add(new_rel)
        if atomic_io.md5_of(old_abs) != expected_md5:
            raise RuntimeError(f'预检失败，源文件 MD5 与 posts.json 不符：{old_rel}')

    for base_dir in ('原图文件', '视频文件'):
        existing_dir = os.path.join(archive_dir, base_dir)
        if not os.path.isdir(existing_dir):
            continue
        for fn in os.listdir(existing_dir):
            if fn.startswith('.'):
                continue
            rel = f'{base_dir}/{fn}'
            abs_p = os.path.join(existing_dir, fn)
            if not os.path.isfile(abs_p):
                continue
            if rel not in new_rel_set and os.path.normcase(os.path.abspath(abs_p)) not in old_abs_set:
                raise RuntimeError(f'预检失败，目标目录存在未纳入计划的残留文件：{rel}')

    # 2) 全部产物写入 staging 并逐个校验 MD5
    stage_root = atomic_io.staging_dir(archive_dir, 'rename')
    stage_img = os.path.join(stage_root, '原图文件')
    stage_vid = os.path.join(stage_root, '视频文件')
    os.makedirs(stage_img, exist_ok=True)
    os.makedirs(stage_vid, exist_ok=True)
    backups = []
    try:
        for p, key, idx, old_rel, new_rel, expected_md5 in plan:
            old_abs = os.path.join(archive_dir, old_rel)
            stage_abs = os.path.join(stage_root, new_rel)
            atomic_io.copy_verified(old_abs, stage_abs, expected_md5)
            p[key][idx]['path'] = new_rel

        img_manifest, vid_manifest = _build_manifests(data, archive_dir)
        img_fields = ['文件路径', '帖子编号', '朋友圈时间', '分辨率', '文件大小KB', '格式', '分类', '正文摘要', 'MD5']
        vid_fields = ['文件路径', '帖子编号', '朋友圈时间', '时长秒', '分辨率', '文件大小MB', '格式', 'MD5', '正文摘要']
        write_csv(os.path.join(stage_img, '原图文件清单.csv'), img_manifest, img_fields)
        atomic_io.atomic_write_json(os.path.join(stage_img, '原图文件清单.json'), img_manifest)
        if vid_manifest:
            write_csv(os.path.join(stage_vid, '视频文件清单.csv'), vid_manifest, vid_fields)
            atomic_io.atomic_write_json(os.path.join(stage_vid, '视频文件清单.json'), vid_manifest)

        izip_entries = [(os.path.join(stage_img, '原图文件清单.csv'), '原图文件/原图文件清单.csv'),
                        (os.path.join(stage_img, '原图文件清单.json'), '原图文件/原图文件清单.json')]
        for m in img_manifest:
            izip_entries.append((os.path.join(stage_root, m['文件路径']), m['文件路径']))
        izip = os.path.join(archive_dir, '原图文件_独立打包.zip')
        stage_izip = os.path.join(stage_root, '原图文件_独立打包.zip')
        atomic_io.pack_zip_from_manifest(stage_izip, izip_entries)

        vzip = os.path.join(archive_dir, '原视频文件_打包.zip')
        stage_vzip = None
        if vid_manifest:
            vzip_entries = [(os.path.join(stage_vid, '视频文件清单.csv'), '视频文件/视频文件清单.csv'),
                            (os.path.join(stage_vid, '视频文件清单.json'), '视频文件/视频文件清单.json')]
            for m in vid_manifest:
                vzip_entries.append((os.path.join(stage_root, m['文件路径']), m['文件路径']))
            stage_vzip = os.path.join(stage_root, '原视频文件_打包.zip')
            atomic_io.pack_zip_from_manifest(stage_vzip, vzip_entries, compression=zipfile.ZIP_STORED)

        atomic_io.atomic_write_json(os.path.join(stage_root, 'posts.json'), data)

        # 3) 全部校验通过：目录、ZIP、posts.json 作为同一事务提交，失败整体回滚
        items = [
            ('dir', os.path.join(archive_dir, '原图文件'), stage_img),
            ('dir', os.path.join(archive_dir, '视频文件'), stage_vid),
            ('file', izip, stage_izip),
        ]
        if stage_vzip:
            items.append(('file', vzip, stage_vzip))
        items.append(('file', posts_path, os.path.join(stage_root, 'posts.json')))
        backups.append(atomic_io.commit_replacements(items, archive_dir))
    finally:
        if os.path.isdir(stage_root) and not os.listdir(stage_root):
            os.rmdir(stage_root)
        elif os.path.isdir(stage_root):
            print(f'[warn] 原子重命名未完成，暂存目录已保留供排查：{stage_root}')

    # 4) 重渲染 HTML/MD（含位置标签、筛选、搜索）并核对相对链接
    _html_path, missing = render(archive_dir)
    assert missing == 0, f'渲染后缺失本地链接 {missing}'

    zips = [os.path.join(archive_dir, '原图文件_独立打包.zip')]
    if vid_manifest:
        zips.append(os.path.join(archive_dir, '原视频文件_打包.zip'))
    for zp in zips:
        with zipfile.ZipFile(zp) as z:
            assert z.testzip() is None, f'CRC 错误: {zp}'

    if full_zip:
        fz = full_zip_path or os.path.abspath(os.path.basename(archive_dir) + '_完整存档.zip')
        entries = _full_zip_entries(data, archive_dir)
        atomic_io.pack_zip_from_manifest(fz, entries)
        zips.append(fz)

    print(f'重命名完成：图片 {len(img_manifest)} 个，视频 {len(vid_manifest)} 个；MD5 全部未变，缺失链接 0，ZIP CRC 全部通过，备份目录 {backups}。')
    return zips


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--archive-dir', required=True)
    ap.add_argument('--full-zip', action='store_true', help='同时重新生成外层完整存档 ZIP')
    ap.add_argument('--full-zip-path', default=None, help='外层完整 ZIP 输出路径（默认在工作区）')
    args = ap.parse_args()
    run(args.archive_dir, args.full_zip, args.full_zip_path)
