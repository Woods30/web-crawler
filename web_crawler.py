#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
增强型网页内容和附件爬取脚本 (基于Playwright)
支持JavaScript渲染、iframe递归处理、a标签附件下载
"""

import os
import re
import sys
from pathlib import Path
from urllib.parse import urljoin, urlparse, unquote
import asyncio
import time
import mimetypes
import hashlib
import aiohttp
from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeout

# 配置
PAGE_LOAD_TIMEOUT = 60000  # 页面加载超时(毫秒)
NAVIGATION_TIMEOUT = 30000  # 导航超时(毫秒)
WAIT_AFTER_LOAD = 5  # 页面加载后等待时间(秒) - 增加等待时间
DELAY_BETWEEN_URLS = 2  # URL之间延迟(秒)
DEBUG_MODE = True  # 调试模式：显示所有网络请求

# 附件文件扩展名（仅下载这些格式）
ATTACHMENT_EXTENSIONS = {
    ".pdf",
    ".doc",
    ".docx",
    ".xls",
    ".xlsx",
    ".ppt",
    ".pptx",
    ".zip",
    ".rar",
    ".7z",
    ".tar",
    ".gz",
    ".bz2",
    ".txt",
    ".csv",
}

# 附件Content-Type（仅下载这些类型）
ATTACHMENT_CONTENT_TYPES = {
    "application/pdf",
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.ms-powerpoint",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/zip",
    "application/x-rar-compressed",
    "application/x-7z-compressed",
    "application/x-tar",
    "application/gzip",
    "application/x-bzip2",
    "text/plain",
    "text/csv",
}

# 排除的资源类型（优化性能）
EXCLUDED_RESOURCE_TYPES = {"font", "stylesheet", "media"}


def safe_filename(filename):
    """生成安全的文件名"""
    illegal_chars = r'[<>:"/\\|?*\x00-\x1f]'
    safe_name = re.sub(illegal_chars, "_", filename)
    safe_name = safe_name.strip(". ")
    if len(safe_name) > 200:
        name, ext = os.path.splitext(safe_name)
        safe_name = name[: 200 - len(ext)] + ext
    return safe_name if safe_name else "unnamed"


def get_filename_from_response(url, content_type, headers):
    """从响应信息获取文件名"""
    filename = None

    # 1. 尝试从Content-Disposition获取
    content_disp = headers.get("content-disposition", "")
    if content_disp:
        matches = re.findall(
            r'filename[^;=\n]*=["\']?([^"\';]+)', content_disp, re.IGNORECASE
        )
        if matches:
            filename = unquote(matches[0])

    # 2. 尝试从URL获取
    if not filename:
        parsed = urlparse(url)
        path = unquote(parsed.path)
        filename = os.path.basename(path)

    # 3. 如果没有扩展名，从content-type推断
    if not filename or "." not in filename:
        if content_type:
            ext = mimetypes.guess_extension(content_type.split(";")[0].strip())
            if ext:
                if filename:
                    filename = filename + ext
                else:
                    filename = f"file{ext}"

    if not filename or filename == "":
        filename = "unnamed_file"

    return safe_filename(filename)


def is_attachment_by_url(url):
    """根据URL路径判断是否是附件"""
    parsed = urlparse(url)
    path = parsed.path.lower()
    return any(path.endswith(ext) for ext in ATTACHMENT_EXTENSIONS)


def is_attachment_by_content_type(content_type):
    """根据Content-Type判断是否是附件"""
    if not content_type:
        return False

    content_type = content_type.split(";")[0].strip().lower()

    # 明确的附件类型
    if content_type in ATTACHMENT_CONTENT_TYPES:
        return True

    # 通配符匹配
    if content_type.startswith("application/"):
        # 只允许特定的application类型
        excluded = {
            "application/json",
            "application/javascript",
            "application/x-javascript",
            "application/ld+json",
            "application/xml",
            "application/xhtml+xml",
        }
        if content_type not in excluded:
            return True

    # 允许text/plain和text/csv
    if content_type in {"text/plain", "text/csv"}:
        return True

    return False


def get_url_hash(url):
    """生成URL的hash值，用于去重"""
    return hashlib.md5(url.encode()).hexdigest()[:12]


class AttachmentCollector:
    """附件收集器"""

    def __init__(self, output_dir):
        self.output_dir = output_dir
        self.attachments_dir = output_dir / "attachments"
        self.attachments_dir.mkdir(exist_ok=True)
        self.downloaded = {}  # URL -> 文件路径映射
        self.download_count = 0
        self.request_count = 0
        self.filtered_count = 0

    async def handle_response(self, response):
        """处理响应，检测并下载附件"""
        try:
            url = response.url
            status = response.status

            self.request_count += 1

            # 只处理成功的请求
            if status < 200 or status >= 300:
                if DEBUG_MODE:
                    print(f"    [跳过] {url[:80]} (状态码: {status})")
                return

            # 检查是否已下载
            if url in self.downloaded:
                return

            # 获取Content-Type
            content_type = response.headers.get("content-type", "")

            if DEBUG_MODE:
                print(f"    [请求] {url[:80]}")
                print(f"           Content-Type: {content_type}")

            # 判断是否是附件
            is_att_by_url = is_attachment_by_url(url)
            is_att_by_ct = is_attachment_by_content_type(content_type)

            if DEBUG_MODE:
                print(
                    f"           URL判断: {'✓' if is_att_by_url else '✗'}, Content-Type判断: {'✓' if is_att_by_ct else '✗'}"
                )

            if not (is_att_by_url or is_att_by_ct):
                self.filtered_count += 1
                if DEBUG_MODE:
                    print(f"           => 已过滤（非目标附件）")
                return

            # 下载附件
            print(f"    [下载中] {url[:80]}")
            try:
                body = await response.body()

                # 生成文件名
                filename = get_filename_from_response(
                    url, content_type, response.headers
                )
                save_path = self.attachments_dir / filename

                # 如果文件已存在，添加hash后缀
                if save_path.exists():
                    name, ext = os.path.splitext(filename)
                    url_hash = get_url_hash(url)
                    filename = f"{name}_{url_hash}{ext}"
                    save_path = self.attachments_dir / filename

                # 保存文件
                with open(save_path, "wb") as f:
                    f.write(body)

                self.downloaded[url] = save_path
                self.download_count += 1
                print(f"    ✓ 附件已保存: {filename} ({len(body)} bytes)")

            except Exception as e:
                print(f"    ✗ 下载附件失败: {url[:100]}")
                print(f"      错误: {str(e)}")

        except Exception as e:
            # 静默处理错误，避免中断主流程
            if DEBUG_MODE:
                print(f"    [错误] 处理响应时出错: {str(e)}")


async def download_attachment_from_url(url, attachments_dir, session_cookies=None):
    """直接从URL下载附件"""
    import aiohttp
    from urllib.parse import urlparse

    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "*/*",
        }

        # 创建cookie jar
        jar = aiohttp.CookieJar()

        # 添加cookies（如果有）
        if session_cookies:
            parsed_url = urlparse(url)
            domain = parsed_url.netloc
            for cookie in session_cookies:
                # 构造cookie字典，兼容aiohttp的要求
                cookie_dict = {
                    "domain": cookie.get("domain", domain),
                    "path": cookie.get("path", "/"),
                    "secure": cookie.get("secure", False),
                    "expires": cookie.get("expires"),
                }
                # 只保留非None的值
                cookie_dict = {k: v for k, v in cookie_dict.items() if v is not None}

                try:
                    jar.update_cookies(
                        {cookie["name"]: cookie["value"]}, response_url=aiohttp.URL(url)
                    )
                except:
                    # 如果cookie添加失败，继续处理其他cookie
                    pass

        async with aiohttp.ClientSession(cookie_jar=jar) as session:
            async with session.get(
                url, headers=headers, timeout=30, allow_redirects=True
            ) as response:
                if response.status == 200:
                    content_type = response.headers.get("content-type", "").lower()
                    content = await response.read()

                    # 检查是否是HTML（可能是跳转页面，不是真正的附件）
                    if "text/html" in content_type and len(content) > 10000:
                        # 可能是HTML页面，不是附件
                        if DEBUG_MODE:
                            print(f"          跳过: 返回的是HTML页面，不是附件")
                        return False, None, 0

                    # 判断是否是目标附件格式
                    is_target_attachment = False

                    # 方式1: 根据Content-Type判断
                    if is_attachment_by_content_type(content_type):
                        is_target_attachment = True

                    # 方式2: 根据URL判断
                    if is_attachment_by_url(url):
                        is_target_attachment = True

                    # 方式3: 根据Content-Disposition判断
                    content_disp = response.headers.get(
                        "content-disposition", ""
                    ).lower()
                    if "attachment" in content_disp or "filename" in content_disp:
                        # 进一步检查文件名扩展名
                        filename_match = re.findall(
                            r'filename[^;=\n]*=["\']?([^"\';]+)',
                            content_disp,
                            re.IGNORECASE,
                        )
                        if filename_match:
                            temp_filename = unquote(filename_match[0])
                            if is_attachment_by_url(temp_filename):
                                is_target_attachment = True

                    if not is_target_attachment:
                        if DEBUG_MODE:
                            print(
                                f"          跳过: 非目标附件格式 (Content-Type: {content_type})"
                            )
                        return False, None, 0

                    # 生成文件名
                    filename = get_filename_from_response(
                        url, content_type, response.headers
                    )
                    save_path = attachments_dir / filename

                    # 如果文件已存在，添加hash后缀
                    if save_path.exists():
                        name, ext = os.path.splitext(filename)
                        url_hash = get_url_hash(url)
                        filename = f"{name}_{url_hash}{ext}"
                        save_path = attachments_dir / filename

                    # 保存文件
                    with open(save_path, "wb") as f:
                        f.write(content)

                    return True, filename, len(content)
                else:
                    if DEBUG_MODE:
                        print(f"          HTTP错误: {response.status}")
                    return False, None, 0

    except Exception as e:
        if DEBUG_MODE:
            print(f"          下载异常: {str(e)}")
        import traceback

        if DEBUG_MODE:
            traceback.print_exc()
        return False, None, 0

    return False, None, 0


async def find_and_download_attachments_from_links(page, attachments_dir):
    """查找页面中所有a标签的附件链接并下载"""
    try:
        # 获取所有a标签的href和完整信息
        links = await page.evaluate(
            """() => {
            const results = [];
            const links = document.querySelectorAll('a[href]');
            links.forEach((link) => {
                const href = link.href;
                const text = link.textContent.trim();
                const title = link.getAttribute('title') || '';
                const download = link.getAttribute('download') || '';

                if (href && href.startsWith('http')) {
                    results.push({
                        text: text,
                        href: href,
                        title: title,
                        download: download
                    });
                }
            });
            return results;
        }"""
        )

        # 附件关键词（用于识别可能的附件链接）
        attachment_keywords = [
            "附件",
            "下载",
            "download",
            "报名表",
            "一览表",
            "简章",
            "公告",
            "通知",
            "文件",
            "表格",
            "文档",
            "attachment",
            "file",
            "doc",
            "form",
        ]

        # 过滤出附件链接
        attachment_links = []
        for link in links:
            href = link["href"]
            text = link["text"].lower()
            title = link["title"].lower()
            has_download_attr = bool(link["download"])

            # 方式1: 根据URL扩展名判断
            if is_attachment_by_url(href):
                attachment_links.append(link)
                continue

            # 方式2: 包含download属性
            if has_download_attr:
                attachment_links.append(link)
                continue

            # 方式3: 链接文本或title包含附件关键词
            if any(kw in text or kw in title for kw in attachment_keywords):
                # 进一步检查URL是否可能指向附件
                # 包含常见附件路径模式
                url_lower = href.lower()
                if any(
                    pattern in url_lower
                    for pattern in [
                        "/upload/",
                        "/file/",
                        "/attachment/",
                        "/download/",
                        "/files/",
                        "/doc/",
                        "/document/",
                        "newsdetail",
                    ]
                ):
                    attachment_links.append(link)

        if attachment_links:
            print(f"\n  === 从a标签发现 {len(attachment_links)} 个可能的附件链接 ===")

            # 获取页面cookies
            cookies = await page.context.cookies()

            download_count = 0
            for idx, link in enumerate(attachment_links, 1):
                print(
                    f"    [{idx}/{len(attachment_links)}] {link['text'][:50] if link['text'] else '(无标题)'}"
                )
                print(f"        URL: {link['href'][:100]}")

                success, filename, size = await download_attachment_from_url(
                    link["href"], attachments_dir, cookies
                )

                if success:
                    print(f"        ✓ 已下载: {filename} ({size} bytes)")
                    download_count += 1
                else:
                    print(f"        ✗ 下载失败或非附件格式")

                # 避免请求过快
                await asyncio.sleep(0.5)

            return download_count
        else:
            print(f"  未在a标签中发现附件链接")
            return 0

    except Exception as e:
        print(f"  ⚠ 处理a标签链接时出错: {str(e)}")
        import traceback

        traceback.print_exc()
        return 0


async def crawl_page_content(
    page, output_dir, base_url, is_iframe=False, iframe_id=None
):
    """爬取页面内容（可以是主页面或iframe）"""
    prefix = f"    [iframe-{iframe_id}] " if is_iframe else "  "

    try:
        # 创建附件收集器
        if is_iframe:
            attachments_dir = output_dir / "iframes" / f"iframe_{iframe_id}_attachments"
            attachments_dir.mkdir(parents=True, exist_ok=True)
        else:
            attachments_dir = output_dir / "attachments"
            attachments_dir.mkdir(exist_ok=True)

        collector = AttachmentCollector(output_dir)
        collector.attachments_dir = attachments_dir

        # 监听响应
        page.on(
            "response",
            lambda response: asyncio.create_task(collector.handle_response(response)),
        )

        if not is_iframe:
            # 主页面：加载和等待
            print(f"{prefix}加载页面...")
            try:
                await page.goto(
                    base_url, wait_until="networkidle", timeout=PAGE_LOAD_TIMEOUT
                )
            except PlaywrightTimeout:
                print(f"{prefix}警告: 页面加载超时，继续处理...")
                await page.goto(
                    base_url, wait_until="domcontentloaded", timeout=PAGE_LOAD_TIMEOUT
                )

            await asyncio.sleep(WAIT_AFTER_LOAD)

            # 滚动页面
            try:
                await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                await asyncio.sleep(1)
                await page.evaluate("window.scrollTo(0, 0)")
                await asyncio.sleep(1)
            except:
                pass

        # 保存HTML
        html_content = await page.content()
        if is_iframe:
            html_file = output_dir / "iframes" / f"iframe_{iframe_id}.html"
        else:
            html_file = output_dir / "page.html"

        html_file.parent.mkdir(parents=True, exist_ok=True)
        with open(html_file, "w", encoding="utf-8") as f:
            f.write(html_content)
        print(f"{prefix}✓ HTML已保存: {html_file.name}")

        # 从a标签下载附件
        link_download_count = await find_and_download_attachments_from_links(
            page, attachments_dir
        )

        # 尝试点击元素触发下载
        click_download_count = await click_and_download_attachments(
            page, attachments_dir
        )

        # 统计
        total_downloads = (
            collector.download_count + link_download_count + click_download_count
        )

        print(f"\n{prefix}=== 统计信息 ===")
        print(f"{prefix}总请求数: {collector.request_count}")
        print(f"{prefix}已过滤: {collector.filtered_count}")
        print(f"{prefix}网络监听下载: {collector.download_count}")
        print(f"{prefix}a标签下载: {link_download_count}")
        print(f"{prefix}点击下载: {click_download_count}")
        print(f"{prefix}总下载数: {total_downloads}")

        return total_downloads

    except Exception as e:
        print(f"{prefix}✗ 处理失败: {str(e)}")
        return 0


async def click_and_download_attachments(page, attachments_dir):
    """尝试点击页面中的附件元素触发下载"""
    try:
        # 查找所有可能的附件元素（包括span、div等非a标签）
        attachment_elements = await page.evaluate(
            """() => {
            const results = [];
            const allElements = document.querySelectorAll('*');
            const keywords = ['附件', '下载', 'download', '报名表', '一览表', '简章'];

            allElements.forEach((el, idx) => {
                const text = el.textContent.trim();
                const tagName = el.tagName.toLowerCase();

                // 检查是否包含附件关键词
                if (keywords.some(kw => text.includes(kw))) {
                    // 检查文本长度，避免匹配整个页面
                    if (text.length < 100) {
                        results.push({
                            index: idx,
                            text: text,
                            tagName: tagName,
                            className: el.className,
                            onclick: el.onclick ? 'has_onclick' : ''
                        });
                    }
                }
            });
            return results;
        }"""
        )

        if not attachment_elements:
            return 0

        print(f"\n  === 发现 {len(attachment_elements)} 个可能的附件元素 ===")

        download_count = 0
        cookies = await page.context.cookies()

        # 监听新打开的下载
        downloaded_files = []

        async def handle_download(download):
            try:
                filename = download.suggested_filename
                save_path = attachments_dir / filename

                # 如果是目标格式
                if is_attachment_by_url(filename):
                    await download.save_as(save_path)
                    downloaded_files.append(filename)
                    print(f"        ✓ 下载完成: {filename}")
                    return True
            except Exception as e:
                print(f"        ✗ 下载失败: {str(e)}")
            return False

        page.on("download", handle_download)

        for idx, elem in enumerate(attachment_elements, 1):
            try:
                print(f"    [{idx}] {elem['text'][:50]} ({elem['tagName']})")

                # 尝试点击元素
                await page.evaluate(
                    f"""() => {{
                    const allElements = document.querySelectorAll('*');
                    const el = allElements[{elem['index']}];
                    if (el) {{
                        el.click();
                    }}
                }}"""
                )

                # 等待可能的下载
                await asyncio.sleep(1)

            except Exception as e:
                if DEBUG_MODE:
                    print(f"        点击失败: {str(e)}")

        # 检查是否通过点击下载了文件
        if downloaded_files:
            print(f"\n  通过点击下载了 {len(downloaded_files)} 个附件")
            download_count = len(downloaded_files)

        return download_count

    except Exception as e:
        print(f"  ⚠ 点击下载时出错: {str(e)}")
        return 0
    """查找并点击所有可能的下载链接"""
    try:
        # 获取所有链接
        links = await page.evaluate(
            """() => {
            const results = [];
            const links = document.querySelectorAll('a[href]');
            links.forEach((link, index) => {
                const text = link.textContent.trim();
                const href = link.href;
                results.push({
                    index: index,
                    text: text,
                    href: href
                });
            });
            return results;
        }"""
        )

        # 查找可能的下载链接
        download_keywords = [
            "下载",
            "附件",
            "查看",
            "点击",
            "download",
            "文件",
            "报名表",
            "公告",
            "简章",
            "通知",
            "文档",
        ]

        download_links = []
        for link in links:
            text = link["text"].lower()
            href = link["href"].lower()

            # 检查是否包含下载关键词或附件扩展名
            if any(kw in text or kw in href for kw in download_keywords):
                if is_attachment_by_url(link["href"]) or any(
                    ext in href for ext in [".pdf", ".doc", ".xls", ".zip", ".rar"]
                ):
                    download_links.append(link)

        if download_links:
            print(f"\n  发现 {len(download_links)} 个可能的下载链接:")
            for idx, link in enumerate(download_links, 1):
                print(f"    [{idx}] {link['text'][:50]} -> {link['href'][:80]}")

            # 点击每个下载链接
            print(f"\n  开始点击下载链接...")
            for idx, link in enumerate(download_links, 1):
                try:
                    print(
                        f"    [{idx}/{len(download_links)}] 点击: {link['text'][:50]}"
                    )

                    # 使用JavaScript点击链接（避免页面跳转）
                    await page.evaluate(
                        f"""() => {{
                        const links = document.querySelectorAll('a[href]');
                        const link = links[{link['index']}];
                        if (link) {{
                            // 如果是直接链接到文件，触发下载
                            const href = link.href;
                            if (href) {{
                                fetch(href).then(response => {{
                                    // 下载会被response监听器捕获
                                }}).catch(e => console.log(e));
                            }}
                        }}
                    }}"""
                    )

                    # 等待下载开始
                    await asyncio.sleep(1)

                except Exception as e:
                    print(f"      ⚠ 点击失败: {str(e)}")

            # 额外等待下载完成
            print(f"    等待下载完成...")
            await asyncio.sleep(3)
        else:
            print(f"  未发现明显的下载链接")

    except Exception as e:
        print(f"  ⚠ 查找下载链接时出错: {str(e)}")


async def crawl_url(url, output_dir, browser):
    """爬取单个URL"""
    print(f"\n正在处理: {url}")

    context = None
    page = None

    try:
        # 创建浏览器上下文
        context = await browser.new_context(
            viewport={"width": 1920, "height": 1080},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        )

        # 设置超时
        context.set_default_timeout(NAVIGATION_TIMEOUT)

        page = await context.new_page()

        # 爬取主页面内容
        main_downloads = await crawl_page_content(
            page, output_dir, url, is_iframe=False
        )

        # 保存截图
        try:
            screenshot_file = output_dir / "screenshot.png"
            await page.screenshot(path=str(screenshot_file), full_page=True)
            print(f"  ✓ 截图已保存: {screenshot_file.name}")
        except:
            print("  ⚠ 截图保存失败")

        # 处理iframe
        print(f"\n  === 检查iframe ===")
        iframes = page.frames[1:]  # 跳过主frame

        if iframes:
            print(f"  发现 {len(iframes)} 个iframe，开始处理...")
            iframe_dir = output_dir / "iframes"
            iframe_dir.mkdir(exist_ok=True)

            total_iframe_downloads = 0

            for idx, iframe in enumerate(iframes, 1):
                try:
                    iframe_url = iframe.url
                    if iframe_url and iframe_url != "about:blank":
                        print(f"\n  [{idx}/{len(iframes)}] iframe URL: {iframe_url}")

                        # 保存iframe URL
                        url_file = iframe_dir / f"iframe_{idx}_url.txt"
                        with open(url_file, "w", encoding="utf-8") as f:
                            f.write(iframe_url)

                        # 爬取iframe内容
                        iframe_downloads = await crawl_page_content(
                            iframe,
                            output_dir,
                            iframe_url,
                            is_iframe=True,
                            iframe_id=idx,
                        )

                        total_iframe_downloads += iframe_downloads

                except Exception as e:
                    print(f"    [iframe-{idx}] ✗ 处理失败: {str(e)}")

            print(f"\n  ✓ iframe处理完成，共下载 {total_iframe_downloads} 个附件")
        else:
            print(f"  未发现iframe")

        # 提取所有链接
        try:
            links = await page.evaluate(
                """() => {
                const urls = new Set();
                document.querySelectorAll('a[href]').forEach(a => urls.add(a.href));
                document.querySelectorAll('img[src]').forEach(img => urls.add(img.src));
                document.querySelectorAll('[src], [href]').forEach(el => {
                    const src = el.src || el.href;
                    if (src) urls.add(src);
                });
                return Array.from(urls);
            }"""
            )

            links_file = output_dir / "links.txt"
            with open(links_file, "w", encoding="utf-8") as f:
                for link in links:
                    if link.startswith("http"):
                        f.write(link + "\n")
            print(f"\n  ✓ 链接列表已保存: {len(links)} 个链接")
        except:
            pass

        return True

    except Exception as e:
        print(f"  ✗ 处理失败: {str(e)}")
        import traceback

        traceback.print_exc()
        return False

    finally:
        # 清理资源
        if page:
            await page.close()
        if context:
            await context.close()


async def main():
    """主函数"""
    # 检查命令行参数
    if len(sys.argv) < 2:
        print("用法: python crawler.py <urls.txt> [output_dir]")
        print("  urls.txt: 包含URL列表的文本文件(每行一个URL)")
        print("  output_dir: 输出目录(可选，默认为'output')")
        print("\n安装依赖:")
        print("  pip install playwright aiohttp")
        print("  playwright install chromium")
        sys.exit(1)

    urls_file = sys.argv[1]
    output_base = Path(sys.argv[2] if len(sys.argv) > 2 else "output")

    # 检查输入文件
    if not os.path.exists(urls_file):
        print(f"错误: 文件不存在 - {urls_file}")
        sys.exit(1)

    # 读取URL列表
    print(f"读取URL列表: {urls_file}")
    with open(urls_file, "r", encoding="utf-8") as f:
        urls = [line.strip() for line in f if line.strip() and not line.startswith("#")]

    if not urls:
        print("错误: 没有找到有效的URL")
        sys.exit(1)

    print(f"共找到 {len(urls)} 个URL\n")

    # 创建输出目录
    output_base.mkdir(exist_ok=True)

    # 启动Playwright
    print("初始化浏览器...")
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True, args=["--no-sandbox", "--disable-setuid-sandbox"]
        )

        print("浏览器已启动\n")

        # 处理每个URL
        success_count = 0
        for idx, url in enumerate(urls, 1):
            # 创建对应编号的目录
            output_dir = output_base / f"{idx:04d}"
            output_dir.mkdir(exist_ok=True)

            # 保存URL信息
            with open(output_dir / "url.txt", "w", encoding="utf-8") as f:
                f.write(url)

            print(f"\n{'='*70}")
            print(f"[{idx}/{len(urls)}]")

            # 爬取URL
            if await crawl_url(url, output_dir, browser):
                success_count += 1

            # 避免请求过快
            if idx < len(urls):
                await asyncio.sleep(DELAY_BETWEEN_URLS)

        # 关闭浏览器
        await browser.close()

        # 总结
        print(f"\n{'='*70}")
        print(f"爬取完成!")
        print(f"成功: {success_count}/{len(urls)}")
        print(f"输出目录: {output_base.absolute()}")


if __name__ == "__main__":
    # Windows系统需要设置事件循环策略
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

    asyncio.run(main())
