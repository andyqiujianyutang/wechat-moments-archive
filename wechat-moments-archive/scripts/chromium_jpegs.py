"""从被微信/CEF 独占锁住的 Chromium HTTP 磁盘缓存（Cache_Data 的 data_* / f_* 块文件）中共享读取并雕刻未加密 JPEG。
用途：朋友圈里的公众号文章封面（mmbiz.qpic.cn）等图片常由 Chromium 直接缓存明文 JPEG，可补充 Sns/Img 池。
"""
import argparse
import ctypes
import hashlib
import io
import os
import time
from ctypes import wintypes as wt
from PIL import Image

kernel32 = ctypes.windll.kernel32
GENERIC_READ = 0x80000000
OPEN_EXISTING = 3
FILE_SHARE_ALL = 7


def read_shared(path):
    """带 FILE_SHARE_READ|WRITE|DELETE 打开文件，绕过独占锁读取当前磁盘内容。"""
    h = kernel32.CreateFileW(path, GENERIC_READ, FILE_SHARE_ALL, None, OPEN_EXISTING, 0, None)
    if h == -1 or h == 0xFFFFFFFFFFFFFFFF or h is None:
        return None
    try:
        sz = os.path.getsize(path)
        if sz <= 0 or sz > 256 * 1024 * 1024:
            return None
        buf = (ctypes.c_ubyte * sz)()
        read = wt.DWORD(0)
        ok = kernel32.ReadFile(h, buf, sz, ctypes.byref(read), None)
        if not ok:
            return None
        return bytes(buf[:read.value])
    finally:
        kernel32.CloseHandle(h)


def carve_jpegs_from_bytes(data, out_dir, seen_md5, min_px=100, max_bytes=25 * 1024 * 1024):
    n = 0
    pos = 0
    while True:
        idx = data.find(b'\xff\xd8\xff', pos)
        if idx == -1:
            break
        b4 = data[idx + 3] if idx + 3 < len(data) else 0
        if b4 not in (0xE0, 0xE1, 0xE2, 0xDB, 0xC4):
            pos = idx + 3
            continue
        eoi = data.find(b'\xff\xd9', idx + 4, idx + max_bytes)
        if eoi != -1:
            blob = data[idx:eoi + 2]
            if len(blob) >= 4000:
                try:
                    im = Image.open(io.BytesIO(blob))
                    w, h = im.size
                    if w >= min_px and h >= min_px:
                        im.load()
                        md5 = hashlib.md5(blob).hexdigest()
                        if md5 not in seen_md5:
                            seen_md5.add(md5)
                            with open(os.path.join(out_dir, f'{md5}.jpg'), 'wb') as f:
                                f.write(blob)
                            n += 1
                            pos = eoi + 2
                            continue
                except Exception:
                    pass
        pos = idx + 3
    return n


def carve_profiles(profiles_root, out_dir):
    os.makedirs(out_dir, exist_ok=True)
    seen_md5 = set()
    total = 0
    for prof in sorted(os.listdir(profiles_root)):
        cd = os.path.join(profiles_root, prof, 'Cache', 'Cache_Data')
        if not os.path.isdir(cd):
            continue
        before = len(seen_md5)
        for fn in os.listdir(cd):
            if fn == 'index':
                continue
            d = read_shared(os.path.join(cd, fn))
            if d:
                total += carve_jpegs_from_bytes(d, out_dir, seen_md5)
        print(f'{prof}: 本配置新增 {len(seen_md5)-before} 张唯一 JPEG', flush=True)
    print(f'共雕刻出 {total} 张未加密 JPEG（MD5 去重），输出目录：{out_dir}')
    return total


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    home_appdata = os.environ.get('APPDATA', '')
    ap.add_argument('--profiles-root', default=os.path.join(home_appdata, 'Tencent', 'xwechat', 'radium', 'web', 'profiles'))
    ap.add_argument('--out', required=True)
    args = ap.parse_args()
    carve_profiles(args.profiles_root, args.out)
