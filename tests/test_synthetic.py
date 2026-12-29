"""离线合成测试：验证安全修复项，不接触真实微信缓存或个人数据。

运行：python -m unittest discover -s tests -v
"""
import argparse
import contextlib
import hashlib
import io
import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
from unittest.mock import patch
from datetime import date
from pathlib import Path

import numpy as np
from PIL import Image

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / 'wechat-moments-archive' / 'scripts'
sys.path.insert(0, str(SCRIPTS))

import atomic_io
import download_videos
import extract_details
import match_originals
import rebuild_archive_after_timefix
import remap_videos_by_frames
import render_archive
import rename_deliverables
import sns_cache
import win_ui
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


def make_jpeg(color=(120, 80, 200), size=(64, 64)):
    buf = io.BytesIO()
    Image.new('RGB', size, color).save(buf, format='JPEG', quality=90)
    return buf.getvalue()


def make_dat(jpg, key):
    """按微信 4.x Sns/Img 07085632 格式构造合成加密缓存。"""
    head = jpg[:1024].ljust(1024, b'\x00')
    head_padded = head + bytes([16]) * 16
    enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    cipher = enc.update(head_padded) + enc.finalize()
    assert len(cipher) == 1040
    tail = jpg[1024:]
    xl = len(tail)
    xored = bytes(v ^ sns_cache.XOR_KEY for v in tail)
    return sns_cache.MAGIC + b'\x00' * 6 + struct.pack('<I', xl) + b'\x00' + cipher + xored


def post(id_, dt_str, img_bytes, media_rel=None):
    md5 = hashlib.md5(img_bytes).hexdigest()
    return {
        'id': id_, 'datetime': dt_str, 'date': dt_str[:10], 'time': dt_str[11:],
        'weekday': '星期一', 'comment': '合成测试文本', 'ts_raw': dt_str,
        'detail_img': f'details/post_{id_ + 1:04d}.png',
        'original_images': [{'path': f'原图文件/post_{id_ + 1:04d}_img1.jpg',
                             'w': 64, 'h': 64, 'bytes': len(img_bytes), 'kind': '缩略图(<500px)', 'md5': md5}],
        'videos': [],
        'media': media_rel,
    }


class SyntheticTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_atomic_replace_dir_and_backup(self):
        target = self.root / '原图文件'
        target.mkdir()
        (target / 'old.jpg').write_bytes(b'OLD')
        stage = self.root / 'staging'
        stage.mkdir()
        (stage / 'new.jpg').write_bytes(b'NEW')
        backup = atomic_io.atomic_replace_dir(str(target), str(stage))
        self.assertEqual((target / 'new.jpg').read_bytes(), b'NEW')
        self.assertEqual((Path(backup) / 'old.jpg').read_bytes(), b'OLD')
        self.assertFalse((target / 'old.jpg').exists())

    def test_zip_strictly_from_manifest(self):
        d = self.root / 'files'
        d.mkdir()
        (d / 'a.jpg').write_bytes(b'A')
        (d / 'residual.tmp').write_bytes(b'SHOULD_NOT_BE_INCLUDED')
        zp = self.root / 'out.zip'
        atomic_io.pack_zip_from_manifest(str(zp), [(str(d / 'a.jpg'), '原图文件/a.jpg')])
        with zipfile.ZipFile(zp) as z:
            self.assertEqual(z.namelist(), ['原图文件/a.jpg'])
            self.assertIsNone(z.testzip())

    def test_export_preserves_existing_on_missing_source(self):
        arch = self.root / 'archive'
        orig = arch / '原图文件'
        orig.mkdir(parents=True)
        sentinel = orig / 'sentinel.jpg'
        sentinel.write_bytes(b'KEEP_ME')
        zpath = arch / '原图文件_独立打包.zip'
        zpath.write_bytes(b'OLD_ZIP')
        data = {'posts': [post(0, '2024-01-01 12:00', make_jpeg())]}
        data['posts'][0]['_src_for_export'] = [(str(self.root / 'missing.jpg'), 64, 64, 0.99)]
        work = self.root / 'work'
        work.mkdir()
        with self.assertRaises(FileNotFoundError):
            match_originals.do_export(data, data['posts'], str(arch), {}, accept_partial_notes=False)
        self.assertEqual(sentinel.read_bytes(), b'KEEP_ME')
        self.assertEqual(zpath.read_bytes(), b'OLD_ZIP')

    def test_export_commits_on_success(self):
        arch = self.root / 'archive'
        orig = arch / '原图文件'
        orig.mkdir(parents=True)
        (orig / 'old.jpg').write_bytes(b'OLD')
        src = self.root / 'src.jpg'
        jpg = make_jpeg()
        src.write_bytes(jpg)
        data = {'posts': [post(0, '2024-01-01 12:00', jpg)]}
        data['posts'][0]['_src_for_export'] = [(str(src), 64, 64, 0.99)]
        work = self.root / 'work'
        work.mkdir()
        summary = match_originals.do_export(data, data['posts'], str(arch), {}, accept_partial_notes=False)
        self.assertEqual(summary['exported_files'], 1)
        self.assertFalse((orig / 'old.jpg').exists())
        self.assertEqual(len(data['posts'][0]['original_images']), 1)
        self.assertTrue(os.path.isdir(summary['backup_dir']))
        with zipfile.ZipFile(arch / '原图文件_独立打包.zip') as z:
            self.assertIsNone(z.testzip())
            self.assertTrue(any(n.endswith('post_0000_img1.jpg') for n in z.namelist()))

    def test_video_pack_empty_map_keeps_existing_mp4(self):
        arch = self.root / 'archive'
        vdir = arch / '视频文件'
        vdir.mkdir(parents=True)
        sentinel = vdir / 'existing.mp4'
        sentinel.write_bytes(b'EXISTING_MP4')
        p = post(0, '2024-01-01 12:00', make_jpeg())
        (arch / 'posts.json').write_text(json.dumps({'posts': [p]}, ensure_ascii=False), encoding='utf-8')
        vmap = self.root / 'videos_log.json'
        vmap.write_text('{}', encoding='utf-8')
        orig_resolve = download_videos.resolve_ffmpeg
        download_videos.resolve_ffmpeg = lambda *a, **k: 'unused'
        try:
            args = argparse.Namespace(map=str(vmap), archive_dir=str(arch), work=str(self.root),
                                      ffmpeg=None, name_style='datetime')
            download_videos.cmd_pack(args)
        finally:
            download_videos.resolve_ffmpeg = orig_resolve
        self.assertEqual(sentinel.read_bytes(), b'EXISTING_MP4')
        self.assertEqual(json.loads((arch / 'posts.json').read_text(encoding='utf-8'))['posts'][0]['videos'], [])

    def test_sns_key_never_persisted_or_printed(self):
        key = b'SYNTHETIC16BYTES'  # 16 bytes，纯合成
        jpg = make_jpeg()
        cache = self.root / 'cache' / '2026-01' / 'Sns' / 'Img' / 'ab'
        cache.mkdir(parents=True)
        (cache / 'synthetic.dat').write_bytes(make_dat(jpg, key))
        out = self.root / 'pool'
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            idx = sns_cache.build_pool(str(self.root / 'cache'), str(out), key, include_extra=False)
        self.assertEqual(len(idx), 1)
        pool_index = json.loads((out / 'pool_index.json').read_text(encoding='utf-8'))
        self.assertNotIn('key_hex', pool_index)
        self.assertIn('key_fingerprint', pool_index)
        self.assertNotIn(key.decode('ascii'), buf.getvalue())
        self.assertNotIn(key.hex(), (out / 'pool_index.json').read_text(encoding='utf-8'))

    def test_detail_identity_threshold(self):
        self.assertEqual(match_originals_module_threshold(), 5.0)

    def test_no_silent_archive_year_fallback(self):
        d = date(2026, 12, 27)
        iso, _t, reason = extract_details.parse_ts_robust('202年12月26日15:56', d)
        self.assertIsNone(iso)
        self.assertIn('需人工确认', reason)
        iso, _t, reason = extract_details.ts_to_iso('12月26日15:56', d)
        self.assertIsNone(iso)
        self.assertIn('需人工确认', reason)
        iso, t, _r = extract_details.parse_ts_robust('2024年12月26日15:56', d)
        self.assertEqual(iso, '2024-12-26 15:56')
        self.assertEqual(t, '15:56')

    def test_rename_same_minute_no_collision_and_atomic(self):
        arch = self.root / 'archive'
        orig = arch / '原图文件'
        orig.mkdir(parents=True)
        j0, j1 = make_jpeg((255, 0, 0)), make_jpeg((0, 255, 0))
        data = {'owner': '测试', 'archive_date': '2026-01-01',
                'posts': [post(0, '2024-01-01 12:00', j0), post(1, '2024-01-01 12:00', j1)]}
        (arch / 'details').mkdir()
        for p, raw in zip(data['posts'], (j0, j1)):
            (arch / p['original_images'][0]['path']).write_bytes(raw)
            Image.new('RGB', (32, 32), (10, 10, 10)).save(arch / p['detail_img'])
        atomic_io.atomic_write_json(arch / 'posts.json', data)
        rename_deliverables.run(str(arch))
        out = json.loads((arch / 'posts.json').read_text(encoding='utf-8'))
        names = [p['original_images'][0]['path'] for p in out['posts']]
        self.assertEqual(len(set(names)), 2)
        self.assertTrue(any('_p0000_' in n for n in names))
        self.assertTrue(any('_p0001_' in n for n in names))
        for p, raw in zip(out['posts'], (j0, j1)):
            self.assertEqual((arch / p['original_images'][0]['path']).read_bytes(), raw)
        with zipfile.ZipFile(arch / '原图文件_独立打包.zip') as z:
            self.assertEqual(sorted(z.namelist()),
                             sorted(['原图文件/' + n.split('/')[-1] for n in names]
                                    + ['原图文件/原图文件清单.csv', '原图文件/原图文件清单.json']))

    def test_rename_failure_preserves_archive(self):
        arch = self.root / 'archive'
        orig = arch / '原图文件'
        orig.mkdir(parents=True)
        p = post(0, '2024-01-01 12:00', make_jpeg())
        (arch / p['original_images'][0]['path']).write_bytes(make_jpeg())
        atomic_io.atomic_write_json(arch / 'posts.json', {'posts': [p]})
        before = (arch / p['original_images'][0]['path']).read_bytes()
        p['original_images'][0]['md5'] = '0' * 32
        atomic_io.atomic_write_json(arch / 'posts.json', {'posts': [p]})
        with self.assertRaises(RuntimeError):
            rename_deliverables.run(str(arch))
        self.assertEqual((arch / p['original_images'][0]['path']).read_bytes(), before)

    def test_match_cells_stream_batched(self):
        thumbs = [Image.new('RGB', (64, 64), (i * 40 % 255, 90, 160)) for i in range(5)]
        pool = type('P', (), {'n': len(thumbs), 'thumbs': thumbs,
                              'w_arr': np.array([64] * 5),
                              'h_arr': np.array([64] * 5),
                              'sz_arr': np.array([1000] * 5)})()
        cells = [Image.new('RGB', (48, 48), (i * 40 % 255, 90, 160)) for i in range(3)]
        res = match_originals.match_cells_stream(pool, cells, min_ncc=0.9, thorough=False)
        self.assertEqual(len(res), 3)
        for r in res:
            self.assertIn('idx', r)
            self.assertTrue(0 <= r['idx'] < pool.n)

    def test_commit_replacements_rolls_back_on_failure(self):
        target = self.root / 'dir_target'
        target.mkdir()
        (target / 'old.txt').write_bytes(b'OLD')
        f_target = self.root / 'f.txt'
        f_target.write_bytes(b'OLD_F')
        d_stage = self.root / 'd_stage'
        d_stage.mkdir()
        (d_stage / 'new.txt').write_bytes(b'NEW')
        with self.assertRaises(FileNotFoundError):
            atomic_io.commit_replacements([
                ('dir', str(target), str(d_stage)),
                ('file', str(f_target), str(self.root / 'missing_stage.txt')),
            ], str(self.root))
        self.assertEqual((target / 'old.txt').read_bytes(), b'OLD')
        self.assertEqual(f_target.read_bytes(), b'OLD_F')

    def test_export_rolls_back_when_posts_replace_fails(self):
        arch = self.root / 'archive'
        orig = arch / '原图文件'
        orig.mkdir(parents=True)
        (orig / 'sentinel.jpg').write_bytes(b'KEEP')
        zpath = arch / '原图文件_独立打包.zip'
        zpath.write_bytes(b'OLD_ZIP')
        (arch / 'posts.json').write_text('OLD_POSTS', encoding='utf-8')
        src = self.root / 'src.jpg'
        src.write_bytes(make_jpeg())
        data = {'posts': [post(0, '2024-01-01 12:00', make_jpeg())]}
        data['posts'][0]['_src_for_export'] = [(str(src), 64, 64, 0.99)]
        real_replace = os.replace

        def flaky(a, b):
            if str(b).endswith('posts.json'):
                raise OSError('simulated posts.json failure')
            return real_replace(a, b)

        os.replace = flaky
        try:
            with self.assertRaises(OSError):
                match_originals.do_export(data, data['posts'], str(arch), {})
        finally:
            os.replace = real_replace
        self.assertEqual((orig / 'sentinel.jpg').read_bytes(), b'KEEP')
        self.assertEqual(zpath.read_bytes(), b'OLD_ZIP')
        self.assertEqual((arch / 'posts.json').read_text(encoding='utf-8'), 'OLD_POSTS')

    def test_video_pack_carries_unmapped_posts_and_adds_post_id(self):
        arch = self.root / 'archive'
        vdir = arch / '视频文件'
        vdir.mkdir(parents=True)
        jpg = make_jpeg()
        raw0, raw1 = b'FAKE_MP4_0', b'FAKE_MP4_1'
        name0, name1 = 'old_0.mp4', 'old_1.mp4'
        (vdir / name0).write_bytes(raw0)
        (vdir / name1).write_bytes(raw1)
        p0, p1 = post(0, '2024-01-01 12:00', jpg), post(1, '2024-01-01 12:00', jpg)
        p0['videos'] = [{'path': f'视频文件/{name0}', 'md5': hashlib.md5(raw0).hexdigest(),
                         'w': 64, 'h': 64, 'duration_s': 1.0, 'bytes': len(raw0)}]
        p1['videos'] = [{'path': f'视频文件/{name1}', 'md5': hashlib.md5(raw1).hexdigest(),
                         'w': 64, 'h': 64, 'duration_s': 1.0, 'bytes': len(raw1)}]
        atomic_io.atomic_write_json(arch / 'posts.json', {'posts': [p0, p1]})
        src0 = self.root / 'new0.mp4'
        src0.write_bytes(raw0)
        vmap = self.root / 'videos_log.json'
        atomic_io.atomic_write_json(vmap, {'0': [str(src0)]})

        def fake_run(cmd, **kwargs):
            if '-frames:v' in cmd:
                Image.new('RGB', (16, 16), (10, 20, 30)).save(cmd[-1])
            return subprocess.CompletedProcess(cmd, 0, '', '')

        with patch.object(download_videos.subprocess, 'run', side_effect=fake_run), \
             patch.object(download_videos, 'probe_ffmpeg', return_value=(1.0, 64, 64)), \
             patch.object(download_videos, 'resolve_ffmpeg', return_value='unused'):
            args = argparse.Namespace(map=str(vmap), archive_dir=str(arch), work=str(self.root),
                                      ffmpeg=None, name_style='datetime')
            download_videos.cmd_pack(args)

        out = json.loads((arch / 'posts.json').read_text(encoding='utf-8'))
        paths = [v['path'] for p in out['posts'] for v in p['videos']]
        self.assertEqual(len(paths), 2)
        self.assertTrue(any('_p0000_' in x for x in paths))
        self.assertTrue(any(x.endswith('old_1.mp4') for x in paths))
        for p in out['posts']:
            for v in p['videos']:
                fp = arch / v['path']
                self.assertTrue(fp.is_file())
                self.assertEqual(atomic_io.md5_of(fp), v['md5'])
        with zipfile.ZipFile(arch / '原视频文件_打包.zip') as z:
            self.assertEqual(len([n for n in z.namelist() if n.endswith('.mp4')]), 2)
            self.assertIsNone(z.testzip())

    def test_video_pack_same_minute_names_include_post_id(self):
        arch = self.root / 'archive'
        arch.mkdir()
        jpg = make_jpeg()
        raw0, raw1 = b'FAKE_MP4_A', b'FAKE_MP4_B'
        src0, src1 = self.root / 'a.mp4', self.root / 'b.mp4'
        src0.write_bytes(raw0)
        src1.write_bytes(raw1)
        p0, p1 = post(0, '2024-01-01 12:00', jpg), post(1, '2024-01-01 12:00', jpg)
        atomic_io.atomic_write_json(arch / 'posts.json', {'posts': [p0, p1]})
        vmap = self.root / 'videos_log.json'
        atomic_io.atomic_write_json(vmap, {'0': [str(src0)], '1': [str(src1)]})

        def fake_run(cmd, **kwargs):
            if '-frames:v' in cmd:
                Image.new('RGB', (16, 16), (10, 20, 30)).save(cmd[-1])
            return subprocess.CompletedProcess(cmd, 0, '', '')

        with patch.object(download_videos.subprocess, 'run', side_effect=fake_run), \
             patch.object(download_videos, 'probe_ffmpeg', return_value=(1.0, 64, 64)), \
             patch.object(download_videos, 'resolve_ffmpeg', return_value='unused'):
            args = argparse.Namespace(map=str(vmap), archive_dir=str(arch), work=str(self.root),
                                      ffmpeg=None, name_style='datetime')
            download_videos.cmd_pack(args)
        out = json.loads((arch / 'posts.json').read_text(encoding='utf-8'))
        paths = [p['videos'][0]['path'] for p in out['posts']]
        self.assertEqual(len(set(paths)), 2)
        self.assertTrue(any('_p0000_' in x for x in paths))
        self.assertTrue(any('_p0001_' in x for x in paths))

    def test_rebuild_failure_preserves_old_manifests(self):
        arch = self.root / 'archive'
        orig = arch / '原图文件'
        orig.mkdir(parents=True)
        jpg = make_jpeg()
        (orig / 'post_0000_img1.jpg').write_bytes(jpg)
        p = post(0, '2024-01-01 12:00', jpg)
        p['videos'] = [{'path': '视频文件/missing.mp4', 'md5': '0' * 32,
                        'w': 64, 'h': 64, 'duration_s': 1.0, 'bytes': 10}]
        atomic_io.atomic_write_json(arch / 'posts.json', {'owner': '测试', 'posts': [p]})
        old_csv = orig / '原图文件清单.csv'
        old_csv.write_text('OLD_CSV', encoding='utf-8')
        with patch.object(sys, 'argv', ['rebuild', '--archive-dir', str(arch)]):
            with self.assertRaises(RuntimeError):
                rebuild_archive_after_timefix.main()
        self.assertEqual(old_csv.read_text(encoding='utf-8'), 'OLD_CSV')
        out = json.loads((arch / 'posts.json').read_text(encoding='utf-8'))
        self.assertEqual(out['posts'][0]['videos'][0]['path'], '视频文件/missing.mp4')

    def test_render_uses_event_listeners_and_url_encoding(self):
        arch = self.root / 'archive'
        orig = arch / '原图文件'
        orig.mkdir(parents=True)
        jpg = make_jpeg()
        fn = "post_0000'quote_img1.jpg"
        (orig / fn).write_bytes(jpg)
        p = post(0, '2024-01-01 12:00', jpg)
        p['original_images'][0]['path'] = f'原图文件/{fn}'
        p['location'] = 'A & B Coffee'
        (arch / 'details').mkdir()
        Image.new('RGB', (16, 16), (20, 20, 20)).save(arch / p['detail_img'])
        atomic_io.atomic_write_json(arch / 'posts.json', {'owner': '测试', 'posts': [p]})
        html_path, missing = render_archive.render(str(arch))
        s = Path(html_path).read_text(encoding='utf-8')
        self.assertEqual(missing, 0)
        self.assertNotIn('onclick="openLightbox', s)
        self.assertIn('data-lightbox="原图文件/post_0000&#x27;quote_img1.jpg"', s)
        self.assertIn('keyword=A%20%26%20B%20Coffee', s)

    def test_empty_pool_raises_clear_error(self):
        empty = self.root / 'empty_pool'
        empty.mkdir()
        with self.assertRaises(ValueError) as cm:
            match_originals.Pool([str(empty)], preload=False)
        self.assertIn('原图池为空', str(cm.exception))

    def test_precommit_hook_scans_itself_and_has_no_private_words(self):
        hook = (REPO / '.githooks' / 'pre-commit').read_text(encoding='utf-8')
        for w in ('2b56' + 'ca95', 'andy' + 'chiu', '军' + '伟'):
            self.assertNotIn(w, hook)
        repo = self.root / 'gitrepo'
        (repo / '.githooks').mkdir(parents=True)
        dst = repo / '.githooks' / 'pre-commit'
        dst.write_text(hook, encoding='utf-8')
        subprocess.run(['git', 'init', '-q'], cwd=repo, check=True, capture_output=True)
        subprocess.run(['git', 'add', '.'], cwd=repo, check=True, capture_output=True)
        r = subprocess.run([sys.executable, str(dst), '--all'], cwd=repo, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        sample = 'FOUND_' + 'KEY_HEX=deadbeef'  # 拆开拼接，避免测试源码本身触发通用扫描
        dst.write_text(hook + '\nSAMPLE = "' + sample + '"\n', encoding='utf-8')
        subprocess.run(['git', 'add', '.'], cwd=repo, check=True, capture_output=True)
        r = subprocess.run([sys.executable, str(dst), '--all'], cwd=repo, capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn('pre-commit', r.stderr)

    def test_guard_input_fail_closed_on_unknown_desktop_or_foreground(self):
        class Stub:
            def __init__(self, fg, desk, desktop_name=''):
                self.fg, self.desk, self.desktop_name = fg, desk, desktop_name

            def GetForegroundWindow(self):
                return self.fg

            def OpenInputDesktop(self, *a):
                return self.desk

            def GetUserObjectInformationW(self, h, i, buf, n, need):
                buf.value = self.desktop_name
                return 1

            def GetWindowTextW(self, *a):
                return 0

            def GetClassNameW(self, *a):
                return 0

            def GetWindowThreadProcessId(self, *a):
                return 0

            def OpenProcess(self, *a):
                return 0

        orig_u32 = win_ui.user32
        orig_close = win_ui._close_desktop
        try:
            win_ui._close_desktop = lambda h: None
            win_ui.user32 = Stub(0, 0)
            locked, reason = win_ui.is_input_locked()
            self.assertTrue(locked)
            self.assertIn('fail-closed', reason)
            with self.assertRaises(RuntimeError):
                win_ui.guard_input(123)
            win_ui.user32 = Stub(999, 1, 'Default')
            locked, _reason = win_ui.is_input_locked()
            self.assertFalse(locked)
            with self.assertRaises(RuntimeError):
                win_ui.guard_input(123)
            win_ui.guard_input(999)  # 前台与目标一致时允许
        finally:
            win_ui.user32 = orig_u32
            win_ui._close_desktop = orig_close

    def test_remap_assigns_multiple_videos_per_post(self):
        v = remap_videos_by_frames.vec(Image.new('RGB', (32, 32), (80, 90, 120)))
        C = np.stack([v] * 3)
        Cm = np.stack([v])
        cell_pid = np.array([0, 0, 0])
        cell_slot = np.array([0, 1, 2])
        fvecs_map = {'a.mp4': [(v, v)], 'b.mp4': [(v, v)]}
        scores = [(0.99, 'a.mp4'), (0.98, 'b.mp4')]
        res = remap_videos_by_frames.assign_videos(
            scores, fvecs_map, C, Cm, cell_pid, cell_slot, cell_pid, [{'id': 0}], {0: 3})
        self.assertEqual(sorted(res['0']), ['a.mp4', 'b.mp4'])


def match_originals_module_threshold():
    import collect_details_v2
    return collect_details_v2.FULL_SAD_MAX


if __name__ == '__main__':
    unittest.main()
