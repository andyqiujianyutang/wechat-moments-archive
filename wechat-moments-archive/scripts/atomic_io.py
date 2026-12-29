"""原子提交与严格清单打包工具。

导出/重命名/打包流程统一遵循：
  1. 全部产物先写入独立的 staging 目录（绝不清空现有交付目录）；
  2. 对 staging 中每个文件做完整性校验（存在 / PIL 可读 / MD5 / ZIP CRC）；
  3. 将旧目录同卷 rename 到备份目录，再把 staging rename 到目标位置；
  4. 任一步失败立即回滚，旧交付目录保持原样。

因此即使源文件缺失、ffmpeg 校验失败、映射为空或中途抛异常，
已有归档也不会被永久删除或进入半成品状态。
"""
import hashlib
import json
import os
import shutil
import time
import zipfile


def md5_of(path):
    h = hashlib.md5()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def copy_verified(src, dst, expected_md5=None):
    """复制并可选校验 MD5；失败时删除半成品 dst。"""
    os.makedirs(os.path.dirname(os.path.abspath(dst)), exist_ok=True)
    h = hashlib.md5()
    with open(src, 'rb') as fin, open(dst, 'wb') as fout:
        for chunk in iter(lambda: fin.read(1024 * 1024), b''):
            h.update(chunk)
            fout.write(chunk)
    got = h.hexdigest()
    if expected_md5 and got != expected_md5:
        if os.path.exists(dst):
            os.remove(dst)
        raise RuntimeError(f'复制校验失败 MD5 不一致：{src} -> {dst}')
    return got


def atomic_write_bytes(path, data):
    path = os.path.abspath(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + f'.tmp_{os.getpid()}'
    try:
        with open(tmp, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def atomic_write_json(path, obj):
    payload = json.dumps(obj, ensure_ascii=False, indent=1).encode('utf-8')
    atomic_write_bytes(path, payload)


def staging_dir(parent, prefix):
    """在 parent 下创建唯一 staging 目录（与 parent 同卷，保证 os.rename 可用）。"""
    parent = os.path.abspath(parent)
    os.makedirs(parent, exist_ok=True)
    name = f'.{prefix}_staging_{os.getpid()}_{int(time.time() * 1000)}'
    p = os.path.join(parent, name)
    os.makedirs(p)
    return p


def backup_path(parent, prefix):
    parent = os.path.abspath(parent)
    base = f'.{prefix}_backup_{time.strftime("%Y%m%d_%H%M%S")}'
    p = os.path.join(parent, base)
    i = 1
    while os.path.exists(p):
        p = os.path.join(parent, f'{base}_{i}')
        i += 1
    return p


def atomic_replace_dir(target_dir, staging_dir_path, backup_dir_path=None):
    """用 staging 目录原子替换 target_dir，旧目录同卷 rename 到 backup_dir_path。

    成功返回备份目录路径；失败回滚并保留原有 target_dir。
    注意：不使用 shutil.rmtree 删除旧目录，备份由用户确认后再自行清理。
    """
    target_dir = os.path.abspath(target_dir)
    staging_dir_path = os.path.abspath(staging_dir_path)
    parent = os.path.dirname(target_dir)
    backup_dir_path = os.path.abspath(backup_dir_path) if backup_dir_path else backup_path(parent, os.path.basename(target_dir))
    if os.path.abspath(backup_dir_path) == target_dir or os.path.abspath(backup_dir_path) == staging_dir_path:
        raise ValueError('备份目录不能等于目标或 staging 目录')
    os.makedirs(os.path.dirname(backup_dir_path), exist_ok=True)
    if os.path.exists(backup_dir_path):
        raise FileExistsError(f'备份目录已存在：{backup_dir_path}')
    moved_old = False
    try:
        if os.path.exists(target_dir):
            os.rename(target_dir, backup_dir_path)
            moved_old = True
        os.rename(staging_dir_path, target_dir)
        return backup_dir_path
    except Exception:
        if moved_old and os.path.exists(backup_dir_path) and not os.path.exists(target_dir):
            os.rename(backup_dir_path, target_dir)
        raise


def commit_replacements(items, backup_parent):
    """事务性提交多个目录/文件替换；任一步失败都按逆序恢复，旧归档零半成品。

    items: [('dir'|'file', target_path, staged_path), ...]
      - 'dir' : 旧目录 rename 到备份目录，staging rename 到目标位置；
      - 'file': 旧文件 copy2 到备份文件，staged os.replace 到目标位置。
    备份统一放在 backup_parent/.txn_backup_* 下，不删除旧文件，供用户核对后自行清理。
    成功返回备份根目录；失败原地回滚并抛出原始异常。
    """
    backup_parent = os.path.abspath(backup_parent)
    os.makedirs(backup_parent, exist_ok=True)
    backup_root = backup_path(backup_parent, 'txn')
    os.makedirs(backup_root)
    applied = []
    try:
        for idx, (kind, target, staged) in enumerate(items):
            target = os.path.abspath(target)
            staged = os.path.abspath(staged)
            if not os.path.exists(staged):
                raise FileNotFoundError(f'事务提交失败，staging 不存在：{staged}')
            backup = os.path.join(backup_root, f'{idx:02d}_{os.path.basename(target)}')
            if os.path.exists(backup):
                raise FileExistsError(f'备份路径已存在：{backup}')
            had_old = os.path.exists(target)
            if kind == 'dir':
                if had_old:
                    os.rename(target, backup)
                os.rename(staged, target)
            elif kind == 'file':
                if had_old:
                    shutil.copy2(target, backup)
                os.replace(staged, target)
            else:
                raise ValueError(f'未知事务项类型：{kind}')
            applied.append((kind, target, staged, backup, had_old))
        return backup_root
    except Exception:
        rollback_errors = []
        for kind, target, staged, backup, had_old in reversed(applied):
            try:
                if kind == 'dir':
                    if os.path.exists(target):
                        os.rename(target, staged)
                    if had_old and os.path.exists(backup):
                        os.rename(backup, target)
                else:
                    if os.path.exists(target):
                        os.replace(target, staged)
                    if had_old and os.path.exists(backup):
                        shutil.copy2(backup, target)
                    elif not had_old and os.path.exists(target):
                        os.remove(target)
            except Exception as rb_exc:
                rollback_errors.append(f'{target}: {rb_exc}')
        if rollback_errors:
            raise RuntimeError('事务回滚出现错误：' + '; '.join(rollback_errors))
        raise


def pack_zip_from_manifest(zip_path, entries, compression=zipfile.ZIP_DEFLATED, compresslevel=4):
    """严格按清单 [(abs_path, arcname), ...] 写 ZIP 并做 CRC 校验，最后原子替换 zip_path。

    绝不使用 os.listdir() 打包整个目录，避免历史残留或无关文件混入交付包。
    """
    zip_path = os.path.abspath(zip_path)
    tmp = zip_path + f'.tmp_{os.getpid()}'
    seen = set()
    try:
        with zipfile.ZipFile(tmp, 'w', compression=compression, compresslevel=compresslevel) as z:
            for abs_path, arcname in entries:
                if not os.path.isfile(abs_path):
                    raise FileNotFoundError(f'清单项不存在：{abs_path}')
                arc = arcname.replace('\\', '/')
                if arc in seen:
                    raise ValueError(f'ZIP 内重名条目：{arc}')
                seen.add(arc)
                z.write(abs_path, arcname=arc)
        with zipfile.ZipFile(tmp) as z:
            bad = z.testzip()
            if bad is not None:
                raise RuntimeError(f'ZIP CRC 校验失败：{bad}')
        os.replace(tmp, zip_path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return zip_path
