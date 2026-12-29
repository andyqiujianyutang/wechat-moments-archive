"""第二阶段：基于 feed_index.py 全局索引的稳健逐帖详情采集（防漏帖、防误点、可断点补抓）。
核心机制（均为 200% DPI 实战中验证 22/22 准确的经验）：
1. measure_cur_pos：把实时列表画面与第一阶段已保存的所有全列表截图做反向模板比对，测出**绝对滚动偏移**（自测 SAD≈0、误差 0px），
   不用死算 cur_pos += ticks*步长 的累积位移（死算在返回列表位置微调时会累积漂移导致定位失败）。
2. 目标身份用**未截尾全图 SAD < 5.0** 核验（禁止用截尾 SAD 判帖身份：列表右侧约 70% 白底会让不同帖截尾 SAD 仅 6.5 而误点成别的帖）。
3. 滚轮单格像素步长在线自适应估计（如 200% 屏实测 1 格≈74 物理像素），位置容差必须大于单格步长的一半，否则会在目标两侧来回振荡。
4. 详情抓图用 win_ui.grab_logical_client_region 按逻辑尺寸 LANCZOS 降采样，恢复 100% 版面比例供 extract_details.py 稳定解析。
5. details_log.jsonl 始终按 id 去重写回（已有 ok 记录的 id 不保留 ok=False 占位），彻底避免补抓后同 id 出现成功+失败两条记录。

用法：
  python collect_details_v2.py --calib calib.json --index feed_index/feed_index.json --out capture_work [--ids 4,9] [--retry-failed]

calib.json 坐标为**物理客户区像素**（make_calib_overlay 标准坐标系，含 hwnd/feed_box/detail_box/back_point/scroll_point）。

安全策略：目标身份校验严格使用 FULL_SAD_MAX = 5.0；若 DPI/缩放导致超限，
应重新校准坐标而不是放宽阈值，避免串帖与错误归档。
"""
import argparse
import ctypes
import json
import os
import shutil
import time
import numpy as np
from PIL import Image, ImageGrab

import win_ui
import capture_moments as cm

FULL_SAD_MAX = 5.0  # 未截尾全图 SAD 严格阈值，与 SKILL.md 一致；超限须重校准而非放宽


def full_sad(a, b):
    return float(np.abs(a.astype(np.float32) - b.astype(np.float32)).mean())


def trimmed_sad(a, b, keep=0.85):
    d = np.abs(a - b).ravel()
    n = max(1, int(len(d) * keep))
    part = np.partition(d, n - 1)[:n]
    return float(part.mean())


class DetailCollector:
    def __init__(self, calib_path, index_path, out_dir):
        self.cal = json.load(open(calib_path, encoding='utf-8'))
        self.idx = json.load(open(index_path, encoding='utf-8'))
        self.out_dir = out_dir
        os.makedirs(os.path.join(out_dir, 'detail_parts'), exist_ok=True)
        self.hwnd = int(self.cal['hwnd'])
        self.scale = float(self.idx.get('scale') or win_ui.detect_logical_scale(self.hwnd))

        self.feed_p = list(self.idx['feed_p'])  # 物理客户区坐标
        self.fpx0, self.fpy0, self.fpx1, self.fpy1 = self.feed_p
        self.fw, self.fh = self.fpx1 - self.fpx0, self.fpy1 - self.fpy0

        # 供 capture_moments 的物理坐标 calib（cm.ensure_feed 内部直接用 win_ui 物理 grab/scroll）
        self.cal_phys = {
            'hwnd': self.hwnd,
            'feed_box': self.feed_p,
            'back_point': list(self.cal['back_point']),
            'scroll_point': list(self.cal['scroll_point']),
        }
        self.detail_box_log = [v / self.scale for v in self.cal['detail_box']]
        self.detail_w_log = self.detail_box_log[2] - self.detail_box_log[0]

        self.index_dir = os.path.dirname(os.path.abspath(index_path))
        self.positions = self.idx['positions']
        self.screen_grays = [
            np.asarray(Image.open(os.path.join(self.index_dir, f'screens/screen_{i:03d}.png')).convert('L'), dtype=np.float32)
            for i in range(len(self.positions))
        ]
        self.px_per_tick = 37.0 * self.scale  # 初值（200% 屏实测约 74 物理像素/格），运行中按实测位移在线修正
        self.log_path = os.path.join(out_dir, 'details_log.jsonl')
        self.records = {}
        if os.path.exists(self.log_path):
            for line in open(self.log_path, encoding='utf-8'):
                if line.strip():
                    r = json.loads(line)
                    self.merge_record(r)

    def merge_record(self, r):
        pid = r['id']
        prev = self.records.get(pid)
        if prev is None:
            self.records[pid] = r
        elif r.get('ok') and not prev.get('ok'):
            self.records[pid] = r
        elif r.get('ok') and prev.get('ok'):
            self.records[pid] = r
        elif not r.get('ok') and not prev.get('ok'):
            self.records[pid] = r  # 同为失败保留最新
        # 已有 ok 时不被后续失败覆盖

    def save_log(self):
        # 按 id 去重单行写出（失败的 id 若没有 ok 记录则保留 ok=False 供 extract_details 报告）
        ordered = [self.records[k] for k in sorted(self.records)]
        tmp_path = self.log_path + '.tmp'
        with open(tmp_path, 'w', encoding='utf-8') as f:
            for r in ordered:
                f.write(json.dumps(r, ensure_ascii=False) + '\n')
        os.replace(tmp_path, self.log_path)

    def neutral_mouse(self):
        sx, sy = win_ui.client_to_screen(self.hwnd, max(40, self.fpx0 // 3), min(self.fpy1 - self.fpy0, 1600))
        ctypes.windll.user32.SetCursorPos(int(sx), int(sy))

    def press_esc(self):
        win_ui.guard_input(expected_hwnd=self.hwnd)
        u = win_ui.user32
        u.keybd_event(0x1B, 0, 0, 0)
        time.sleep(0.08)
        u.keybd_event(0x1B, 0, 2, 0)

    def grab_live_feed(self):
        # 注意 self.fpx0/fpy0 是客户区相对物理坐标，必须经 ClientToScreen 转成屏幕全局物理坐标再抓屏
        sx0, sy0 = win_ui.client_to_screen(self.hwnd, self.fpx0, self.fpy0)
        sx1, sy1 = win_ui.client_to_screen(self.hwnd, self.fpx1, self.fpy1)
        im = ImageGrab.grab(bbox=(int(sx0), int(sy0), int(sx1), int(sy1))).convert('RGB')
        return np.asarray(im.convert('L'), dtype=np.float32), im

    def measure_cur_pos(self, g_live):
        bh = max(80, int(round(130 * self.scale)))
        y_start = int(round(20 * self.scale))
        band = g_live[y_start:y_start + bh, ::2]
        best = (1e9, None)
        for k, G in enumerate(self.screen_grays):
            Hs = G.shape[0]
            if bh >= Hs:
                continue
            for cy in range(0, Hs - bh + 1, 4):
                s = trimmed_sad(band[::2], G[cy:cy + bh:2, ::2])
                if s < best[0]:
                    best = (s, (k, cy))
        if best[1] is None:
            return None, 999.0
        k, cy0 = best[1]
        Hs = self.screen_grays[k].shape[0]
        bc, bs = cy0, 1e9
        for cy in range(max(0, cy0 - 4), min(Hs - bh, cy0 + 4) + 1):
            s = trimmed_sad(band, self.screen_grays[k][cy:cy + bh, ::2])
            if s < bs:
                bs, bc = s, cy
        pos = self.positions[k] + bc - y_start
        return pos, bs

    def locate_post(self, p, max_tries=25):
        ref_path = os.path.join(self.index_dir, p['ref_img'])
        ref_rgb = np.asarray(Image.open(ref_path).convert('RGB'), dtype=np.int16)
        th = ref_rgb.shape[0]
        target_cy = max(20, int(round(60 * self.scale)))
        target_pos = max(0, p['doc_y0'] - target_cy)
        # 位置容差必须大于单格滚轮步长的一半（200% 屏 1 格≈74px，半步长≈37px），容差内不再滚轮防振荡
        pos_tol = max(40, int(round(30 * self.scale)))
        search_pad = max(pos_tol, int(round(25 * self.scale)))

        prev_cur = None
        last_ticks = 0
        for _attempt in range(max_tries):
            self.neutral_mouse()
            time.sleep(0.25)
            g_live, im_live = self.grab_live_feed()
            cur_pos, psad = self.measure_cur_pos(g_live)
            # 在线自适应滚轮单格像素步长（上次非零滚动且实测位移明显时平滑修正）
            if last_ticks and prev_cur is not None and cur_pos is not None:
                moved = abs(cur_pos - prev_cur)
                if moved > 20 and not (abs(cur_pos - (target_pos)) < 5):
                    est = moved / abs(last_ticks)
                    if 25 * self.scale <= est <= 90 * self.scale:
                        self.px_per_tick = 0.65 * self.px_per_tick + 0.35 * est
            # 无论是否在位置容差内，只要当前视口在预测位置附近找到未截尾 SAD<5 的同一模板即可采（含列表底部不可再滚场景）
            live_rgb = np.asarray(im_live, dtype=np.int16)
            expected_cy = int(round(p['doc_y0'] - cur_pos)) if cur_pos is not None else target_cy
            stalled = (prev_cur is not None and cur_pos is not None and abs(cur_pos - prev_cur) < 3)
            if stalled:
                lo, hi = 10, max(11, self.fh - th - 10)
            else:
                lo = max(5, expected_cy - search_pad)
                hi = min(self.fh - th - 5, expected_cy + search_pad)
            best_sad, best_cy = 1e9, 0
            if lo <= hi and hi - lo > 0:
                for cy in range(int(lo), int(hi) + 1):
                    s = full_sad(live_rgb[cy:cy + th, :], ref_rgb)
                    if s < best_sad:
                        best_sad, best_cy = s, cy
            if best_sad < FULL_SAD_MAX:
                # 确认点击逻辑 y 落在屏幕可视区内
                cy_log = int(round((self.fpy0 + best_cy + th // 2) / self.scale))
                if cy_log < (self.fpy1 / self.scale) - 12:
                    return best_cy, th, True

            if cur_pos is None:
                cur_pos = p['doc_y0'] - target_cy if prev_cur is None else prev_cur
            prev_cur = cur_pos
            dy = target_pos - cur_pos
            if abs(dy) <= pos_tol:
                ticks = 0
            else:
                ticks = int(round(dy / max(20.0, self.px_per_tick)))
                ticks = int(max(-10, min(10, ticks)))
                if ticks == 0:
                    ticks = 1 if dy > 0 else -1
            last_ticks = ticks
            if ticks:
                win_ui.scroll_logical_client(self.hwnd, self.cal['scroll_point'][0] / self.scale,
                                             self.cal['scroll_point'][1] / self.scale, ticks, self.scale)
                time.sleep(1.1)
            else:
                time.sleep(0.8)
        return None, th, False

    def capture_detail_full(self, pid):
        parts_dir = os.path.join(self.out_dir, 'detail_parts')
        im = win_ui.grab_logical_client_region(self.hwnd, self.detail_box_log, self.scale)
        p1 = os.path.join(parts_dir, f'post_{pid:04d}_a.png')
        im.save(p1, dpi=(96, 96))
        parts = [p1]
        prev_arr = np.asarray(im, dtype=np.int16)
        H = im.height
        sub = prev_arr[:, 40:max(50, prev_arr.shape[1] - 60)]
        rows = np.where((sub.min(axis=2) < 235).sum(axis=1) >= 5)[0]
        bmax = int(rows.max()) if len(rows) else 0
        if bmax >= H - 35:
            # 在正文内容列内滚动（而非偏右空白的几何中心）
            sx_log = self.detail_box_log[0] + int(self.detail_w_log * 0.21)
            sy_log = (self.detail_box_log[1] + self.detail_box_log[3]) / 2
            for k in range(1, 10):
                win_ui.scroll_logical_client(self.hwnd, sx_log, sy_log, 10, self.scale)
                time.sleep(0.85)
                imN = win_ui.grab_logical_client_region(self.hwnd, self.detail_box_log, self.scale)
                arrN = np.asarray(imN, dtype=np.int16)
                if cm.view_diff(arrN, prev_arr) < 1.0:
                    break
                pn = os.path.join(parts_dir, f'post_{pid:04d}_p{k + 1}.png')
                imN.save(pn, dpi=(96, 96))
                parts.append(pn)
                prev_arr = arrN
                subN = arrN[:, 40:max(50, arrN.shape[1] - 60)]
                rowsN = np.where((subN.min(axis=2) < 235).sum(axis=1) >= 5)[0]
                bmaxN = int(rowsN.max()) if len(rowsN) else 0
                if bmaxN < H - 35:
                    break
        return parts

    def run(self, only_ids=None, retry_failed=False):
        win_ui.bring_front(self.hwnd)
        time.sleep(0.4)
        assert cm.ensure_feed(self.hwnd, self.cal_phys), '起始不在朋友圈列表'

        targets = [p for p in self.idx['posts'] if only_ids is None or p['index'] in only_ids]
        for p in targets:
            pid = p['index']
            existing = self.records.get(pid)
            # 未指定 --ids 时默认断点跳过已完成 ok 项；显式 --ids 表示指定补抓/重采这些 id
            if only_ids is None and existing and existing.get('ok'):
                continue

            if not cm.ensure_feed(self.hwnd, self.cal_phys):
                self.merge_record({'id': pid, 'ok': False, 'reason': 'not_on_feed_start'})
                self.save_log()
                break

            cy, th, found = self.locate_post(p)
            if not found:
                print(f'#{pid} 定位未通过未截尾 SAD<5 校验，跳过（可稍后 --ids {pid} --retry-failed 补抓）', flush=True)
                self.merge_record({'id': pid, 'ok': False, 'reason': 'locate_failed'})
                self.save_log()
                continue

            ok = False
            for click_try in range(2):
                if click_try == 0:
                    cx_log = self.feed_p[0] / self.scale + min(50, int((self.feed_p[2] - self.feed_p[0]) / self.scale * 0.16))
                    cy_log = int(round((self.fpy0 + cy + th // 2) / self.scale))
                else:
                    cx_log = self.feed_p[0] / self.scale + min(185, int((self.feed_p[2] - self.feed_p[0]) / self.scale * 0.37))
                    cy_log = int(round((self.fpy0 + cy + 12 * self.scale) / self.scale))
                win_ui.click_logical_client(self.hwnd, cx_log, cy_log, self.scale)
                time.sleep(1.2)
                if cm.is_detail_view(self.hwnd, self.cal_phys):
                    parts = self.capture_detail_full(pid)
                    bp_log = (self.cal['back_point'][0] / self.scale, self.cal['back_point'][1] / self.scale)
                    win_ui.click_logical_client(self.hwnd, bp_log[0], bp_log[1], self.scale)
                    time.sleep(0.9)
                    for _ in range(3):
                        if not cm.is_detail_view(self.hwnd, self.cal_phys):
                            break
                        win_ui.click_logical_client(self.hwnd, bp_log[0], bp_log[1], self.scale)
                        time.sleep(0.8)
                    back_ok = not cm.is_detail_view(self.hwnd, self.cal_phys)
                    self.merge_record({'id': pid, 'parts': parts, 'back_ok': back_ok, 'scr': p['scr'], 'ok': True})
                    self.save_log()
                    self.neutral_mouse()
                    ok = True
                    print(f'#{pid} 详情采集成功（{len(parts)} 分片，back_ok={back_ok}）', flush=True)
                    break
                else:
                    self.press_esc()
                    time.sleep(0.5)
                    cm.ensure_feed(self.hwnd, self.cal_phys)
                    cy2, th2, f2 = self.locate_post(p, max_tries=10)
                    if f2:
                        cy, th = cy2, th2
            if not ok:
                self.press_esc()
                cm.ensure_feed(self.hwnd, self.cal_phys)
                self.merge_record({'id': pid, 'ok': False, 'reason': 'click_detail_failed'})
                self.save_log()
                print(f'#{pid} 点击未能进入详情页', flush=True)

        # 同步 feed_screens 供 build_posts 复制（可选参考，不强制）
        feed_out = os.path.join(self.out_dir, 'feed_screens')
        os.makedirs(feed_out, exist_ok=True)
        src_screens = os.path.join(self.index_dir, 'screens')
        if os.path.isdir(src_screens):
            for fn in os.listdir(src_screens):
                if fn.endswith('.png') and not os.path.exists(os.path.join(feed_out, fn)):
                    shutil.copy2(os.path.join(src_screens, fn), os.path.join(feed_out, fn))
        ok_n = sum(1 for r in self.records.values() if r.get('ok'))
        print(f'采集结束：records 成功 {ok_n} / 日志记录 {len(self.records)}，日志 {self.log_path}', flush=True)


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--calib', required=True)
    ap.add_argument('--index', default='feed_index/feed_index.json')
    ap.add_argument('--out', default='capture_work')
    ap.add_argument('--ids', default=None, help='只采指定 index（逗号分隔，如 4,9,14）；默认采全部未完成 id')
    ap.add_argument('--retry-failed', action='store_true', help='保留参数兼容；未指定 --ids 时默认本就跳过 ok 项只补失败项')
    args = ap.parse_args()
    only = set(int(x) for x in args.ids.split(',') if x.strip()) if args.ids else None
    c = DetailCollector(args.calib, args.index, args.out)
    c.run(only_ids=only, retry_failed=args.retry_failed)
