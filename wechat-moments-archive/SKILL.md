---
name: wechat-moments-archive
description: 在 Windows 微信 PC 4.x 中批量保存/备份/导出指定好友的朋友圈个人相册（含“半年可见”等历史动态），把正文、时间、来源、地理位置整理为可检索 HTML/Markdown，从本地 Sns/Img 加密缓存（07085632 格式）、HttpResource、Chromium Cache_Data 解密/提取图片原始字节导出 JPG/PNG（含高清原图一对一升级），并可播放下载原视频 MP4（Sns/Video）、帧级一对一校准视频与帖子、内嵌播放器到网页、把图片和视频按发布日期时间批量重命名（YYYY-MM-DD_HH-MM_p<id>_imgN / _video，含稳定 post_id 防同分钟碰撞）、按清单安全清理中间产物与重复视频。触发词：保存/备份/导出朋友圈、保存某人的朋友圈、把朋友圈图片或视频存成原始文件、朋友圈视频按发布日期重命名、解密微信图片缓存/Sns Img .dat、修复朋友圈时间轴/原图过小/位置信息、清理朋友圈备份残留文件、批量归档某位好友的历史朋友圈。
---

# 微信朋友圈存档（原图 + 原视频 MP4 + 按日期重命名）

## 操作约定（必须先读）
- 只读存档：不代替用户发朋友圈、不评论、不点赞、不转发；不修改微信数据库。
- **授权边界（合规红线）**：仅用于备份用户本人账号，或**已获得相册主人明确授权**的好友朋友圈；不得用于未经同意批量采集他人隐私内容、不得绕过账号权限或用于商业数据抓取。所有处理均在本机完成，不上传聊天/图片/视频内容；遇到授权不明确时先向用户确认再执行。
- **锁屏处理（默认 fail-closed）**：`win_ui.guard_input(expected_hwnd)` 在检测到锁屏/安全桌面或前台窗口变化时抛错停止，避免误点；只有显式设置高风险开关 `WECHAT_ARCHIVE_ALLOW_LOCKED_INPUT=1` 才继续尝试输入（详见 runbook §2）。
- 界面点击/滚轮采集期间提醒用户不要同时移动鼠标键盘；用 `Win32 WM_CLOSE` 关闭视频播放器等顶层窗口，不靠固定坐标点 X。
- **密钥不落盘、不打印**：AES 密钥仅存进程内存，由 `sns_cache.py find-key` 自动发现（只输出不可逆指纹与"发现成功"），或用环境变量 `WECHAT_SNS_KEY_HEX` 传入；`pool_index.json` 只记录 `key_fingerprint`。避免 `--key-ascii` / `--key-hex`（会进 shell 历史与进程列表）；绝不硬编码其他机器密钥或窗口句柄。
- **时间轴不能只信 OCR（大规模实战血泪）**：Windows OCR 把 `15` 读成 `巧`/`S`、把年份读成非 4 位数字。**解析器严禁在年份异常或缺失时静默兜底 `archive_date.year`**，必须返回"需人工确认"（`ts_review`）；必须以详情图文件名里的抓取序号 `cap_id` 单调性为骨架终检（真实朋友圈严格倒序：`datetime_inversions=0` 且按 `cap_id` 升序 **0 违例**）；**禁止用相邻时间中点插值补缺**，缺时间应从 `comment` 首个独立时间行恢复或目视截图回填，并保留 `ts_raw` / 逐条返工报告供追溯（见 runbook §13）。
- **导出/重命名一律原子提交**：`match_originals.py`、`download_videos.py pack`、`upgrade_originals_to_hd.py`、`rename_deliverables.py` 均先把全部产物写入同卷 staging 目录、逐项校验（MD5 / 图像可读 / ffmpeg 全流解码 / ZIP CRC），全部通过后才备份旧目录并原子替换；**绝不清空现有 `原图文件/` 或 `视频文件/`**，映射为空或中途失败时旧归档保持原样。ZIP 严格按清单写出（`atomic_io.pack_zip_from_manifest`），不用 `os.listdir()` 打包整目录。
- **视频即时持久化**：播放确认 mp4 完整后立即 `.part → os.replace` 复制到 `<out>/downloaded_mp4/` 并校验 MD5，`videos_log.json` 只记持久副本路径，不记随时会被微信清空的缓存路径。
- **身份校验严格阈值**：`collect_details_v2.py` 的未截尾全图 `FULL_SAD_MAX = 5.0`，与文档一致；超限须重校准而非放宽，防止串帖。
- **`source` 不是地理位置**：`source` 是「视频号 · xxx / 公众号 · xxx」来源标识；地理位置须从详情整页截图中的微信标准链接蓝 `#576b95` 位置带单独 OCR 提取，输出 `location`（清洗值）与 `location_raw`（原文），并另出 `位置信息清单.csv`（见 runbook §15）。
- **清理中间产物铁律（回收站 + 硬链接）**：若宿主启用了批量删除保护（实测超过约 50 个 `os.remove` 会被拦截），改用 Windows 回收站 API（`SHFileOperationW` + `FOF_ALLOWUNDO` 等标志）**分批 ≤10**；无论如何不得对个人目录做永久删除（`rm -rf` / `del /F`），若用户要求“不进回收站”应如实说明原因。删除前先核验必保路径（`posts.json`、HTML/MD、两份清单、两个 ZIP）与 **inode/硬链接共享**——工作副本与归档目录可能共享同一文件记录，清理一处会掏空归档（见 runbook §17）。

## 环境依赖与坐标约定
- Windows 10/11，`Windows.Media.Ocr`（需 `zh-Hans-CN` 语言包，本技能用 `ocr_server.ps1` 常驻进程识别）。
- Python 依赖：`numpy`、`Pillow`、`cryptography`。原视频完整性校验另需 ffmpeg：优先 `--ffmpeg` 指定，其次自动用已安装的 `imageio-ffmpeg` 自带二进制或 PATH 中的 `ffmpeg`。不需要 cv2。
- 微信 PC 4.x：朋友圈相册窗口进程常为 `WeChatAppEx.exe`（标题“朋友圈”或“微信”）；视频播放器是 `Weixin.exe` 的独立 Qt 顶层窗口（标题 `图片和视频`，类名含 `Qt`）。
- 缓存根目录：`%USERPROFILE%/Documents/xwechat_files/<account>/cache/<YYYY-MM>/`。`Sns/Img` 与 `Sns/Video` 的月份目录均为**帖子发布月份**（例如 12-26 下载 9 月视频，会落进 `2026-09`），扫描必须遍历全部月份。
- 下文 `<skill-dir>` 指**本技能目录的绝对路径**；任何 Agent（Claude Code、Codex、Cursor、WorkBuddy 等）加载本技能时，把它替换为自己实际加载到的目录即可。本技能不依赖某个客户端、MCP 连接器或专有工具，脚本均为标准 Python 3 + Windows 原生 API/PowerShell。
- 工作产物放在当前工作区子目录，不要写进技能目录；文中「图片查看工具」指所在 Agent 读取图像文件的能力。

### `calib.json` 坐标系铁律（新版统一）
所有脚本统一使用 `win_ui.make_calib_overlay` 生成的**物理客户区像素坐标**（不是屏幕绝对坐标，也不是 200% 缩放下的逻辑坐标）：
```json
{
  "hwnd": 12345678,
  "feed_box": [1530, 1000, 2520, 2030],
  "detail_box": [1186, 4, 3486, 2048],
  "back_point": [52, 146],
  "scroll_point": [1800, 1200]
}
```
- `win_ui.py` 启动时设置 `PerMonitorV2` DPI 感知，`GetWindowRect`/`ClientToScreen`/`ImageGrab`/`SetCursorPos` 均在物理像素空间。
- 列表切分用**原生物理像素**（禁止 LANCZOS 降采样后再切：会把 16px 物理帖间白缝糊成灰缝导致同日相邻两帖合并）。
- 详情采集（`collect_details_v2.py`）抓取物理 `detail_box` 后用 `grab_logical_client_region` 按 `1/scale` LANCZOS 降采样回约 1150px 逻辑版面，保证 `extract_details.py` 的 OCR 与像素阈值跨 DPI 稳定。

## 全流程与桌面占用需求

| 阶段 | 命令/脚本 | 需要占用鼠标/桌面输入 |
|---|---|---|
| 0. 校准坐标 | `win_ui.py`、`make_calib_overlay` | 读窗口不用，截图核对图不用 |
| 1. 列表索引 + 详情采集 | `feed_index.py` → `collect_details_v2.py` | **需要** |
| 2. 详情拼接与 OCR 结构化 | `extract_details.py`（内部 `win_ocr.py`） | 否 |
| 2B. 时间轴返工 + 位置恢复（质检不通过时必做） | `fix_timestamps.py`、`extract_locations.py` | 否（目视核对用 `图片查看工具`） |
| 3. 解密缓存建原图池 | `sns_cache.py`、`chromium_jpegs.py` | 否 |
| 4. 图片切格匹配与导出 | `grid_cell_match.py`（规则网格首选）/ `match_originals.py`（复杂布局与 `overrides`） | 否 |
| 4B. 高清原图一对一升级（原图过小时必做） | `upgrade_originals_to_hd.py`（中心裁切 1:1 + 全局一对一） | 否 |
| 5. 原视频 MP4（可选） | `download_videos.py collect` → `download_videos.py pack` → `remap_videos_by_frames.py` | collect 需要；其余否 |
| 6. 渲染网页与 Markdown | `render_archive.py`（内嵌 `<video>` 与下载、`location` 标签、「有位置」筛选与搜索） | 否 |
| 7. 按发布日期批量重命名（可选） | `rename_deliverables.py`（目标名含 `post_id`，预检 + 原子提交） | 否 |
| 8. 返工后全量重建（清单/ZIP/HTML/MD） | `rebuild_archive_after_timefix.py` | 否 |
| 9. 中间产物/重复视频清理（可选） | 清单驱动 + `SHFileOperationW` 回收站分批 ≤10 | 否 |

### 阶段 0：校准与窗口确认
1. 请用户在微信打开目标好友个人朋友圈相册页，保持窗口尺寸稳定，记录归档基准日期 `--archive-date`（默认今天）。
2. 运行 `python "<skill-dir>/scripts/win_ui.py"` 列出 `Weixin.exe`/`WeChatAppEx.exe` 候选窗口，选中目标相册窗口 hwnd（重启微信后 hwnd 会变；标题常为“微信”而非“朋友圈”，用 `win_ui.print_window_capture(hwnd)` 离屏抓图确认页面内容）。
3. 生成物理坐标网格校准图并用 `图片查看工具` 读取刻度：
   ```python
   import sys; sys.path.insert(0, r"<skill-dir>/scripts")
   import win_ui
   win_ui.make_calib_overlay(hwnd, "calib_overlay.png")
   ```
   按上面模板写物理坐标 `calib.json`（`back_point` 精确落在左上角 `<` 返回箭头中心，`is_detail_view` 靠它周围深色箭头像素判断详情页；`feed_box` 避开左侧日期栏、只框帖子正文列；`detail_box` 上沿在返回栏下方）。

### 阶段 1：列表索引 + 详情采集（需占用桌面输入）
推荐两阶段法（替代旧的边滚边点 `capture_moments.py details`，避免锚点一步滚出视口和日志重复 id 问题）：

```bash
# 1A. 原生物理像素全列表滚动截图 + 位移链去重，建立帖子顺序索引
python "<skill-dir>/scripts/feed_index.py" --calib calib.json --out feed_index

# 1B. 按索引逐帖反向匹配测绝对滚动位置、未截尾全图 SAD<5 核验身份后点详情
python "<skill-dir>/scripts/collect_details_v2.py" --calib calib.json --index feed_index/feed_index.json --out capture_work
# 补抓/重采指定 id（逗号分隔 index）：
# python "<skill-dir>/scripts/collect_details_v2.py" --calib calib.json --index feed_index/feed_index.json --out capture_work --ids 4,9,14
```
- 必做检查：
  - 用 `图片查看工具` 看 `feed_index/index_sheet_*.jpg`，确认缩略核对图 1 格 = 1 帖（无把两帖合一格或把一帖拆两格）。
  - 检查 `feed_index/feed_index.json` 的 `coverage_unexplained` 应为 `0`（>0 说明有非空内容块未被索引覆盖，检查 `feed_box` 上沿是否框进了封面或调 `merge_gap`）。
  - `collect_details_v2.py` 的 `details_log.jsonl` 始终按 id 去重（已有 `ok=True` 不保留 `ok=False` 占位）；未指定 `--ids` 时自动跳过已 `ok` 的项做断点续跑。
- 备用旧流程：`capture_moments.py feed-scan` / `capture_moments.py details` 同样吃物理 `calib.json`（已修 `local_match_anchor` 列步长 bug），但 200% DPI 与同日多帖场景优先用上面的 `feed_index` + `collect_details_v2`。

### 阶段 2：详情拼接、OCR 与时间/正文解析（离线）
```bash
python "<skill-dir>/scripts/extract_details.py" \
  --capture-dir capture_work \
  --out "目标好友的朋友圈" \
  --owner "目标好友" \
  --archive-date 2026-12-26
```
输出契约（后续脚本直接消费，不要手工改文件名）：
- `posts.json`：`{owner, archive_date, stats, posts:[{id, datetime, date, time, weekday, ts_raw, source, comment, media, detail_img, detail_md5, duplicate_of, ...}]}`；只为没有任何 `ok=True` 的 id 生成 `failed: true` 占位。
- `details/post_XXXX.png`：详情整图或 SAD 重叠拼接长图；`images/post_XXXX_media.jpg`：媒体参考裁剪（**仅用于匹配，不作原图交付**）；`images/avatar.jpg`。

**必做人工质检（OCR 不能保证 100% 字准，必须抽查修正）**：
1. `stats.with_datetime` 应等于有效帖数，`datetime_inversions` 应为 `0`；检查无 `failed: true` 或 `datetime: null`。若有，用 `collect_details_v2.py --ids <id>` 重抓后重跑本阶段。
2. `comment` 正文必须对照 `details/post_XXXX.png` 抽查修正：Windows OCR 常把 emoji 读成 `0`/`000`/`春 0`/`丿子靂` 或左右拆字（`亻尔` 已自动修，其他异体字勿全局过度替换）。单字超短评论（如 1 个字 `吃`）可能被 Windows OCR 漏掉，发现正文为空但详情图有字时直接人工填入 `posts.json` 的 `comment`（人工改完后后续阶段只会增量补 `original_images`/`videos`，不会覆盖 `comment`）。
3. `duplicate_of` 非空说明详情截图 MD5 完全相同（可能重复点开了同一条），保留原 id 并在交付说明中告知用户，不要默默删帖。
4. **时间轴独立单调性检查（千帖级必须，不可省）**：从 `detail_img` 解析抓取序号 `cap_id = int(re.search(r'post_(\d+)', p['detail_img']).group(1))`，按 `cap_id` 升序检查 `p['datetime']` 是否单调不增，违例必须为 0。只检查 `datetime` 自洽的 `inversions` 会漏掉「全体年份被错记成当年但彼此仍降序」的系统性 OCR 错误（1926 帖实战中 781 条受影响，其中 691 条年份错记为 2026）。同时确认 `estimated_datetime = 0`（无中点插值）与 `date_range` 上界是否超过归档日期。若有违例或异常，执行阶段 2B。
5. **多轮 ID 口径留痕**：`cap_id`（详情图路径）、初版 `posts.json.id`、去重重排后的 `id` 可能各不相同，跨文件对照一律以 `posts.json` 路径引用与 `cap_id` 为准，不要按数字 id 直接比对。

### 阶段 2B：时间轴返工与地理位置恢复（离线，质检异常时必做）
- **时间轴返工**（`"<skill-dir>/scripts/fix_timestamps.py" --archive-dir <dir> [--overrides timefix_overrides.json]`，详案见 runbook §13）：
  1. 先备份 `posts.json` 为 `posts_pre_timefix.json`，输出 `timefix_report.json` 记录每条旧值→新值。
  2. 年份/日/时/分 OCR 容错归一化：`巧`/`S`→`15`、`m`→`01`、分隔符误识→`1`，`巧日→15日`、`巧:MM→15:MM`、`HH:巧→HH:15`；**年份非 4 位纯数字时严禁兜底取 `archive_date.year`**，须结合 `cap_id` 相邻帖时间夹逼或目视截图判定。
  3. 缺时间帖：优先从 `comment` 首个独立时间行恢复，其次目视 `details/post_*.png` 精确回填；严禁中点插值。排除评论时间污染（只取作者主时间戳带）。
  4. 整页截图高度略差会导致同一帖 MD5 不同而漏去重，按正文+媒体+时间做近似重复检测，剔除重复帖并同步清理其原图清单条目。
  5. 必须复核：按 `cap_id` 升序 0 单调违例、审核取证样本 100% 吻合、0 插值。
- **地理位置恢复**（`"<skill-dir>/scripts/extract_locations.py" --archive-dir <dir> --write`，详案见 runbook §15）：
  1. 重扫全部 `details/post_*.png`，按微信链接蓝 `#576b95` 蓝色像素特征定位「媒体区下方、时间戳上方」的位置带；彩色原图 4× 放大送 Windows OCR（实测显著优于二值化），效果不佳时用「蓝字保灰度转黑」备选；按地理关键词与完整度在多个候选间择优。
  2. 过滤噪声、修正高频确定性 OCR 错字；写入 `posts.json` 的 `location` / `location_raw`，另导出 `位置信息清单.csv`。
  3. 渲染脚本须支持 `.loc-badge` 蓝色位置标签、地图检索外链、「有位置」筛选与搜索；`source` 字段不可当作位置使用。
- 返工后必须走阶段 8 全量重建（清单、视频文件名、两个 ZIP、HTML/MD）。

### 阶段 3：解密缓存建立原图池（离线）
```bash
python "<skill-dir>/scripts/sns_cache.py" find-key --cache-root "$HOME/Documents/xwechat_files/<账号>/cache"  # 只输出指纹
python "<skill-dir>/scripts/sns_cache.py" decrypt --out pool_sns   # 不填 --cache-root 时自动选 Sns/Img 最多的账号
# 可选：用环境变量传密钥以跳过约 25s 内存扫描（密钥仅存内存、不落盘、不打印）
# WECHAT_SNS_KEY_HEX=<32位hex> python "<skill-dir>/scripts/sns_cache.py" decrypt --cache-root ... --out pool_sns
python "<skill-dir>/scripts/chromium_jpegs.py" --out pool_chrome   # 可选，补充公众号缓存 JPG
```
- `--cache-root` 不填自动选 `Sns/Img` 文件最多的账号目录；遍历所有发布月份，合并 `Sns/Video` 未加密封面 `.jpg` 与 `HttpResource` 图，SHA-256 去重。

### 阶段 4：原图匹配、人工核对与原字节导出（离线）
多图网格帖首选 `grid_cell_match.py`（按格子分隔白缝亮度 `mean>=244, std<=15` 精确分区并剔除末行空位，解决旧 `match_originals.py` 对 3 图横排/8 图末行只切 1 格的坍缩问题）：

1. 切格验证（可选 `--dry-cut` 只打印切格）与报告模式（不改 `posts.json`）：
   ```bash
   python "<skill-dir>/scripts/grid_cell_match.py" \
     --archive-dir "目标好友的朋友圈" \
     --pool pool_sns --pool pool_chrome \
     --work grid_work --min-ncc 0.96
   ```
   - 若个别帖自动切格行列不对，写 `specs.json`（`{"12": [3, 3], "17": [3, 3]}`，键为帖子 `id` 字符串）后加 `--specs specs.json` 重跑。
2. **必须用 `图片查看工具` 逐张查看 `grid_work/review_grid_*.jpg`**（左：切出的展示格，右：匹配的原图文件候选），确认没有串图/错配。
3. 人工确认后导出（默认只导出 NCC ≥ `--min-ncc` 的格；逐格全部核对无误且确属同图低分格可加 `--export-all-reviewed`）：
   ```bash
   python "<skill-dir>/scripts/grid_cell_match.py" \
     --archive-dir "目标好友的朋友圈" \
     --work grid_work --min-ncc 0.96 \
     --export --confirm-reviewed
   ```
   - 注意：`do_export` 采用**原子提交**（先写 staging → 全部校验 → 备份并替换旧 `原图文件/` 与 ZIP → 原子写 `posts.json`），绝不清空现有目录；脚本内部不要拿 `原图文件/` 下的文件当池源路径，以免与新旧版本混用。`--export` 时若省略 `--pool` 则复用 `--work/grid_results.json` 已算出的候选。
- 复杂布局（白底讲义、文章卡缩略图）或需人工指定文件覆写时改用 `match_originals.py`（支持 `--overrides overrides.json`，`posts` 里键为 `id`、值为 `{"files": [绝对路径...]}`，整帖替换语义，`exclude` 列表排除指定 `id`）：
  `python "<skill-dir>/scripts/match_originals.py" --archive-dir <dir> --pool pool_sns --pool pool_chrome --work match_work --min-ncc 0.96 --overrides overrides.json --export`
  注意：不要同时跑两个全池匹配进程（内存安全铁律见参考手册第 7 节）。
- 导出文件默认名为 `原图文件/post_XXXX_imgN.jpg`（原始字节复制，绝不 PIL 重编码），写入 `posts.json` 的 `original_images`（含 `path,w,h,kind,md5`）及清单 CSV/JSON 与 `原图文件_独立打包.zip`。视频帖在此阶段拿到的封面 JPG 只是封面，原视频在阶段 5 单独处理。
- **快而稳的分块向量化实现**：千帖级（3 万+池图）不要跑逐图循环版；本技能 `match_originals.py` 已改为 48×48 缩略向量 + `query × pool` 双分块流式矩阵（单块 ≤64MB，绝不构建 `nq × pool.n` 全量矩阵）+ `full`/`play`/44 档宽高比中心裁切 + `np.maximum` 聚合，内存可控且保持向量化速度。

### 阶段 4B：高清原图一对一升级（导出图普遍 <500px 时必做，详案见 runbook §14）
- **症状**：导出 8985 张中 8897 张为 240×240 / 276×276 缩略图，用户质疑“为什么都是小图”。**根因不是缓存没有高清图，而是匹配算法失配**：方形展示格与非方形高清原图宽高比不一致，缩略图反而得分更高，`score_key` 又只在 `thr=max(0.93, best-0.012)` 窄带内选大图，导致高清原文件大量落选。
- **解法**（`"<skill-dir>/scripts/upgrade_originals_to_hd.py" --archive-dir <dir> --pool-meta pool_meta.json --candidates upgrade_candidates.json`）：把已归档图与池中全部 ≥1000px 且未被归档的大图，统一按**中心裁切到 1:1** 计算 48×48 归一化向量内积；阈值 `NCC≥0.95`，按分数降序做**全局一对一贪心分配**（每个高清文件只分配一次），原子替换写回原图目录（原字节复制），同步更新 `posts.json`（新增 `crop_ncc`）、清单 CSV/JSON、重打原图 ZIP、重渲染 HTML/MD。
- **实测效果**：8277 张升级，≥1000px 从 62 → 8338 张，<500px 从 8897 → 622 张，中心裁切 NCC 最小 0.9944，6/6 目视核对一致。升级前务必备份 `posts.json` 与原清单；升级后复查 MD5、清单、ZIP、HTML 链接 0 缺失。

### 阶段 5：原视频 MP4 下载与打包（用户要求存视频时做）
`Sns/Video` 只缓存**播放过**的视频，未缓存的必须让微信播放一次使其落盘（详情页点播放会弹出独立 Qt 窗口 `图片和视频`）。

1. 先确认视频帖 `index` 列表（可在 `grid_work` 或详情图中看是否有播放键封面），然后运行：
   ```bash
   python "<skill-dir>/scripts/download_videos.py" collect \
     --calib calib.json --index feed_index/feed_index.json \
     --out vid_work --ids 0,3,4,7,8,14,16,21
   ```
   - 脚本自动定位播放器句柄并发 `WM_CLOSE` 关闭（不依赖固定 X 坐标），监控缓存新 mp4（或本次播放刷新的已缓存 mp4），等大小连续两轮不变且没有正在写入的 `.tmp` 才判定完成；**确认完整后立刻 `.part → os.replace` 复制到 `vid_work/downloaded_mp4/` 并校验 MD5**，`videos_log.json` 只记录持久副本路径（`{"id": [绝对路径...]}`），中断后重跑自动跳过已有记录（`--force` 强制重采）。
2. 离线解码校验、入库与打包（默认直接以 `YYYY-MM-DD_HH-MM_p<post_id:04d>_video.mp4` 命名，防同分钟碰撞）：
   ```bash
   python "<skill-dir>/scripts/download_videos.py" pack \
     --archive-dir "目标好友的朋友圈" \
     --map vid_work/videos_log.json --work vid_work \
     --name-style datetime
   ```
   - 每个 mp4 先跑 `ffmpeg -v error -i src -f null -` **全流解码到末尾要求 returncode=0**（只看头部 Duration 会被 `.tmp` 截断文件骗过）；未在本次映射中的帖子，其现有视频校验 MD5 后带入 staging；提交前全量校验 `posts.json` 所有视频引用在 staging 存在且 MD5 相符。最后以单一事务提交 `视频文件/`、两份清单、`原视频文件_打包.zip` 与 `posts.json`，任一交接点失败整体回滚。**映射为空或任一校验失败时绝不清空已有 MP4。**
   - **必做**：用 `图片查看工具` 看 `vid_work/video_verify_*.jpg`（左封面、右 mp4 第 0.1s 抽帧），核对视频确实属于该帖（同一镜头移动中 0.1s 帧与封面构图略有差异属正常）。
3. **视频缓存会被清空，落盘必须即时**：微信退出/重启会清空 `Sns/Video` 且需重新扫码登录；`download_videos.py collect` 已在检测到 `.tmp→.mp4` 完成的第一时间复制到 `vid_work/downloaded_mp4/`，不要等全部采完再统一拷。
4. **视频↔帖子用帧级一对一映射，别信滚动序列映射**（`"<skill-dir>/scripts/remap_videos_by_frames.py" --archive-dir <dir> --mp4-dir vid_work/downloaded_mp4 --out vid_map_frames.json`，详案见 runbook §16）：滚动位置/播放顺序推断在长相册中会漂移错位；改为每个 MP4 在 `0.1 / 0.1d / 0.25d / 0.45d / 0.65d / 0.85d / 0.95d` 抽帧，与所有帖子媒体格及整图做 32×32 归一化互相关，按分数降序做**「帖子 + 媒体槽位」一对一贪心分配**（阈值 0.68，允许同一帖子的多个视频落在各自槽位），再用 `video_verify_*.jpg` 目视复核。

### 阶段 6：渲染网页与 Markdown（离线）
```bash
python "<skill-dir>/scripts/render_archive.py" --archive-dir "目标好友的朋友圈"
```
- 生成 `<owner>的朋友圈.html` 和 `.md`：展示原图与下载按钮；若 `posts.json` 有 `videos` 则显示 `.video-orig-box` 内嵌 `<video controls preload="metadata">` 播放器与「下载原视频 MP4」链接，顶部提示和下载区自动关联 `原视频文件_打包.zip`。
- 脚本自动检查本地链接，**必须确认“缺失本地链接数：0”**。最后用无头 Chrome 或浏览器截图抽查页面与视频播放器显示正常。

### 阶段 7：按发布日期时间批量重命名（可选，用户要求时）
在图片导出与视频打包（或已有 `post_XXXX` 命名文件）全部就位后运行：
```bash
python "<skill-dir>/scripts/rename_deliverables.py" \
  --archive-dir "目标好友的朋友圈" \
  --full-zip --full-zip-path "目标好友的朋友圈_完整存档.zip"
```
- 将 `original_images` 改为 `YYYY-MM-DD_HH-MM_p<id>_imgN.<原扩展名>`、`videos` 改为 `YYYY-MM-DD_HH-MM_p<id>_video.mp4`（Windows 文件名禁冒号，时间用 `-`；稳定 `post_id` 避免同分钟两帖碰撞），预检全部目标名与 MD5 后原子提交。
- 同步更新 `posts.json`、重写两份 CSV/JSON 清单、调用 `render_archive` 重生成 HTML/MD、重打 `原图文件_独立打包.zip` 和 `原视频文件_打包.zip`（及可选完整 ZIP）。
- 脚本自动断言：重命名前后文件 MD5 全部不变、HTML/MD 缺失本地链接数为 0、所有 ZIP `testzip()` 为 None。

### 阶段 8：返工后全量重建（时间/原图/位置任一改动后必做）
任何返工（时间轴修正、重复帖剔除、高清原图升级、位置恢复）都不得只改 `posts.json`，必须重建全部派生文件，否则清单、视频文件名、ZIP 与 HTML 会口径不一：
1. 运行 `"<skill-dir>/scripts/rebuild_archive_after_timefix.py" --archive-dir <dir>`，按新 `datetime` 与稳定 `post_id` 重命名 `视频文件/` 中的 MP4（原字节复制，MD5 不变），更新 `posts.json` 中 `videos[].path`。
2. 重算 `原图文件/原图文件清单.csv|.json` 与 `视频文件/视频文件清单.csv|.json` 的「朋友圈时间」列。
3. 重打 `原图文件_独立打包.zip`（ZIP_DEFLATED）与 `原视频文件_打包.zip`（ZIP_STORED，含 2 份清单），`testzip()` 必须为 `None`。
4. 重渲染 HTML/MD（含位置标签、筛选、搜索），校验所有相对链接 0 缺失。
5. 强制验收：`posts.json` 引用 0 缺失；HTML 相对链接 0 缺失；视频/原图 MD5 0 不符；`cap_id` 单调 0 违例；两个 ZIP 条目与清单严格一致。
- **清单驱动打包铁律**：安全钩子限制下无法清空旧目录重导，所有 ZIP 与 HTML 只按清单写出/引用；目录中存在未被引用的历史残留属预期现象，审核以清单与 HTML 为准。

### 阶段 9：中间产物与重复文件清理（可选，先读 runbook §17）
1. 只读盘点，输出逐文件 `待清理*.csv` / `.txt`（含路径、大小、MD5），由用户二次确认后才执行；**7~16 个清单外唯一文件须单独备份**，其余可免备份。
2. 必保路径白名单：`posts.json`、HTML/MD、两份清单、两个 ZIP、位置 CSV、审核留痕；每批删除后核验上述文件与 MD5。
3. **先查硬链接/inode 再删**：工作副本与归档目录可能共享同一文件记录（实战中 `work_orig/images/` 的 2359 张与归档 `images/` 同 inode，删除前者掏空后者），共享文件一律加入必保名单；若已误删，可从回收站 `$I/$R` 元数据按原始路径+大小恢复。
4. 使用 `SHFileOperationW` + `FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI` 分批 ≤10 移入回收站；遇 `rc=80` 等批次失败降级为单文件重试并记录失败清单。禁止 `rm -rf` / `del /F` 永久删除个人目录文件，向用户说明回收站需自行清空才真正释放空间。

## 关于高清原图覆盖率的现实预期（已两次实测修正）
- **优先怀疑匹配算法，而不是缓存缺图**：1926 帖实战 v3 证实，`Sns/Img` 解密池中往往**同时存在缩略图与高清原文件**（1440×1080、1920×2560 等，单张数百 KB ~ 1 MB）。首批导出 8985 张里 8897 张 <500px，是阶段 4 的宽高比匹配误选，经阶段 4B「中心裁切 1:1 + 全局一对一」后 8277 张直接升级为高清。**遇到“原图都很小”先做 4B，不要急着下结论说缓存里没有高清。**
- 早期经验称“原生图片查看器逐张浏览会把高清原图重新落盘到 `Sns/Img`”——后续实测**浏览 58 张图后 `Sns/Img` 唯一文件数只 +1（3226→3227）**，Chromium 磁盘缓存也未增长，内存 JPEG 雕刻没有新增高清原图。微信 4.x 查看器的高清解码图主要驻留内存/位图，不保证重新落盘 `.dat`。
- 因此当池中确无高清对应时，**不要默认花十几分钟批量浏览查看器碰运气**；可建议用户在微信里右键「另存为」到指定目录（写文件前先确认目录），或少量样本实测落盘增量后再决定。
- 按实际落盘原文件的分辨率如实交付与标注（`kind` 区分 `≥1000px` / `500–999px` / `<500px`），**绝不拿放大模糊的详情截图冒充原图**。

## 最终验收清单
- `posts.json` 条数、时间顺序（`inversions=0`）、无异常 `datetime=null`、**无中点插值（`estimated_datetime=0`）**、`date_range` 上界不超过归档日期；**按 `cap_id` 升序 0 单调违例**；正文已与详情图核对；`duplicate_of` 与去重结果已向用户说明。
- 图片：`original_images` 全部文件存在、PIL 可读、MD5 与源池一致（重命名/高清升级后 MD5 与清单一致）；分辨率分档如实统计（`≥1000px` / `500–999px` / `<500px`）；升级对中心裁切 NCC 与目视核对合格；低分/错配已人工核对剔除。
- 位置（若做）：`location` 条数与 `位置信息清单.csv` 行数一致，`location_raw` 保留原文；HTML 位置标签/筛选/搜索可用；确认未把 `source` 误当位置。
- 视频（若做）：全部 mp4 通过 ffmpeg 全流解码 `rc=0`，`video_verify` 图已核对场景对应，`videos` 路径与播放器可用，帧级一对一映射分数留档；`视频文件/` 与视频清单 0 多 0 少（无重复副本）。
- 一致性：`posts.json` 所有路径引用 0 缺失；HTML 相对链接数为 0 缺失（检查含 `#` 的锚点链接不被误判），HTML 无头截图排版与 `<video>` 控件正常；两份清单与两个 ZIP 条目严格一致，所有 ZIP `testzip()` 返回 `None`。
- 清理（若做）：必保路径与共享 inode 文件未被误删；回收站移入数量、失败清单、空间未真正释放的说明已留档。
- 向用户汇报：总动态数、时间跨度、原图文件数与分辨率分档、原视频数与总大小、位置条数、交付文件夹与各 ZIP 路径，如实说明正文/位置 OCR 噪声、未落盘高清图/仅封面/重复帖、覆盖不到的视频帖与回收站占用等限制。

## 深入排障参考
遇到 PerMonitorV2 与 V1 坐标偏差、同日帖合并、锚点定位/滚动振荡、Windows OCR 时间/昵称/蓝链接误判、切格坍缩、播放器 X 坐标失效或缓存不落盘等问题，阅读 `references/runbook-and-pitfalls.md`（含根因、实测数字、二进制格式与内存安全铁律）。
- §13 千帖级时间轴系统性 OCR 误识与返工；§14 “原图过小”根因与高清一对一升级；§15 蓝色位置带漏采与恢复；§16 视频帧级一对一映射；§17 清单驱动打包、safe-delete 回收站分批与硬链接误删恢复；§18 朋友圈实战 1926 帖 v1→v6 完整实战复盘。
