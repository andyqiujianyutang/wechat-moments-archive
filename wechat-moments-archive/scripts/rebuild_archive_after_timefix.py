"""时间轴/位置/原图返工后重建归档：原图与视频清单、视频文件名、两个 ZIP、HTML/MD。

全量先写入 staging 并逐项校验，最后以单一事务提交；任一前置或交接点失败，
旧归档的目录、ZIP、清单、posts.json 与 HTML/MD 全部保持原样。

用法：
  python rebuild_archive_after_timefix.py --archive-dir "<好友的朋友圈>"
"""
import argparse
import atomic_io
import csv
import json
import os
import zipfile

import render_archive


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--archive-dir', required=True)
    args = ap.parse_args()
    root = os.path.abspath(args.archive_dir)

    p_json = os.path.join(root, 'posts.json')
    with open(p_json, encoding='utf-8') as f:
        data = json.load(f)
    posts = data['posts']
    print('载入 posts:', len(posts), flush=True)

    stage_root = atomic_io.staging_dir(root, 'rebuild')
    stage_orig = os.path.join(stage_root, '原图文件')
    stage_vid = os.path.join(stage_root, '视频文件')
    os.makedirs(stage_orig, exist_ok=True)
    os.makedirs(stage_vid, exist_ok=True)
    try:
        # 1) 原图清单（只读校验，不直接改写现有清单）
        orig_manifest = []
        for p in posts:
            for im in p.get('original_images', []):
                rel = im['path']
                ap = os.path.join(root, rel)
                if not os.path.isfile(ap):
                    raise RuntimeError('原图缺失: ' + rel)
                sz = os.path.getsize(ap)
                ext = os.path.splitext(rel)[1].upper().lstrip('.')
                orig_manifest.append({
                    '文件路径': rel, '帖子编号': p['id'] + 1, '朋友圈时间': p.get('datetime') or '',
                    '来源': p.get('source') or '', '分辨率': f"{im['w']}x{im['h']}",
                    '文件大小KB': round(sz / 1024, 1), '格式': ext, '分类': im['kind'],
                    '正文摘要': (p.get('comment') or '').replace('\n', ' ')[:50],
                })
        orig_dir = os.path.join(root, '原图文件')
        fields = ['文件路径', '帖子编号', '朋友圈时间', '来源', '分辨率', '文件大小KB', '格式', '分类', '正文摘要']
        stage_orig_csv = os.path.join(stage_orig, '原图文件清单.csv')
        stage_orig_json = os.path.join(stage_orig, '原图文件清单.json')
        with open(stage_orig_csv, 'w', encoding='utf-8-sig', newline='') as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            w.writerows(orig_manifest)
        atomic_io.atomic_write_json(stage_orig_json, orig_manifest)

        stage_oz = os.path.join(stage_root, '原图文件_独立打包.zip')
        atomic_io.pack_zip_from_manifest(
            stage_oz, [(os.path.join(root, m['文件路径']), m['文件路径']) for m in orig_manifest]
            + [(stage_orig_csv, '原图文件/原图文件清单.csv'),
               (stage_orig_json, '原图文件/原图文件清单.json')])

        # 2) 视频重命名（原始字节复制）+ 清单 + ZIP，全部写 staging
        vid_manifest, used_names = [], {}
        total_bytes, total_dur = 0, 0.0
        for p in posts:
            vs = p.get('videos') or []
            new_vs = []
            for j, v in enumerate(vs, start=1):
                src_rel = v['path']
                src_abs = os.path.join(root, src_rel)
                if not os.path.isfile(src_abs):
                    raise RuntimeError('视频缺失: ' + src_rel)
                md5 = atomic_io.md5_of(src_abs)
                if md5 != v['md5']:
                    raise RuntimeError('视频 MD5 不符: ' + src_rel)
                stamp = (p.get('datetime') or f"post_{p['id']:04d}").replace(' ', '_').replace(':', '-')
                suffix = '_video' if len(vs) == 1 else f'_video{j}'
                name = f'{stamp}_p{p["id"]:04d}{suffix}.mp4'
                if name in used_names and used_names[name] != md5:
                    raise RuntimeError('视频目标名碰撞: ' + name)
                used_names[name] = md5
                dst_abs = os.path.join(stage_vid, name)
                atomic_io.copy_verified(src_abs, dst_abs, md5)
                nv = dict(v)
                nv['path'] = f'视频文件/{name}'
                new_vs.append(nv)
                total_bytes += os.path.getsize(dst_abs)
                total_dur += v.get('duration_s', 0)
                vid_manifest.append({
                    '文件路径': nv['path'], '帖子编号': p['id'] + 1, '朋友圈时间': p.get('datetime') or '',
                    '时长秒': v.get('duration_s', ''), '分辨率': f"{v['w']}x{v['h']}",
                    '文件大小MB': round(os.path.getsize(dst_abs) / 1048576, 2), '格式': 'MP4', 'MD5': md5,
                    '正文摘要': (p.get('comment') or '').replace('\n', ' ')[:50],
                })
            p['videos'] = new_vs

        vfields = ['文件路径', '帖子编号', '朋友圈时间', '时长秒', '分辨率', '文件大小MB', '格式', 'MD5', '正文摘要']
        stage_vid_csv = os.path.join(stage_vid, '视频文件清单.csv')
        stage_vid_json = os.path.join(stage_vid, '视频文件清单.json')
        with open(stage_vid_csv, 'w', encoding='utf-8-sig', newline='') as f:
            w = csv.DictWriter(f, fieldnames=vfields)
            w.writeheader()
            w.writerows(vid_manifest)
        atomic_io.atomic_write_json(stage_vid_json, vid_manifest)
        stage_vz = os.path.join(stage_root, '原视频文件_打包.zip')
        vz_entries = [(os.path.join(stage_vid, os.path.basename(m['文件路径'])), m['文件路径'])
                      for m in vid_manifest]
        vz_entries += [(stage_vid_csv, '视频文件/视频文件清单.csv'),
                       (stage_vid_json, '视频文件/视频文件清单.json')]
        atomic_io.pack_zip_from_manifest(stage_vz, vz_entries, compression=zipfile.ZIP_STORED)
        print('视频清单/ZIP 预构建:', len(vid_manifest), '个,', round(total_bytes / 1048576, 1), 'MiB,',
              round(total_dur, 1), 's', flush=True)

        # 3) 新 posts.json 与 HTML/MD 全部写 staging
        data['stats']['original_files'] = len(orig_manifest)
        data['stats']['original_posts'] = sum(1 for p in posts if p.get('original_images'))
        data['stats']['video_files'] = len(vid_manifest)
        data['stats']['video_posts'] = sum(1 for p in posts if p.get('videos'))
        stage_posts = os.path.join(stage_root, 'posts.json')
        atomic_io.atomic_write_json(stage_posts, data)

        owner = data.get('owner') or (posts[0].get('owner') if posts else None) or '好友'
        base_name = f'{owner}的朋友圈'
        render_archive.render(root, owner=owner, data_override=data, out_dir=stage_root)

        # 4) 全部校验通过：单一事务提交目录、清单、ZIP、posts.json 与 HTML/MD
        items = [
            ('dir', os.path.join(root, '视频文件'), stage_vid),
            ('file', os.path.join(orig_dir, '原图文件清单.csv'), stage_orig_csv),
            ('file', os.path.join(orig_dir, '原图文件清单.json'), stage_orig_json),
            ('file', os.path.join(root, '原图文件_独立打包.zip'), stage_oz),
            ('file', os.path.join(root, '原视频文件_打包.zip'), stage_vz),
            ('file', p_json, stage_posts),
            ('file', os.path.join(root, base_name + '.html'), os.path.join(stage_root, base_name + '.html')),
            ('file', os.path.join(root, base_name + '.md'), os.path.join(stage_root, base_name + '.md')),
        ]
        atomic_io.commit_replacements(items, root)
        print('全部重建完成', flush=True)
    finally:
        if os.path.isdir(stage_root) and not os.listdir(stage_root):
            os.rmdir(stage_root)
        elif os.path.isdir(stage_root):
            print(f'[warn] 重建未完成，暂存目录已保留供排查：{stage_root}')


if __name__ == '__main__':
    main()
