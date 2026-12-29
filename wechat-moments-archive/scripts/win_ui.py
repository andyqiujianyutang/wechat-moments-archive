"""Windows 界面操作与离屏截图工具（针对微信 4.x 的 WeChatAppEx 窗口）。
锁屏策略（默认 fail-closed）：检测到锁屏/安全桌面或前台窗口变化时立即停止输入并抛错，
避免误点。仅当显式设置高风险开关 `WECHAT_ARCHIVE_ALLOW_LOCKED_INPUT=1` 时才继续尝试输入。
"""
import ctypes
import ctypes.wintypes as wt
import os
import time
from PIL import Image, ImageDraw

# 必须在首次 GetWindowRect / ClientToScreen / ImageGrab 前设为 PerMonitorV2。
# 旧版 SetProcessDpiAwareness(2)（V1）在 4K 200% 副屏/混合 DPI 下仍可能返回虚拟化窗口矩形，
# 导致与物理抓屏 ImageGrab 相差上千像素。SetProcessDpiAwarenessContext(-4) 为 PerMonitorV2。
try:
    ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
except Exception:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
NO_WINDOW = 0x08000000
# 64 位下必须显式声明返回类型，否则句柄被 c_int 截断导致 OpenInputDesktop 误判为“成功”
user32.GetForegroundWindow.restype = wt.HWND
user32.OpenInputDesktop.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
user32.OpenInputDesktop.restype = wt.HANDLE
user32.GetUserObjectInformationW.argtypes = [wt.HANDLE, ctypes.c_int, wt.LPVOID, wt.DWORD, ctypes.POINTER(wt.DWORD)]
user32.GetUserObjectInformationW.restype = wt.BOOL


def _close_desktop(hdesk):
    close = getattr(user32, 'CloseDesktop', None)
    if close:
        close.argtypes = [wt.HANDLE]
        close.restype = wt.BOOL
        close(hdesk)
    else:
        kernel32.CloseHandle(hdesk)


def find_wechat_windows(min_w=400, min_h=300):
    """列出 Weixin.exe / WeChatAppEx.exe 的可见顶层窗口，返回句柄、PID、标题、矩形等信息。"""
    result = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)
    def enum_cb(hwnd, lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = wt.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        hproc = kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
        exe_name = ''
        if hproc:
            buf = ctypes.create_unicode_buffer(512)
            size = wt.DWORD(512)
            if kernel32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(size)):
                exe_name = buf.value
            kernel32.CloseHandle(hproc)
        low = exe_name.lower()
        if low.endswith('weixin.exe') or low.endswith('wechatappex.exe'):
            tbuf = ctypes.create_unicode_buffer(256)
            cbuf = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(hwnd, tbuf, 256)
            user32.GetClassNameW(hwnd, cbuf, 256)
            rc = wt.RECT()
            u = wt.POINT(0, 0)
            user32.GetWindowRect(hwnd, ctypes.byref(rc))
            pt = wt.POINT(0, 0)
            user32.ClientToScreen(hwnd, ctypes.byref(pt))
            w, h = rc.right - rc.left, rc.bottom - rc.top
            if w >= min_w and h >= min_h:
                result.append({
                    'hwnd': int(hwnd), 'pid': int(pid.value),
                    'exe': os.path.basename(exe_name), 'title': tbuf.value,
                    'class': cbuf.value, 'rect': [rc.left, rc.top, rc.right, rc.bottom],
                    'client_origin_screen': [pt.x, pt.y],
                    'client_size': [0, 0],
                })
        return True

    user32.EnumWindows(enum_cb, 0)
    # 修正 client_size 为真实客户区宽高
    for r in result:
        cr = wt.RECT()
        user32.GetClientRect(r['hwnd'], ctypes.byref(cr))
        r['client_size'] = [cr.right - cr.left, cr.bottom - cr.top]
    return result


def is_input_locked():
    """返回 (locked_or_blocked, reason)。检测锁屏界面、安全桌面或无法截图状态。"""
    fg = user32.GetForegroundWindow()
    if fg:
        tbuf = ctypes.create_unicode_buffer(256)
        cbuf = ctypes.create_unicode_buffer(256)
        user32.GetWindowTextW(fg, tbuf, 256)
        user32.GetClassNameW(fg, cbuf, 256)
        title, cls = tbuf.value, cbuf.value
        if '锁屏' in title or 'LockApp' in cls or (cls == 'Windows.UI.Core.CoreWindow' and title in ('', 'Windows 默认锁屏界面')):
            # 普通桌面应用也可能是 CoreWindow 空标题，所以进一步看进程名
            pid = wt.DWORD(0)
            user32.GetWindowThreadProcessId(fg, ctypes.byref(pid))
            hproc = kernel32.OpenProcess(0x1000, False, pid.value)
            pname = ''
            if hproc:
                buf = ctypes.create_unicode_buffer(512)
                size = wt.DWORD(512)
                if kernel32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(size)):
                    pname = buf.value.lower()
                kernel32.CloseHandle(hproc)
            if 'lockapp.exe' in pname or '锁屏' in title:
                return True, f'前台为锁屏界面 ({title})'
        if '锁屏' in title:
            return True, f'前台窗口标题含锁屏 ({title})'
    hdesk = user32.OpenInputDesktop(0, False, 0x0100)
    if not hdesk:
        return True, 'OpenInputDesktop 失败：输入桌面状态未知（fail-closed）'
    try:
        # GetUserObjectInformationW 获取桌面名（UOI_NAME = 2）
        buf = ctypes.create_unicode_buffer(256)
        need = wt.DWORD(0)
        ok = user32.GetUserObjectInformationW(hdesk, 2, buf, 256, ctypes.byref(need))
        if not ok:
            return True, 'GetUserObjectInformationW 失败：输入桌面状态未知（fail-closed）'
        if buf.value.lower() != 'default':
            return True, f'当前输入桌面为 {buf.value}（非 default，可能是锁屏安全桌面）'
    finally:
        _close_desktop(hdesk)
    return False, '输入桌面可访问'


def guard_input(expected_hwnd=None, require_target_foreground=True):
    """默认 fail-closed：每次输入前核验桌面状态、前台句柄非空且与目标前台窗口一致。

    `expected_hwnd` 为发送输入的目标窗口句柄；未传入且 `require_target_foreground=True`
    时无法确认目标前台一致性，默认停止。`require_target_foreground=False` 仅用于
    `bring_front` 置前前的桌面检查，置前后仍必须以目标句柄再次调用本函数。
    高风险例外：仅当显式设置 WECHAT_ARCHIVE_ALLOW_LOCKED_INPUT=1 才继续并记录警告。
    """
    allow_risky = os.environ.get('WECHAT_ARCHIVE_ALLOW_LOCKED_INPUT') == '1'
    locked, reason = is_input_locked()
    fg = user32.GetForegroundWindow()
    if not fg:
        fg_blocked = True
        reason += '；前台窗口句柄为空（输入目标状态未知）'
    elif expected_hwnd is not None and int(fg) != int(expected_hwnd):
        fg_blocked = True
        reason += f'；前台窗口已变化（fg={fg}, expected={expected_hwnd}）'
    elif require_target_foreground and expected_hwnd is None:
        fg_blocked = True
        reason += '；未指定目标窗口，无法核验前台一致性'
    else:
        fg_blocked = False
    blocked = locked or fg_blocked
    if blocked and not allow_risky:
        raise RuntimeError(f'[win_ui] 安全停止：{reason}。请解锁并恢复目标窗口后重试；'
                           '仅在明确承担误点风险时设置 WECHAT_ARCHIVE_ALLOW_LOCKED_INPUT=1')
    if blocked:
        print(f'[win_ui] 高风险模式：检测到 {reason}，继续尝试界面输入', flush=True)
    return locked, reason


def print_window_capture(hwnd):
    """用 PrintWindow(hwnd, ..., 2) 离屏抓取窗口画面；显示器休眠或窗口被遮挡时通常仍可用。"""
    rc = wt.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rc))
    w, h = rc.right - rc.left, rc.bottom - rc.top
    gdi32 = ctypes.windll.gdi32
    hdc_s = user32.GetDC(0)
    hdc_m = gdi32.CreateCompatibleDC(hdc_s)
    hbmp = gdi32.CreateCompatibleBitmap(hdc_s, w, h)
    gdi32.SelectObject(hdc_m, hbmp)
    ok = user32.PrintWindow(hwnd, hdc_m, 2)

    class BIH(ctypes.Structure):
        _fields_ = [('biSize', wt.DWORD), ('biWidth', wt.LONG), ('biHeight', wt.LONG),
                    ('biPlanes', wt.WORD), ('biBitCount', wt.WORD), ('biCompression', wt.DWORD),
                    ('biSizeImage', wt.DWORD), ('biXP', wt.LONG), ('biYP', wt.LONG),
                    ('biClrUsed', wt.DWORD), ('biClrImp', wt.DWORD)]
    bih = BIH(40, w, -h, 1, 32, 0, 0, 0, 0, 0, 0)
    arr = (ctypes.c_ubyte * (w * h * 4))()
    im = None
    if ok:
        gdi32.GetDIBits(hdc_m, hbmp, 0, h, arr, ctypes.byref(bih), 0)
        im = Image.frombuffer('RGBA', (w, h), arr, 'raw', 'BGRA', 0, 1).convert('RGB')
    gdi32.DeleteObject(hbmp)
    gdi32.DeleteDC(hdc_m)
    user32.ReleaseDC(0, hdc_s)
    return im


def client_to_screen(hwnd, cx, cy):
    pt = wt.POINT(int(cx), int(cy))
    user32.ClientToScreen(hwnd, ctypes.byref(pt))
    return pt.x, pt.y


def screen_to_client(hwnd, sx, sy):
    pt = wt.POINT(int(sx), int(sy))
    user32.ScreenToClient(hwnd, ctypes.byref(pt))
    return pt.x, pt.y


def grab_client_region(hwnd, box):
    """抓取窗口客户区内 box=[x0,y0,x1,y1]（客户区相对坐标）对应的屏幕物理像素区域。"""
    x0, y0 = client_to_screen(hwnd, box[0], box[1])
    x1, y1 = client_to_screen(hwnd, box[2], box[3])
    from PIL import ImageGrab
    return ImageGrab.grab(bbox=(x0, y0, x1, y1))


def bring_front(hwnd):
    guard_input(expected_hwnd=None, require_target_foreground=False)  # 置前前先核验输入桌面状态
    cur_tid = kernel32.GetCurrentThreadId()
    fg = user32.GetForegroundWindow()
    fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
    tgt_tid = user32.GetWindowThreadProcessId(hwnd, None)
    if fg_tid:
        user32.AttachThreadInput(cur_tid, fg_tid, True)
    user32.AttachThreadInput(cur_tid, tgt_tid, True)
    user32.ShowWindow(hwnd, 3)  # SW_MAXIMIZE（若需保持原尺寸可改 9 SW_RESTORE）
    user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 3 | 0x40)
    user32.SetForegroundWindow(hwnd)
    user32.BringWindowToTop(hwnd)
    user32.AttachThreadInput(cur_tid, tgt_tid, False)
    if fg_tid:
        user32.AttachThreadInput(cur_tid, fg_tid, False)
    time.sleep(0.3)
    guard_input(expected_hwnd=hwnd)  # 置前后确认前台确实是目标窗口


def click_client(hwnd, cx, cy):
    guard_input(expected_hwnd=hwnd)
    sx, sy = client_to_screen(hwnd, cx, cy)
    user32.SetCursorPos(int(sx), int(sy))
    time.sleep(0.08)
    user32.mouse_event(2, 0, 0, 0, 0)
    time.sleep(0.04)
    user32.mouse_event(4, 0, 0, 0, 0)


def scroll_client(hwnd, cx, cy, ticks):
    """ticks > 0 向下滚，< 0 向上滚（每次对应 1 格 -120/+120）。"""
    guard_input(expected_hwnd=hwnd)
    sx, sy = client_to_screen(hwnd, cx, cy)
    user32.SetCursorPos(int(sx), int(sy))
    delta = -120 if ticks > 0 else 120
    for _ in range(abs(int(ticks))):
        user32.mouse_event(0x0800, 0, 0, delta, 0)
        time.sleep(0.008)


def make_calib_overlay(hwnd, out_path, step=100):
    """生成标注客户区坐标的网格图，便于一次性校准 feed_box / detail_box / back_point / scroll_point。"""
    im = print_window_capture(hwnd)
    if im is None:
        raise RuntimeError('PrintWindow 抓取失败，请在显示器开启且未锁屏时重试')
    rc = wt.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rc))
    pt = wt.POINT(0, 0)
    user32.ClientToScreen(hwnd, ctypes.byref(pt))
    ox, oy = pt.x - rc.left, pt.y - rc.top  # 客户区(0,0)在 PrintWindow 位图中的像素位置
    d = ImageDraw.Draw(im)
    W, H = im.size
    for x in range(0, W, step):
        col = (255, 60, 60) if ((x - ox) // step) % 5 == 0 else (255, 170, 170)
        d.line([(x, 0), (x, H)], fill=col, width=1)
        lbl = str(x - ox)
        d.rectangle([x + 1, 2, x + 42, 16], fill=(255, 255, 200))
        d.text((x + 3, 3), lbl, fill=(180, 0, 0))
    for y in range(0, H, step):
        col = (60, 120, 255) if ((y - oy) // step) % 5 == 0 else (170, 200, 255)
        d.line([(0, y), (W, y)], fill=col, width=1)
        d.rectangle([1, y + 1, 42, y + 16], fill=(220, 240, 255))
        d.text((2, y + 3), str(y - oy), fill=(0, 60, 180))
    im.save(out_path)
    return out_path, im.size, [ox, oy]


def detect_logical_scale(hwnd):
    """返回显示器 DPI 缩放倍数（100% 为 1.0，200% 为 2.0）。"""
    try:
        return user32.GetDpiForWindow(hwnd) / 96.0
    except Exception:
        try:
            return user32.GetDpiForSystem() / 96.0
        except Exception:
            return 1.0


def grab_logical_client_region(hwnd, box, scale):
    """按物理像素抓取客户区 box（逻辑坐标）后 LANCZOS 降采样到逻辑尺寸。
    用于让 100% 像素尺寸设计的详情分段/OCR 阈值在 200% 屏上保持一致的版面像素比例。
    注意：列表切分不要用此函数（LANCZOS 会模糊 16px 物理帖间缝导致同日相邻帖合并），列表切分直接用原生物理像素。"""
    pbox = [int(round(v * scale)) for v in box]
    im = grab_client_region(hwnd, pbox)
    w = int(round(box[2] - box[0]))
    h = int(round(box[3] - box[1]))
    if im.size != (w, h):
        im = im.resize((w, h), Image.LANCZOS)
    return im


def click_logical_client(hwnd, cx, cy, scale):
    return click_client(hwnd, int(round(cx * scale)), int(round(cy * scale)))


def scroll_logical_client(hwnd, cx, cy, ticks, scale):
    return scroll_client(hwnd, int(round(cx * scale)), int(round(cy * scale)), ticks)


def find_windows_by_title(title, class_contains=None):
    """按可见顶层窗口标题（精确匹配）与可选类名子串查找句柄，返回 [hwnd,...]。用于定位“图片和视频”播放器。"""
    out = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)
    def cb(h, l):
        if user32.IsWindowVisible(h):
            tbuf = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(h, tbuf, 256)
            if tbuf.value == title:
                if class_contains:
                    cbuf = ctypes.create_unicode_buffer(128)
                    user32.GetClassNameW(h, cbuf, 128)
                    if class_contains not in cbuf.value:
                        return True
                out.append(int(h))
        return True

    user32.EnumWindows(cb, 0)
    return out


def close_top_window(hwnd):
    """向顶层窗口发送 WM_CLOSE 优雅关闭（不依赖固定屏幕坐标，不受横竖屏窗口宽度变化影响）。"""
    user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE


if __name__ == '__main__':
    import argparse
    import json
    import sys
    ap = argparse.ArgumentParser(description='Windows 界面操作与离屏截图工具（守护 fail-closed）')
    ap.add_argument('overlay', nargs='?', help='可选子命令：overlay')
    ap.add_argument('hwnd', nargs='?', type=int, help='overlay 目标窗口句柄')
    ap.add_argument('out_path', nargs='?', help='overlay 输出图片路径')
    args = ap.parse_args()
    if args.overlay == 'overlay':
        if args.hwnd is None or not args.out_path:
            ap.error('overlay 需要 hwnd 与 out_path')
        print(make_calib_overlay(args.hwnd, args.out_path))
    else:
        print('locked status:', is_input_locked())
        print(json.dumps(find_wechat_windows(), ensure_ascii=False, indent=1))
