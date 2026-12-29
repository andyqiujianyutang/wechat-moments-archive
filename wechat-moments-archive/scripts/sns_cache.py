"""微信 4.x PC 朋友圈图片缓存（cache/<YYYY-MM>/Sns/Img/<hex>/<hash>）离线解密与原图池构建。
已验证格式（文件魔数 07 08 56 32）：
  - 头部长度 15 字节；u32 little-endian @ offset 10 = xl，文件主体总长 1055 + xl（尾部可有多余附加字节，靠图像结束符截断）。
  - AES 段：raw[15:1055]（1040 字节密文），AES-128-ECB 解密 + PKCS7 去尾（通常恰好去掉 16 个 0x10），得到精确前 1024 字节明文。
  - XOR 尾段：raw[1055:1055+xl] 每字节 XOR 0xeb。
  - 拼接后 JPEG 截到最后一个 FF D9 + 2 字节；PNG 截到最后一个 IEND+CRC(12字节) 末尾。
安全约定：AES 密钥与具体微信安装/账号绑定，仅保存在进程内存中，**绝不写入
pool_index.json、日志或终端**。不同机器先用 `find-key` 自动发现（只打印成功与
指纹），或用环境变量 `WECHAT_SNS_KEY_HEX` 传入；不推荐 `--key-ascii`/`--key-hex`
命令行参数（会留在 shell 历史与进程列表中）。
"""
import argparse
import glob
import hashlib
import io
import json
import os
import re
import struct
import subprocess
import time
from PIL import Image
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

MAGIC = bytes.fromhex('07085632')
XOR_KEY = 0xEB


def decrypt_dat(raw, key):
    """返回 (plaintext_bytes_or_None, status_str)。key 为 16 字节 bytes。"""
    if raw[:4] != MAGIC:
        return None, 'bad_magic'
    if len(raw) < 1055:
        return None, 'too_small'
    xl = struct.unpack('<I', raw[10:14])[0]
    if 1055 + xl > len(raw):
        return None, 'xl_overflow'
    try:
        dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
        ph = dec.update(raw[15:1055]) + dec.finalize()
    except Exception as e:
        return None, 'aes_err:' + type(e).__name__
    pad = ph[-1]
    if not (1 <= pad <= 16 and ph[-pad:] == bytes([pad]) * pad):
        return None, 'bad_pkcs7'
    head = ph[:-pad]
    tail = bytes(v ^ XOR_KEY for v in raw[1055:1055 + xl])
    full = head + tail
    if full[:3] == b'\xff\xd8\xff':
        eoi = full.rfind(b'\xff\xd9')
        if eoi < 0:
            return None, 'no_eoi'
        return full[:eoi + 2], 'JPEG'
    elif full[:4] == b'\x89PNG':
        idx = full.rfind(b'IEND\xaeB\x60\x82')
        if idx < 0:
            return None, 'no_iend'
        return full[:idx + 8], 'PNG'
    return None, 'unknown_fmt:' + full[:6].hex()


def find_default_cache_roots():
    """返回 Documents/xwechat_files/<account>/cache 候选目录列表。"""
    home = os.path.expanduser('~')
    base = os.path.join(home, 'Documents', 'xwechat_files')
    roots = []
    if os.path.isdir(base):
        for acct in os.listdir(base):
            cd = os.path.join(base, acct, 'cache')
            if os.path.isdir(cd):
                roots.append(cd)
    return roots


def list_sns_img_files(cache_root):
    out = []
    for mdir in sorted(glob.glob(os.path.join(cache_root, '20*'))):
        imgdir = os.path.join(mdir, 'Sns', 'Img')
        for dp, _dns, fns in os.walk(imgdir):
            for fn in fns:
                fp = os.path.join(dp, fn)
                if os.path.isfile(fp):
                    out.append(fp)
    return out


def discover_cache_key(cache_root, max_candidates=600000):
    """从运行中的微信进程内存自动发现 Sns/Img 缓存 AES 密钥（16 字节）。
    原理：随机取若干 .dat 文件 offset 15 处的 16 字节密文块，明文必以 FF D8 FF 或 89 50 4E 47 开头。
    """
    files = list_sns_img_files(cache_root)
    if not files:
        raise FileNotFoundError(f'未找到 Sns/Img 缓存文件：{cache_root}')
    # 混合近期文件以保证多样性与代表性
    files_sorted = sorted(files, key=lambda p: os.path.getmtime(p), reverse=True)
    samples = []
    for fp in (files_sorted[:3] + files_sorted[len(files_sorted)//2:len(files_sorted)//2+2]):
        try:
            raw = open(fp, 'rb').read(31)
            if raw[:4] == MAGIC and len(raw) >= 31:
                samples.append(raw[15:31])
        except Exception:
            pass

    import ctypes, ctypes.wintypes as wt
    kernel32 = ctypes.windll.kernel32

    class MBI(ctypes.Structure):
        _fields_ = [('BaseAddress', ctypes.c_void_p), ('AllocationBase', ctypes.c_void_p),
                    ('AllocationProtect', wt.DWORD), ('RegionSize', ctypes.c_size_t),
                    ('State', wt.DWORD), ('Protect', wt.DWORD), ('Type', wt.DWORD)]

    out = subprocess.run(['tasklist', '/fo', 'csv', '/nh'], capture_output=True, text=True).stdout
    pids = []
    for line in out.splitlines():
        parts = line.strip('"').split('","')
        if len(parts) >= 2 and parts[0].lower() in ('weixin.exe', 'wechatappex.exe'):
            try:
                pid = int(parts[1])
                if pid not in pids:
                    pids.append(pid)
            except ValueError:
                pass

    re_alnum = re.compile(rb'[A-Za-z0-9]{16,48}(?![A-Za-z0-9])')
    re_hex32 = re.compile(rb'(?<![0-9a-fA-F])[0-9a-fA-F]{32}(?![0-9a-fA-F])')

    seen = set()
    t0 = time.time()

    def test_key(k):
        dec = Cipher(algorithms.AES(k), modes.ECB()).decryptor()
        p0 = dec.update(samples[0])
        if p0[:3] == b'\xff\xd8\xff' or p0[:4] == b'\x89PNG':
            ok_all = True
            for ct_blk in samples[1:]:
                d2 = Cipher(algorithms.AES(k), modes.ECB()).decryptor().update(ct_blk)
                if not (d2[:3] == b'\xff\xd8\xff' or d2[:4] == b'\x89PNG'):
                    ok_all = False
                    break
            if ok_all:
                return True
        return False

    for pid in pids:
        h = kernel32.OpenProcess(0x10 | 0x400, False, pid)
        if not h:
            continue
        addr = 0
        mbi = MBI()
        checked_here = 0
        found = None
        while addr < 0x7FFFFFFFFFFF and not found:
            if kernel32.VirtualQueryEx(h, ctypes.c_void_p(addr), ctypes.byref(mbi), ctypes.sizeof(mbi)) == 0:
                break
            ba = mbi.BaseAddress or 0
            sz = mbi.RegionSize
            nxt = ba + sz if sz > 0 else addr + 0x10000
            if mbi.State == 0x1000 and mbi.Protect in (0x02, 0x04, 0x08, 0x20, 0x40) and 0 < sz <= 64 * 1024 * 1024:
                buf = (ctypes.c_ubyte * sz)()
                read = ctypes.c_size_t(0)
                if kernel32.ReadProcessMemory(h, ctypes.c_void_p(ba), buf, sz, ctypes.byref(read)) and read.value > 0:
                    data = bytes(buf[:read.value])
                    cands = set()
                    for m in re_alnum.finditer(data):
                        s = m.group(0)
                        if len(s) == 16:
                            cands.add(s)
                        else:
                            # 16 字符全 hex 的密钥也常嵌在较长 token 中：取窗口前/中/后 16 切片
                            cands.add(s[:16]); cands.add(s[-16:])
                    for m in re_hex32.finditer(data):
                        try:
                            cands.add(bytes.fromhex(m.group(0).decode()))
                        except Exception:
                            pass
                    for k in cands:
                        if k in seen:
                            continue
                        seen.add(k)
                        checked_here += 1
                        if test_key(k):
                            found = k
                            break
                        if len(seen) >= max_candidates:
                            break
            addr = nxt
        kernel32.CloseHandle(h)
        print(f'pid {pid}: 扫描候选后累计去重 {len(seen)} 个，耗时 {time.time()-t0:.1f}s', flush=True)
        if found:
            return found
    raise RuntimeError('未能在微信进程内存中找到匹配的缓存 AES 密钥；请确认微信已登录且近期打开过朋友圈后重试，或手动用 --key-hex 指定。')


def build_pool(cache_root, out_dir, key, include_extra=True, limit=0):
    os.makedirs(out_dir, exist_ok=True)
    files = list_sns_img_files(cache_root)
    if limit:
        files = files[:limit]
    # 按内容 sha256 去重落盘
    index = {}
    errs = {}
    for fp in files:
        with open(fp, 'rb') as fin:
            pt, st = decrypt_dat(fin.read(), key)
        if pt is None:
            errs[st] = errs.get(st, 0) + 1
            continue
        h = hashlib.sha256(pt).hexdigest()
        if h not in index:
            try:
                im = Image.open(io.BytesIO(pt))
                im.verify()
                im2 = Image.open(io.BytesIO(pt))
                w, hh = im2.size
            except Exception as e:
                errs['pil_verify'] = errs.get('pil_verify', 0) + 1
                continue
            ext = 'png' if st == 'PNG' else 'jpg'
            dst = os.path.join(out_dir, f'{h[:32]}.{ext}')
            if not os.path.exists(dst):
                with open(dst, 'wb') as f:
                    f.write(pt)
            index[h] = {'path': os.path.abspath(dst), 'w': w, 'h': hh, 'bytes': len(pt),
                        'format': st, 'src': 'sns_cache', 'sample_dat': fp}
        else:
            index[h]['also_in'] = index[h].get('also_in', 0) + 1

    # 附加池：Sns/Video 未加密封面 jpg、HttpResource 图片（明文或同格式加密）
    if include_extra:
        extra_paths = []
        extra_paths += glob.glob(os.path.join(cache_root, '20*', 'Sns', 'Video', '*', '*.jpg'))
        extra_paths += [p for p in glob.glob(os.path.join(cache_root, '20*', 'HttpResource', '**', '*'), recursive=True)
                        if os.path.isfile(p)]
        for fp in extra_paths:
            raw = open(fp, 'rb').read()
            if raw[:4] == MAGIC:
                pt, st = decrypt_dat(raw, key)
                if pt is None:
                    continue
            elif raw[:3] == b'\xff\xd8\xff' or raw[:4] == b'\x89PNG':
                pt, st = raw, ('JPEG' if raw[:3] == b'\xff\xd8\xff' else 'PNG')
            else:
                continue
            h = hashlib.sha256(pt).hexdigest()
            if h in index:
                continue
            try:
                im = Image.open(io.BytesIO(pt))
                im.load()
                w, hh = im.size
                if w < 80 or hh < 80:
                    continue
            except Exception:
                continue
            ext = 'png' if st == 'PNG' else 'jpg'
            dst = os.path.join(out_dir, f'{h[:32]}.{ext}')
            if not os.path.exists(dst):
                with open(dst, 'wb') as f:
                    f.write(pt)
            index[h] = {'path': os.path.abspath(dst), 'w': w, 'h': hh, 'bytes': len(pt),
                        'format': st, 'src': 'sns_extra', 'sample_dat': fp}

    # 密钥只留在内存；索引仅记录不可逆指纹，便于排查“是否用了同一密钥”
    key_fingerprint = hashlib.sha256(key).hexdigest()[:16]
    with open(os.path.join(out_dir, 'pool_index.json'), 'w', encoding='utf-8') as f:
        json.dump({'key_fingerprint': key_fingerprint, 'count': len(index),
                   'items': list(index.values())}, f, ensure_ascii=False, indent=1)
    print(f'原图池构建完成：唯一文件 {len(index)} 个，错误统计 {errs}，密钥指纹 {key_fingerprint}，输出目录 {out_dir}')
    return index


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest='cmd', required=True)
    p_find = sub.add_parser('find-key')
    p_find.add_argument('--cache-root', required=True)
    p_dec = sub.add_parser('decrypt')
    p_dec.add_argument('--cache-root', default=None, help='不填则自动取 Documents/xwechat_files/*/cache 中 Sns/Img 最多的一个')
    p_dec.add_argument('--out', required=True)
    p_dec.add_argument('--key-hex', default=None, help='[不推荐，会进 shell 历史] 16 字节密钥 hex；建议改用环境变量 WECHAT_SNS_KEY_HEX')
    p_dec.add_argument('--key-ascii', default=None, help='[不推荐，会进 shell 历史] 16 字节 ASCII 密钥；建议自动发现或环境变量')
    p_dec.add_argument('--no-extra', action='store_true', help='不合并 Sns/Video 封面与 HttpResource 图片')
    p_dec.add_argument('--limit', type=int, default=0)
    args = ap.parse_args()

    if args.cmd == 'find-key':
        k = discover_cache_key(args.cache_root)
        print('密钥发现成功（仅输出不可逆指纹，不打印密钥明文）：', hashlib.sha256(k).hexdigest()[:16])
    else:
        cr = args.cache_root
        if not cr:
            roots = find_default_cache_roots()
            cr = max(roots, key=lambda r: len(list_sns_img_files(r)))
            print('自动选择 cache 根目录：', cr)
        env_hex = os.environ.get('WECHAT_SNS_KEY_HEX', '').strip()
        if args.key_hex:
            key = bytes.fromhex(args.key_hex)
        elif args.key_ascii:
            key = args.key_ascii.encode('ascii')
        elif env_hex:
            key = bytes.fromhex(env_hex)
        else:
            key = discover_cache_key(cr)
            print('自动发现密钥成功（不打印密钥明文）')
        build_pool(cr, args.out, key, include_extra=not args.no_extra, limit=args.limit)
