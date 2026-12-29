"""Windows.Media.Ocr 中文 OCR 封装（常驻管道版 + 批量单次版）。
仅依赖标准库，要求 Windows 10/11 已安装中文(简体) OCR 语言包。
"""
import json
import os
import subprocess

NO_WINDOW = 0x08000000
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))


class OCRServer:
    """常驻 PowerShell OCR 进程：首次启动约 1-2 秒，之后每张图约 0.1-0.3 秒。"""

    def __init__(self):
        ps1 = os.path.join(SCRIPT_DIR, 'ocr_server.ps1')
        self.p = subprocess.Popen(
            ['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', ps1],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            text=True, encoding='utf-8', creationflags=NO_WINDOW,
        )

    def ocr(self, path):
        self.p.stdin.write(os.path.abspath(path) + '\n')
        self.p.stdin.flush()
        while True:
            line = self.p.stdout.readline()
            if not line:
                raise RuntimeError('OCR server 进程意外退出')
            line = line.strip()
            if line.startswith('{'):
                d = json.loads(line)
                ls = d.get('lines') or []
                if isinstance(ls, dict):
                    ls = [ls]
                d['lines'] = ls
                return d

    def close(self):
        try:
            self.p.stdin.write('QUIT\n')
            self.p.stdin.flush()
            self.p.wait(timeout=5)
        except Exception:
            try:
                self.p.kill()
            except Exception:
                pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def ocr_files(paths, batch_size=20):
    """批量 OCR（适合几十张以内或分批调用；超大量图片建议用 OCRServer）。"""
    ps1 = os.path.join(SCRIPT_DIR, 'ocr_batch.ps1')
    out_all = []
    paths = [os.path.abspath(p) for p in paths]
    for i in range(0, len(paths), batch_size):
        batch = paths[i:i + batch_size]
        cmd = ['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass',
               '-WindowStyle', 'Hidden', '-File', ps1, ','.join(batch)]
        out = subprocess.check_output(cmd, creationflags=NO_WINDOW, text=True, encoding='utf-8')
        for line in out.strip().splitlines():
            line = line.strip()
            if line.startswith('{'):
                d = json.loads(line)
                ls = d.get('lines') or []
                if isinstance(ls, dict):
                    ls = [ls]
                d['lines'] = ls
                out_all.append(d)
    return out_all


if __name__ == '__main__':
    import argparse
    ap = argparse.ArgumentParser(description='Windows.Media.Ocr 中文 OCR（批量单次版）')
    ap.add_argument('paths', nargs='*', help='待 OCR 的图片路径')
    args = ap.parse_args()
    if not args.paths:
        ap.print_help()
        raise SystemExit(2)
    print(json.dumps(ocr_files(args.paths), ensure_ascii=False, indent=1))
