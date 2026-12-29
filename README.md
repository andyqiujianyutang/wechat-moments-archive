# 微信朋友圈存档 · wechat-moments-archive

> 跨 Agent 通用的 **Agent Skill**：在 Windows 微信 PC 4.x 中只读备份指定好友的个人朋友圈，导出高清原图、原视频 MP4、修正后的时间与地理位置，生成可离线检索的 HTML / Markdown 归档。

核心是标准的 `wechat-moments-archive/SKILL.md` + `scripts/` + `references/`，不绑定任何客户端或 MCP 连接器，任何支持 Agent Skills 的 Agent 都能直接加载。

## 为什么做这个技能
一次 1926 帖、跨 13 年的备份暴露了大量只在大规模场景下才会出现的坑，全部沉淀进 `SKILL.md` 与 18 节实战排障手册：

- **时间轴不能只信 OCR**：Windows OCR 把 `15` 读成 `巧`/`S`，年份异常时静默兜底取归档当年会造成数百条系统性日期错误。解析器现一律返回「需人工确认」，并以详情图抓取序号 `cap_id` 的单调性做独立骨架终检，禁止中点插值。
- **“原图都很小”多半是匹配算法问题**：缓存池里同时有缩略图与高清原文件；按中心裁切 1:1 + 全局一对一贪心分配升级，实测 ≥1000px 从 62 张增至 8338 张。
- **位置信息藏在蓝色链接带**：`source` 字段只是视频号/公众号来源；真正的定位在详情截图 `#576b95` 蓝色位置行，彩色放大送 OCR 后恢复 1187 条。
- **视频↔帖子用帧级映射**：滚动序列推断在长相册中会漂移；MP4 多时间点抽帧与帖子媒体格做 32×32 归一化互相关、全局一对一分配，并对封面与 0.1s 帧做目视核对。
- **导出原子提交**：所有导出/重命名先写同卷 staging 并逐项校验，成功后才备份旧目录并原子替换；映射为空或校验失败绝不破坏已有归档。密钥仅存内存，不落盘、不打印。

## 合规与隐私（上线/使用前必读）
- **授权边界**：仅用于备份用户本人账号，或已获得相册主人明确授权的好友朋友圈；不得用于未经同意批量采集他人隐私、不得绕过账号权限或用于商业数据抓取。
- **只读**：不代替用户发朋友圈、不评论、不点赞、不转发；不修改微信数据库。
- **本机处理**：所有解密、OCR 与导出均在本地完成，不上传聊天内容、图片或视频；分发包已脱敏，不含账号名、AES 密钥、窗口句柄或真实好友/地点/正文样本。
- **文件清理**：删除中间产物须经用户二次确认，走回收站分批执行，不对个人目录做永久删除。

## 快速安装

### 仓库维护者：提交前扫描
- `git config core.hooksPath .githooks`（启用通用密钥/隐私扫描，钩子自身也在扫描范围内）；
- 需要拦截本机特定姓名/地点/账号时，把词表写到未跟踪的 `~/.workbuddy/wechat-moments-archive-private-words.txt`。

### 让 Agent 帮你装
把下面这句话直接发给你的 Agent：

```text
请从 https://github.com/andyqiujianyutang/wechat-moments-archive 安装 wechat-moments-archive 技能，
保持 wechat-moments-archive/ 目录结构，安装后按 SKILL.md 的依赖说明检查环境。
```

### 手动安装
把本仓库的 `wechat-moments-archive/` 文件夹整体复制到所用 Agent 的 skills 目录（保持文件夹名不变）：

| Agent | 用户级 | 项目级 |
|---|---|---|
| Claude Code | `~/.claude/skills/` | `<项目>/.claude/skills/` |
| Codex CLI | `~/.codex/skills/`（或 `~/.agents/skills/`） | `<项目>/.agents/skills/` |
| Cursor | `~/.cursor/skills/` | `<项目>/.cursor/skills/` |
| Gemini CLI | `~/.gemini/skills/` | `<项目>/.gemini/skills/` |
| WorkBuddy | `~/.workbuddy/skills/` | `<项目>/.workbuddy/skills/` |

也可下载 Release 中的 `wechat-moments-archive-skill.zip` 解压安装。任务描述命中 `description` 时通常会自动加载；显式调用语法（如 `@技能名` 或 `/技能名`）以各 Agent 官方文档为准。

## 环境依赖
- Windows 10/11 + 微信 PC 4.x；`Windows.Media.Ocr` 需 `zh-Hans-CN` 语言包。
- Python 3.10+ 与 `numpy`、`Pillow`、`cryptography`；原视频完整性校验与抽帧需 `ffmpeg`（或 `pip install imageio-ffmpeg`）。
- 首次运行须重新校准 `calib.json`（`hwnd` 与 DPI 坐标每次登录/重启都会变化）；AES 密钥由 `sns_cache.py` 在内存自动发现，或用环境变量 `WECHAT_SNS_KEY_HEX` 传入，**不要照搬任何示例密钥**。
- 锁屏策略默认 fail-closed；只有显式设置 `WECHAT_ARCHIVE_ALLOW_LOCKED_INPUT=1` 才会继续发送界面输入（高风险）。

## 使用示例
1. 在微信中打开目标好友的个人朋友圈相册页，保持窗口尺寸稳定。
2. 对 Agent 说：`备份某人的朋友圈，包括视频和地址`。
3. 采集阶段会占用鼠标键盘，请勿同时操作桌面；结束后按 `SKILL.md` 的最终验收清单核对引用、MD5、ZIP 与时间轴单调性。

## 目录结构
```text
.
├── README.md                          本文件（唯一安装说明）
├── LICENSE                            MIT
├── .gitignore                         忽略运行产物、缓存、密钥与导出媒体
├── .githooks/pre-commit               通用密钥/隐私扫描（含自身，支持 --all；本地词表不跟踪）
├── .github/workflows/ci.yml           Windows CI：编译、CLI 冒烟、合成测试、扫描
├── tests/test_synthetic.py            离线合成测试（21 项）
└── wechat-moments-archive/
    ├── SKILL.md                       主流程、操作约定、验收清单
    ├── scripts/                       22 个 Python / PowerShell 工具（含 atomic_io）
    └── references/
        └── runbook-and-pitfalls.md    18 节排障手册与复盘
```

## 测试与验证
```bash
python -m compileall -q wechat-moments-archive/scripts
python -m unittest discover -s tests -v
git config core.hooksPath .githooks
```
CI 在 `windows-latest` 上自动执行编译检查、全部 CLI `--help` 冒烟、PowerShell 语法解析、离线合成测试与**全量跟踪文件**隐私扫描（`python .githooks/pre-commit --all`，钩子自身不豁免）。本机若要补充真实姓名/地点/账号词表，请写入未跟踪的 `~/.workbuddy/wechat-moments-archive-private-words.txt`，切勿提交到仓库。

合成测试覆盖：事务提交与失败回滚、导出/重建在 posts.json 提交失败时旧归档零改动、清单 ZIP、源文件/视频缺失保护旧归档、空视频映射不清空 MP4、未映射帖子旧视频带入与全量引用 MD5 校验、同分钟多视频带 post_id 防碰撞、合成加密缓存密钥不落盘/不打印、详情身份阈值、年份异常不静默兜底、同分钟重命名防碰撞、输入守护 fail-closed、多视频槽位分配、HTML 事件监听与 URL 编码、空池明确报错、扫描钩子自身检查、分块匹配。

## 已知限制
- 正文与位置文字来自 Windows OCR，仍有少量错字；时间戳已做系统性归一化与单调性校验。
- 原图分辨率取决于微信本地缓存中是否落盘了高清原文件；确无大图的条目如实保留缩略尺寸。
- 视频仅覆盖在微信中实际播放并落盘、且通过帧级一对一验证的部分，无法保证 100% 覆盖所有视频帖。
- 原子替换会保留旧目录备份（`.xxx_backup_*`）于同一归档目录，确认无误后请用户自行清理。

## 反馈与贡献
欢迎提 Issue：
- **技能没触发**：请贴出你原话，用于改进 `SKILL.md` 的 `description` 触发词；
- **采集/匹配出错**：附 Windows 版本、微信版本、DPI 缩放与脱敏后的错误日志；
- **新坑与解法**：欢迎 PR 补充 `references/runbook-and-pitfalls.md`。

提交前请确认：不含任何账号名、密钥、窗口句柄、真实好友姓名或聊天内容（pre-commit 会自动拦截常见残留）。

## License
MIT — 见 [LICENSE](LICENSE)。使用者须自行确保对备份内容拥有合法授权并遵守当地隐私法规。
