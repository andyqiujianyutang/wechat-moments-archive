"""从包含 original_images 的 posts.json 生成离线网页相册（HTML）与 Markdown（MD），并校验全部本地链接。
用法：python render_archive.py --archive-dir <目录> [--owner 名字]
"""
import argparse
import html
import json
import os
import re
from urllib.parse import quote


def render(archive_dir, owner=None, data_override=None, out_dir=None):
    """渲染 HTML/MD。

    data_override 与 out_dir 供事务重建使用：由调用方传入待提交的新 posts.json 数据与
    staging 目录，ZIP/媒体存在性仍以最终 archive_dir 为准。
    """
    archive_dir = os.path.abspath(archive_dir)
    out_dir = os.path.abspath(out_dir or archive_dir)
    if data_override is not None:
        data = data_override
    else:
        with open(os.path.join(archive_dir, 'posts.json'), encoding='utf-8') as f:
            data = json.load(f)
    posts = data['posts']
    owner = owner or data.get('owner') or posts[0].get('owner') or '好友'
    base_name = f'{owner}的朋友圈'
    zip_name = '原图文件_独立打包.zip'
    zip_exists = os.path.exists(os.path.join(archive_dir, zip_name))
    vzip_name = '原视频文件_打包.zip'
    vzip_exists = os.path.exists(os.path.join(archive_dir, vzip_name))

    months = sorted({p['date'][:7] for p in posts if p.get('date')}, reverse=True)
    total_orig_files = sum(len(p.get('original_images', [])) for p in posts)
    hi_cnt = sum(1 for p in posts for im in p.get('original_images', []) if max(im['w'], im['h']) >= 1000)
    posts_with_orig = sum(1 for p in posts if p.get('original_images'))
    total_videos = sum(len(p.get('videos', [])) for p in posts)
    vposts_cnt = sum(1 for p in posts if p.get('videos'))
    loc_cnt = sum(1 for p in posts if p.get('location'))

    # Markdown
    md = [
        f'# {owner}的朋友圈存档', '',
        f'- 导出日期：{data.get("archive_date", "")}',
        f'- 数量：{len(posts)} 条',
        f'- 配图：缓存原始 JPG/PNG 文件共 {total_orig_files} 个（位于 `原图文件/`，覆盖 {posts_with_orig}/{len(posts)} 条；其中 ≥1000px 高清原图 {hi_cnt} 个）。',
    ]
    if total_videos:
        md.append(f'- 原视频：MP4 共 {total_videos} 个（位于 `视频文件/`，覆盖 {vposts_cnt} 个视频帖；独立打包见 `{vzip_name}`）。')
    md += [
        '- 说明：原始详情截图保留在 `details/` 供核对；未匹配到独立原图文件的条目附有说明。', '',
        '---', ''
    ]
    last_d = None
    for p in posts:
        dlabel = p.get('date') or '未识别日期'
        if dlabel != last_d:
            md += [f"## {dlabel} {p.get('weekday', '')}", '']
            last_d = dlabel
        head = f"**{p.get('time', '')}**"
        if p.get('location'):
            head += f"　📍 `{p['location']}`"
        if p.get('source'):
            head += f"　`{p['source']}`"
        md += [head, '']
        if p.get('comment'):
            md += [p['comment'], '']
        if p.get('original_note'):
            md += [f"> 配图说明：{p['original_note']}", '']
        for im in p.get('original_images', []):
            md += [f"![原图 {im['w']}x{im['h']}]({im['path']})", '']
        if not p.get('original_images') and p.get('media'):
            md += [f"![参考截图（非原文件）]({p['media']})", '']
        for v in p.get('videos', []):
            md += [f"**原视频 MP4**（{v.get('duration_s', '')} 秒 · {v['w']}×{v['h']} · {round(v['bytes']/1048576, 2)} MB）", '',
                   f"[下载原视频 MP4]({v['path']})", '']
        if p.get('detail_img'):
            md += [f"[查看完整详情截图]({p['detail_img']})", '']
    with open(os.path.join(out_dir, base_name + '.md'), 'w', encoding='utf-8') as f:
        f.write('\n'.join(md))

    # HTML
    cards = []
    cur_month = None
    for p in posts:
        ym = p['date'][:7] if p.get('date') else 'unknown'
        if ym != cur_month:
            if cur_month is not None:
                cards.append('</section>')
            mtitle = f'{ym[:4]} 年 {int(ym[5:7])} 月' if ym != 'unknown' else '未识别日期'
            cnt_m = sum(1 for q in posts if (q.get('date') or '').startswith(ym))
            cards.append(f'<section class="month-group" id="m-{ym}" data-month="{ym}"><h2 class="month-title">{mtitle}<span class="mcnt">{cnt_m} 条</span></h2>')
            cur_month = ym
        paras = ''.join(f'<p>{html.escape(para)}</p>' for para in (p.get('comment') or '').split('\n\n') if para.strip())
        origs = p.get('original_images', [])
        if origs:
            n_img = len(origs)
            grid_cls = 'orig-single' if n_img == 1 else ('orig-multi2' if n_img == 2 else 'orig-grid')
            parts = []
            for im in origs:
                src = html.escape(im['path'], quote=True)
                parts.append(f'''<figure class="orig-item">
  <img class="post-media" src="{src}" loading="lazy" alt="原图 {im["w"]}x{im["h"]}" data-lightbox="{src}">
  <figcaption><span>{im["w"]}×{im["h"]} · {html.escape(im.get("kind", ""))}</span><a href="{src}" download>下载原图文件</a></figcaption>
</figure>''')
            note_inline = f'<div class="orig-subnote">{html.escape(p["original_note"])}</div>' if p.get('original_note') else ''
            media_html = note_inline + f'<div class="orig-wrap {grid_cls}">{"".join(parts)}</div>'
        else:
            note = html.escape(p.get('original_note') or '未匹配到独立原图文件。')
            fb = f'<div class="media-wrap"><div class="fb-label">下方为参考截图裁剪（非原始文件），可点击查看或核对原始详情截图：</div><img class="post-media fallback-media" src="{html.escape(p["media"], quote=True)}" loading="lazy" alt="参考截图" data-lightbox="{html.escape(p["media"], quote=True)}"></div>' if p.get('media') else ''
            media_html = f'<div class="no-orig-note">{note}</div>{fb}'

        vblocks = []
        for v in p.get('videos', []):
            vs = html.escape(v['path'], quote=True)
            cap = f"原视频 MP4（{v.get('duration_s', '')} 秒 · {v['w']}×{v['h']} · {round(v['bytes']/1048576, 2)} MB）"
            vblocks.append(f'''<div class="video-orig-box">
  <div class="video-cap">{html.escape(cap)}</div>
  <video controls preload="metadata" src="{vs}" class="post-video"></video>
  <div><a class="video-dl" href="{vs}" download>下载原视频 MP4</a></div>
</div>''')
        video_html = ''.join(vblocks)

        detail_link = f'<a class="raw-link" href="{html.escape(p["detail_img"], quote=True)}" data-lightbox="{html.escape(p["detail_img"], quote=True)}">查看原始详情截图</a>' if p.get('detail_img') else ''
        src_html = f'<span class="src-badge">{html.escape(p["source"])}</span>' if p.get('source') else ''
        loc = p.get('location') or ''
        loc_url = 'https://uri.amap.com/search?keyword=' + quote(loc, safe='')
        loc_html = f'<div class="loc-badge">📍 <a href="{html.escape(loc_url, quote=True)}" target="_blank" rel="noopener">{html.escape(loc)}</a></div>' if loc else ''
        time_label = f"{p.get('date', '')} {p.get('time', '')} {p.get('weekday', '')}".strip() or p.get('ts_raw', '')
        search_blob = html.escape(((p.get('comment') or '') + ' ' + (p.get('location') or '') + ' ' + (p.get('source') or '') + ' ' + (p.get('datetime') or '')).lower().replace('"', ''))
        avatar_html = '<img class="avatar" src="images/avatar.jpg" alt="头像">' if os.path.exists(os.path.join(archive_dir, 'images', 'avatar.jpg')) else ''
        cards.append(f'''
<article class="post-card" data-month="{ym}" data-search="{search_blob}">
  <div class="post-head">{avatar_html}<div><div class="name">{html.escape(owner)}</div><div class="meta">{html.escape(time_label)}</div></div></div>
  <div class="post-body">{paras}{loc_html}{src_html}</div>
  {media_html}
  {video_html}
  <div class="post-foot"><span>#{p['id'] + 1}</span>{detail_link}</div>
</article>''')
    if cur_month is not None:
        cards.append('</section>')
    month_nav = ''.join(f'<a class="month-link" href="#m-{ym}">{ym}</a>' for ym in months)
    zip_link = f'<br><b><a href="{zip_name}" download style="color:#065f46">点此下载：{zip_name}（全部原图 JPG/PNG 与清单）</a></b>' if zip_exists else ''
    vzip_link = f'<br><b><a href="{vzip_name}" download style="color:#065f46">点此下载：{vzip_name}（{total_videos} 个原视频 MP4 与清单）</a></b>' if (vzip_exists and total_videos) else ''
    video_notice = f' 原视频 MP4 共 {total_videos} 个（覆盖 {vposts_cnt} 个视频帖），内嵌播放器可直接播放。' if total_videos else ''

    html_str = f'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{html.escape(base_name)}存档</title>
<style>
* {{ box-sizing: border-box; }}
html {{ scroll-behavior: smooth; }}
body {{ margin:0; font-family: -apple-system, "PingFang SC", "Microsoft YaHei", "Segoe UI", sans-serif; background:#f3f4f6; color:#1f2937; }}
.sidebar {{ position:fixed; top:0; left:0; width:236px; height:100vh; background:#fff; border-right:1px solid #e5e7eb; padding:22px 18px; overflow-y:auto; z-index:10; }}
.sidebar h1 {{ font-size:18px; margin:0 0 6px; }}
.sidebar .sub {{ font-size:12.5px; color:#6b7280; line-height:1.65; margin-bottom:14px; }}
.search-box {{ width:100%; padding:9px 11px; border:1px solid #d1d5db; border-radius:8px; font-size:14px; margin-bottom:12px; outline:none; }}
.filter-btns {{ display:flex; flex-wrap:wrap; gap:6px; margin-bottom:16px; }}
.filter-btns button {{ font-size:12px; border:1px solid #e5e7eb; background:#f9fafb; border-radius:6px; padding:5px 9px; cursor:pointer; }}
.filter-btns button.active {{ background:#07c160; color:#fff; border-color:#07c160; }}
.month-nav {{ display:flex; flex-direction:column; gap:4px; border-top:1px solid #f3f4f6; padding-top:12px; }}
.month-link {{ color:#374151; text-decoration:none; font-size:13.5px; padding:7px 10px; border-radius:6px; }}
.month-link:hover {{ background:#f0fdf4; color:#07c160; }}
.main {{ margin-left:236px; padding:28px 32px 90px; max-width:980px; }}
.hero {{ background:linear-gradient(135deg,#12a464,#07c160); color:#fff; border-radius:16px; padding:26px 30px; margin-bottom:20px; }}
.hero h1 {{ margin:0 0 10px; font-size:25px; }}
.hero p {{ margin:5px 0; font-size:13.5px; opacity:.96; }}
.notice {{ background:#ecfdf5; border:1px solid #a7f3d0; color:#065f46; font-size:13.5px; border-radius:10px; padding:13px 18px; margin-bottom:22px; line-height:1.7; }}
.month-title {{ font-size:20px; color:#111827; margin:30px 0 14px; border-left:4px solid #07c160; padding-left:12px; }}
.mcnt {{ font-size:13px; color:#6b7280; font-weight:normal; margin-left:10px; }}
.post-card {{ background:#fff; border-radius:14px; padding:20px 24px 12px; margin-bottom:16px; box-shadow:0 1px 4px rgba(0,0,0,.04); }}
.post-head {{ display:flex; align-items:center; gap:12px; margin-bottom:12px; }}
.avatar {{ width:46px; height:46px; border-radius:8px; object-fit:cover; }}
.name {{ font-weight:600; font-size:16px; color:#16a34a; }}
.meta {{ font-size:12.5px; color:#6b7280; margin-top:3px; }}
.post-body p {{ margin:0 0 10px; font-size:15px; line-height:1.75; word-break:break-word; }}
.src-badge {{ display:inline-block; background:#f3f4f6; color:#4b5563; font-size:12.5px; padding:3px 10px; border-radius:6px; margin:4px 0 6px; }}
.loc-badge {{ display:inline-block; background:#eff6ff; color:#576b95; font-size:13px; padding:3px 10px; border-radius:6px; margin:2px 0 8px; }}
.loc-badge a {{ color:#576b95; text-decoration:none; }}
.loc-badge a:hover {{ text-decoration:underline; }}
.orig-wrap {{ margin:8px 0 12px; }}
.orig-single .orig-item {{ max-width:560px; }}
.orig-single .orig-item img {{ max-width:100%; max-height:560px; width:auto; }}
.orig-multi2 {{ display:grid; grid-template-columns:repeat(2, minmax(0, 280px)); gap:10px; }}
.orig-grid {{ display:grid; grid-template-columns:repeat(auto-fill, minmax(180px, 1fr)); gap:10px; max-width:820px; }}
.orig-item {{ margin:0; }}
.orig-item img {{ width:100%; max-height:420px; object-fit:contain; background:#fafafa; border-radius:10px; display:block; cursor:zoom-in; border:1px solid #f0f0f0; }}
.orig-single .orig-item img {{ width:auto; display:block; }}
.orig-item figcaption {{ display:flex; justify-content:space-between; gap:10px; align-items:center; font-size:12px; color:#6b7280; margin-top:4px; flex-wrap:wrap; }}
.orig-item figcaption a {{ color:#059669; text-decoration:none; white-space:nowrap; }}
.orig-item figcaption a:hover {{ text-decoration:underline; }}
.orig-subnote {{ font-size:12.5px; color:#92400e; margin-bottom:4px; }}
.video-orig-box {{ margin:12px 0;padding:10px 12px;border:1px solid #b7e2ba;background:#f3fbf3;border-radius:8px; }}
.video-cap {{ margin-bottom:8px;color:#1b5e20;font-weight:600;font-size:13.5px; }}
.post-video {{ max-width:100%;max-height:480px;display:block;margin-bottom:8px;background:#000;border-radius:6px; }}
.video-dl {{ color:#07c160;font-weight:600;font-size:13.5px;text-decoration:none; }}
.media-wrap {{ margin:6px 0 12px; }}
.fb-label {{ font-size:12px; color:#6b7280; margin-bottom:4px; }}
.fallback-media {{ max-width:480px; max-height:420px; border-radius:10px; display:block; cursor:zoom-in; border:1px dashed #d1d5db; opacity:.85; }}
.no-orig-note {{ font-size:12.5px; color:#92400e; background:#fffbeb; border:1px solid #fde68a; display:block; padding:6px 10px; border-radius:6px; margin-bottom:8px; }}
.post-foot {{ display:flex; justify-content:space-between; align-items:center; font-size:12px; color:#9ca3af; border-top:1px solid #f3f4f6; margin-top:12px; padding-top:9px; }}
.raw-link {{ color:#059669; text-decoration:none; font-size:13px; cursor:pointer; }}
#lightbox {{ display:none; position:fixed; inset:0; background:rgba(0,0,0,.88); z-index:1000; align-items:center; justify-content:center; flex-direction:column; cursor:zoom-out; }}
#lightbox img {{ max-width:94vw; max-height:86vh; object-fit:contain; border-radius:6px; }}
#lb-bar {{ margin-top:12px; }}
#lb-bar a {{ color:#fff; background:#07c160; padding:7px 16px; border-radius:8px; text-decoration:none; font-size:14px; }}
@media (max-width: 900px) {{ .sidebar {{ position:static; width:100%; height:auto; }} .main {{ margin-left:0; padding:16px; }} }}
</style>
</head>
<body>
<aside class="sidebar">
  <h1>{html.escape(owner)}的朋友圈</h1>
  <div class="sub">共 <b id="total-n">{len(posts)}</b> 条 · 当前显示 <b id="vis-n">{len(posts)}</b> 条</div>
  <input id="search" class="search-box" type="search" placeholder="搜索正文 / 位置 / 来源 / 日期…" oninput="applyFilter()">
  <div class="filter-btns">
    <button class="active" data-f="all">全部</button>
    <button data-f="media">有图帖</button>
    <button data-f="com">有文字</button>
    <button data-f="loc">有位置</button>
  </div>
  <div class="month-nav">{month_nav}</div>
</aside>
<div class="main">
  <div class="hero">
    <h1>{html.escape(owner)}的朋友圈存档</h1>
    <p>数量：{len(posts)} 条 ｜ 缓存原图文件：{total_orig_files} 个（覆盖 {posts_with_orig} 条）{f' ｜ 原视频 MP4：{total_videos} 个' if total_videos else ''} ｜ 位置信息：{loc_cnt} 条</p>
  </div>
  <div class="notice">配图优先展示从微信本地缓存解密提取的<strong>原始 JPG/PNG 图片文件</strong>（非截图裁剪，共 {total_orig_files} 个文件位于 <code>原图文件/</code>），点击图下方“下载原图文件”可直接另存原文件。其中 ≥1000px 高清原图 {hi_cnt} 个，其余为微信落盘的浏览尺寸或缩略尺寸原始 JPG（分辨率与分类如实标注在图下方）。{video_notice}{zip_link}{vzip_link}</div>
  {''.join(cards)}
</div>
<div id="lightbox"><img id="lb-img" src=""><div id="lb-bar"><a id="lb-dl" href="" download>下载原图文件</a></div></div>
<script>
let curFilter = 'all';
function applyFilter() {{
  const q = document.getElementById('search').value.trim().toLowerCase();
  let vis = 0;
  document.querySelectorAll('.post-card').forEach(c => {{
    let ok = true;
    if (q && !(c.dataset.search || '').includes(q) && !c.innerText.toLowerCase().includes(q)) ok = false;
    if (ok && curFilter === 'media' && !c.querySelector('.post-media')) ok = false;
    if (ok && curFilter === 'com' && !c.querySelector('.post-body p')) ok = false;
    if (ok && curFilter === 'loc' && !c.querySelector('.loc-badge')) ok = false;
    c.style.display = ok ? '' : 'none';
    if (ok) vis++;
  }});
  document.getElementById('vis-n').textContent = vis;
  document.querySelectorAll('.month-group').forEach(g => {{
    const anyVis = Array.from(g.querySelectorAll('.post-card')).some(c => c.style.display !== 'none');
    g.style.display = anyVis ? '' : 'none';
  }});
}}
document.getElementById('search').addEventListener('input', applyFilter);
document.querySelectorAll('.filter-btns button').forEach(btn => btn.addEventListener('click', () => {{
  curFilter = btn.dataset.f;
  document.querySelectorAll('.filter-btns button').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
  applyFilter();
}}));
// 图片路径只经 data-* HTML 属性传递，不拼进内联 JS 字符串，避免引号/实体解码导致脚本破坏
document.addEventListener('click', e => {{
  const lb = document.getElementById('lightbox');
  const el = e.target.closest && e.target.closest('[data-lightbox]');
  if (el) {{
    e.preventDefault();
    const src = el.dataset.lightbox;
    document.getElementById('lb-img').src = src;
    document.getElementById('lb-dl').href = src;
    lb.style.display = 'flex';
    return;
  }}
  if (e.target === lb || e.target.closest && e.target.closest('#lb-bar')) {{
    if (e.target.closest && e.target.closest('#lb-dl')) return;
    lb.style.display = 'none';
  }}
}});
document.addEventListener('keydown', e => {{ if (e.key === 'Escape') document.getElementById('lightbox').style.display = 'none'; }});
</script>
</body>
</html>'''
    html_path = os.path.join(out_dir, base_name + '.html')
    with open(html_path, 'w', encoding='utf-8') as f:
        f.write(html_str)

    missing = []
    for m in re.findall(r'(?:src|href)="([^"]+)"', html_str):
        m_clean = html.unescape(m)
        if m_clean.startswith(('http', '#', 'data:')) or not m_clean:
            continue
        if not any(os.path.exists(os.path.join(base, m_clean)) for base in (out_dir, archive_dir)):
            missing.append(m_clean)
    print(f'已生成：{html_path} / .md；缺失本地链接数：{len(missing)}')
    if missing:
        print('缺失链接示例：', missing[:10])
    return html_path, len(missing)


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--archive-dir', required=True)
    ap.add_argument('--owner', default=None)
    args = ap.parse_args()
    render(args.archive_dir, args.owner)
