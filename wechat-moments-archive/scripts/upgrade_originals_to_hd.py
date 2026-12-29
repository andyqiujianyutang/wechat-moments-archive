"""把归档中误选的缩略图升级为微信缓存中同图的高清原文件。

依据候选 JSON（中心裁切 48x48 NCC >= 0.95 的候选对，含 `q_idx/big_idx/ncc`）
及池元数据 JSON（含 `paths` 列表），执行全局一对一贪心分配（按分数降序，
每个高清文件只用一次），覆盖写入原图文件目录，并同步更新 posts.json、
清单 CSV/JSON、ZIP 与 HTML/MD。采用原子提交，失败不破坏现有归档。

用法：
  python upgrade_originals_to_hd.py --archive-dir "<好友的朋友圈>" \
      --pool-meta pool_meta.json --candidates upgrade_candidates.json
"""
import argparse
import atomic_io
import csv
import json
import os
import time
import zipfile

from PIL import Image

import match_originals as mo
import render_archive as ra


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--archive-dir', required=True)
    ap.add_argument('--pool-meta', required=True, help='含 paths 列表的原图池元数据 JSON')
    ap.add_argument('--candidates', required=True, help='含 q_idx / big_idx / ncc 的候选对 JSON')
    ap.add_argument('--no-render', action='store_true', help='跳过 HTML/MD 重渲染')
    args = ap.parse_args()

    root = os.path.abspath(args.archive_dir)
    orig = os.path.join(root, '原图文件')
    meta = json.load(open(args.pool_meta, encoding='utf-8'))
    cand = json.load(open(args.candidates, encoding='utf-8'))
    t0 = time.time()
    data = json.load(open(os.path.join(root, 'posts.json'), encoding='utf-8'))
    posts = data['posts']
    man = json.load(open(os.path.join(orig, '原图文件清单.json'), encoding='utf-8'))

    flat = [o for p in posts for o in p.get('original_images', [])]
    assert len(flat) == len(man), (len(flat), len(man))
    for i, (o, m) in enumerate(zip(flat, man)):
        assert o['path'] == m['文件路径'], (i, o['path'], m['文件路径'])
    print('清单与 posts.json 展平顺序一致：', len(flat), flush=True)

    pairs = sorted(zip(cand['q_idx'], cand['big_idx'], cand['ncc']), key=lambda x: -x[2])
    used_big, chosen = set(), {}
    for q, b, s in pairs:
        if b in used_big or q in chosen:
            continue
        used_big.add(b)
        chosen[q] = (b, s)
    print('一对一分配后升级数量：', len(chosen), '/', len(flat), flush=True)

    # 全部写入 staging 并校验，成功后才原子替换现有目录、ZIP 与 posts.json
    stage = atomic_io.staging_dir(root, 'hd_upgrade')
    img_stage = os.path.join(stage, 'imgs')
    os.makedirs(img_stage)
    try:
        upgraded = 0
        bytes_before = sum(o['bytes'] for o in flat)
        for q, o in enumerate(flat):
            b, crop_ncc = chosen.get(q, (None, None))
            src = meta['paths'][b] if b is not None else os.path.join(root, o['path'])
            if not os.path.isfile(src):
                raise FileNotFoundError(f'原图源文件缺失：{src}')
            dst = os.path.join(img_stage, os.path.basename(o['path']))
            md5 = atomic_io.copy_verified(src, dst, None if b is not None else o['md5'])
            with Image.open(dst) as im:
                im.load()
                w, h = im.size
            if b is not None:
                flat[q].update({'w': w, 'h': h, 'bytes': os.path.getsize(dst),
                                'kind': mo.classify(w, h), 'md5': md5, 'crop_ncc': round(crop_ncc, 4)})
                man[q].update({'分辨率': f'{w}x{h}', '文件大小KB': round(os.path.getsize(dst) / 1024, 1),
                               '格式': ('PNG' if open(dst, 'rb').read(4) == b'\x89PNG' else 'JPG'),
                               '分类': mo.classify(w, h)})
                upgraded += 1
                if upgraded % 1000 == 0:
                    print('  已升级', upgraded, f'({time.time()-t0:.0f}s)', flush=True)

        fields = list(man[0].keys()) if man else ['文件路径']
        csv_p = os.path.join(img_stage, '原图文件清单.csv')
        json_p = os.path.join(img_stage, '原图文件清单.json')
        with open(csv_p, 'w', encoding='utf-8-sig', newline='') as f:
            wr = csv.DictWriter(f, fieldnames=fields)
            wr.writeheader()
            wr.writerows(man)
        atomic_io.atomic_write_json(json_p, man)

        entries = [(os.path.join(img_stage, os.path.basename(m['文件路径'])), m['文件路径']) for m in man]
        entries.append((csv_p, '原图文件/原图文件清单.csv'))
        entries.append((json_p, '原图文件/原图文件清单.json'))
        stage_zip = os.path.join(stage, '原图文件_独立打包.zip')
        atomic_io.pack_zip_from_manifest(stage_zip, entries)

        stage_posts = os.path.join(stage, 'posts.json')
        atomic_io.atomic_write_json(stage_posts, data)
        backup = atomic_io.commit_replacements([
            ('dir', orig, img_stage),
            ('file', os.path.join(root, '原图文件_独立打包.zip'), stage_zip),
            ('file', os.path.join(root, 'posts.json'), stage_posts),
        ], root)
    finally:
        if os.path.isdir(stage) and not os.listdir(stage):
            os.rmdir(stage)
        elif os.path.isdir(stage):
            print(f'[warn] 高清升级未完成，暂存目录已保留供排查：{stage}')

    bytes_after = sum(o['bytes'] for o in flat)
    print(f'升级 {upgraded} 张；字节总量：{bytes_before/1048576:.1f} MB -> {bytes_after/1048576:.1f} MB', flush=True)
    if not args.no_render:
        ra.render(root)
        print('HTML/MD 重渲染完成，总耗时', round(time.time() - t0), 's', flush=True)


if __name__ == '__main__':
    main()
