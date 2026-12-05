# -*- coding: utf-8 -*-
"""通用工具函数模块。

提供路径处理、HTTP 请求、文件读写、下载、解压等基础功能。
"""

import os
import tarfile
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Union
from urllib.parse import urlsplit

import requests
from curl_cffi import requests as requests_cffi
from fake_useragent import UserAgent
from retrying import retry

from config import cfg2


import os
from pathlib import Path
from typing import Union

def ospath(path: str) -> Union[str, Path]:
    """处理 Windows 长路径（超过 260 字符时添加 \\?\ 前缀）。"""
    if os.name != "nt" or not cfg2.path_replace:
        return path
    abs_path = os.path.abspath(path)
    abs_path = abs_path.replace("/", "\\")
    if abs_path.startswith("\\\\?\\"):
        return abs_path if len(abs_path) >= 260 else Path(abs_path)
    if len(abs_path) >= 260:
        if abs_path.startswith("\\\\"):
            return "\\\\?\\UNC\\" + abs_path[2:]
        return "\\\\?\\" + abs_path
    return Path(abs_path)


def special_path(path: str) -> str:
    """替换文件名中的非法字符为全角字符。"""
    char_list = ["*", "|", ":", "?", "/", "<", ">", '"', "\\"]
    new_char_list = ["＊", "｜", "：", "？", "／", "＜", "＞", "＂", "＼"]
    for i in range(len(char_list)):
        path = path.replace(char_list[i], new_char_list[i])
    return path


def choose(text: str = "") -> bool:
    """询问用户是否继续（Y/n）。

    text 可以是预设键名（'exists', 'down'）或自定义提示文本。
    """
    if text == "exists":
        text = "The directory already exists!\nContinue? (Y/n): "
    elif text == "down":
        text = "是否下载，否则继续提取预览文档？ (Y/n): "
    elif text == "":
        text = "Continue? (Y/n): "
    try:
        user_input = input(text)
    except KeyboardInterrupt:
        exit()
    return user_input.lower() == "y"


def logw(t: str) -> None:
    """写入带时间戳的日志到 logs/ 目录。"""
    log = "[" + time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()) + "]: " + t + "\n"
    log_dir = "logs/"
    dirc = log_dir + time.strftime("%Y-%m-%d", time.localtime()) + ".log"
    if not os.path.isdir(log_dir):
        os.mkdir(log_dir)
    with open(ospath(dirc), "a", encoding="utf-8") as file:
        file.write(log)


_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36 Edg/150.0.0.0"
)

_DOC88_HOME = "https://www.doc88.com/"
_ACCEPT_NAVIGATE = (
    "text/html,application/xhtml+xml,application/xml;q=0.9,"
    "image/avif,image/webp,image/apng,*/*;q=0.8,"
    "application/signed-exchange;v=b3;q=0.7"
)
_ACCEPT_XHR = "application/json, text/javascript, */*; q=0.01"
_ACCEPT_LANGUAGE = "zh-CN,zh;q=0.9,en;q=0.8,en-GB;q=0.7,en-US;q=0.6"

try:
    _user_agent = UserAgent(platforms="desktop")
except Exception:
    # 数据加载失败时回退到固定 UA，避免影响程序启动
    _user_agent = None


def random_user_agent() -> str:
    """返回一个随机的桌面浏览器 User-Agent。"""
    if _user_agent is None:
        return _DEFAULT_USER_AGENT
    try:
        return _user_agent.random
    except Exception:
        return getattr(_user_agent, "fallback", _DEFAULT_USER_AGENT)


def ensure_user_agent() -> str:
    """确保 cfg2.user_agent 已持久化，缺失时随机生成并写回 config.json。"""
    user_agent = getattr(cfg2, "user_agent", "")
    if user_agent:
        return user_agent

    user_agent = random_user_agent()
    cfg2.user_agent = user_agent
    try:
        cfg2.save()
    except OSError as err:
        logw(f"保存 User-Agent 到 config.json 失败：{err}")
    else:
        print("已生成并保存随机 User-Agent 到 config.json。")
    return user_agent


def impersonate_for_user_agent(user_agent: str) -> str:
    """根据 User-Agent 选择 curl_cffi 的浏览器指纹，避免 UA 与指纹不一致。"""
    if "Edg/" in user_agent:
        # Edge 与 Chrome 同为 Chromium；使用新版 Chrome 指纹可支持 zstd 等新特性
        return "chrome"
    if "Firefox/" in user_agent:
        return "firefox"
    if (
        "Safari/" in user_agent
        and "Chrome/" not in user_agent
        and "Chromium/" not in user_agent
    ):
        return "safari"
    return "chrome"


def _client_hint_headers(user_agent: str) -> dict[str, str]:
    """根据 User-Agent 生成 Chromium 系浏览器的 Client Hints。"""
    platform = None
    if "Windows" in user_agent:
        platform = '"Windows"'
    elif "Macintosh" in user_agent or "Mac OS X" in user_agent:
        platform = '"macOS"'
    elif "CrOS" in user_agent:
        platform = '"Chrome OS"'
    elif "Linux" in user_agent or "X11" in user_agent:
        platform = '"Linux"'

    if "Edg/" in user_agent:
        version = user_agent.split("Edg/", 1)[1].split(".", 1)[0]
        brands = (
            f'"Chromium";v="{version}", "Not.A/Brand";v="24", '
            f'"Microsoft Edge";v="{version}"'
        )
    elif "OPR/" in user_agent:
        version = user_agent.split("OPR/", 1)[1].split(".", 1)[0]
        brands = (
            f'"Chromium";v="{version}", "Not.A/Brand";v="24", '
            f'"Opera";v="{version}"'
        )
    elif "Chrome/" in user_agent:
        version = user_agent.split("Chrome/", 1)[1].split(".", 1)[0]
        brands = (
            f'"Chromium";v="{version}", "Not.A/Brand";v="24", '
            f'"Google Chrome";v="{version}"'
        )
    else:
        # Firefox / Safari 不发送 Sec-CH-UA 系列请求头
        return {}

    hints = {"sec-ch-ua": brands, "sec-ch-ua-mobile": "?0"}
    if platform:
        hints["sec-ch-ua-platform"] = platform
    return hints


def _site_key(host: str) -> str:
    """返回用于判断同站点的简化主域名（例如 ebt244.doc88.com -> doc88.com）。"""
    parts = host.split(".")
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return host


def _origin_of(url: str) -> str:
    """返回 URL 的 origin（scheme://host[:port]）。"""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return ""
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return ""


def _sec_fetch_site(url: str, referer: str) -> str:
    """根据请求 URL 与 Referer 判断 Sec-Fetch-Site。"""
    if not referer:
        return "none"
    try:
        parsed = urlsplit(url)
        referer_parsed = urlsplit(referer)
    except ValueError:
        return "same-origin"
    host = parsed.hostname or ""
    referer_host = referer_parsed.hostname or ""
    if not host or not referer_host:
        return "same-origin"
    if parsed.scheme == referer_parsed.scheme and host == referer_host:
        return "same-origin"
    if (
        parsed.scheme == referer_parsed.scheme
        and _site_key(host) == _site_key(referer_host)
    ):
        return "same-site"
    return "cross-site"


def build_headers(
    *,
    url: str = "",
    profile: str = "navigate",
    cookie: dict | None = None,
    referer: bool | str = True,
    accept: str | None = None,
    content_type: str | None = None,
    origin: str | None = None,
) -> dict[str, str]:
    """构造接近真实浏览器的请求头。

    Args:
        url: 请求地址，用于判断 Sec-Fetch-Site。
        profile: 请求类型：``navigate``（页面导航）、``xhr``（Ajax/API）、
            ``fetch``（浏览器 fetch 跨域下载）或 ``simple``（简单请求）。
        cookie: 要携带的 Cookie 字典。
        referer: True 使用 doc88 首页，False 不发送，字符串则使用指定值。
        accept: 覆盖默认 Accept。
        content_type: 非空时添加 Content-Type。
        origin: 非空时添加 Origin。``fetch`` 模式未指定时自动使用 Referer 的 origin。

    Returns:
        构造好的请求头字典。
    """
    user_agent = getattr(cfg2, "user_agent", "") or random_user_agent()

    if referer is True:
        referer_url = _DOC88_HOME
    elif isinstance(referer, str) and referer:
        referer_url = referer
    else:
        referer_url = ""

    headers: dict[str, str] = {
        "User-Agent": user_agent,
        "Accept-Language": _ACCEPT_LANGUAGE,
    }
    headers.update(_client_hint_headers(user_agent))

    if referer_url:
        headers["Referer"] = referer_url

    if profile == "navigate":
        headers["Accept"] = accept or _ACCEPT_NAVIGATE
        headers["Sec-Fetch-Dest"] = "document"
        headers["Sec-Fetch-Mode"] = "navigate"
        headers["Sec-Fetch-Site"] = (
            _sec_fetch_site(url, referer_url) if referer_url else "none"
        )
        headers["Upgrade-Insecure-Requests"] = "1"
        headers["Cache-Control"] = "no-cache"
        headers["Pragma"] = "no-cache"
    elif profile == "xhr":
        headers["Accept"] = accept or _ACCEPT_XHR
        headers["X-Requested-With"] = "XMLHttpRequest"
        headers["Sec-Fetch-Dest"] = "empty"
        headers["Sec-Fetch-Mode"] = "cors"
        headers["Sec-Fetch-Site"] = (
            _sec_fetch_site(url, referer_url) if referer_url else "none"
        )
        headers["Cache-Control"] = "no-cache"
        headers["Pragma"] = "no-cache"
    elif profile == "fetch":
        # 浏览器 fetch 默认请求：Accept */*、CORS、无 Content-Type；Cookie 由调用方决定
        headers["Accept"] = accept or "*/*"
        headers["Sec-Fetch-Dest"] = "empty"
        headers["Sec-Fetch-Mode"] = "cors"
        headers["Sec-Fetch-Site"] = (
            _sec_fetch_site(url, referer_url) if referer_url else "none"
        )
        if not origin:
            origin = _origin_of(referer_url)
    else:
        headers["Accept"] = accept or "*/*"

    if origin:
        headers["Origin"] = origin
    if content_type:
        headers["Content-Type"] = content_type
    if cookie:
        headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookie.items())
    return headers


def get_request(
    url: str,
    referer: bool | str = True,
    cffi: bool = False,
    content_type: str | None = None,
    stream: bool = False,
    timeout: int = 30,
    cookie: dict | None = None,
    *,
    profile: str = "navigate",
    accept: str | None = None,
    origin: str | None = None,
    headers: dict | None = None,
) -> requests.Response:
    """发送 GET 请求，可选用 curl_cffi 模拟浏览器指纹。

    Args:
        url: 请求 URL。
        referer: True 使用 doc88 首页，False 不发送，字符串则使用指定值。
        cffi: 是否使用 curl_cffi 模拟与 UA 对应的浏览器指纹。
        content_type: Content-Type 头部的值，默认不发送。
        stream: 是否以流模式获取响应。
        timeout: 请求超时时间（秒）。
        cookie: 要携带的 Cookie 字典。
        profile: 请求头类型：``navigate``、``xhr``、``fetch`` 或 ``simple``。
        accept: 覆盖默认 Accept。
        origin: 非空时添加 Origin。
        headers: 额外的请求头，会覆盖同名默认头。

    Returns:
        requests.Response 或 curl_cffi 的 Response。
    """
    request_headers = build_headers(
        url=url,
        profile=profile,
        cookie=cookie,
        referer=referer,
        accept=accept,
        content_type=content_type,
        origin=origin,
    )
    if headers:
        request_headers.update(headers)
    if cffi:
        return requests_cffi.get(
            url,
            headers=request_headers,
            impersonate=impersonate_for_user_agent(request_headers["User-Agent"]),
            stream=stream,
            timeout=timeout,
        )
    return requests.get(
        url, headers=request_headers, stream=stream, timeout=timeout
    )


def write_file(data: bytes, path: str) -> None:
    """以二进制模式写入文件。"""
    with open(ospath(path), "wb") as f:
        f.write(data)


def writes_file(data: str, path: str) -> None:
    """以文本模式写入文件。"""
    with open(ospath(path), "w", encoding="utf-8") as f:
        f.write(data)


def atomic_writes_file(data: str, path: str) -> None:
    """原子地写入文本文件。

    先写入同目录下的临时文件，再用 ``os.replace`` 覆盖目标文件，
    避免并发写入时其他线程/进程读到只写了一半的内容。
    """
    target = str(ospath(path))
    directory = os.path.dirname(target) or "."
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".tmp-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
            f.flush()
        # Windows 上目标文件正被其他线程/进程读取时，os.replace 可能抛出
        # PermissionError，短暂重试等待读取结束即可。
        for attempt in range(10):
            try:
                os.replace(tmp_path, target)
                return
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.01 * (attempt + 1))
    except BaseException:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise


def read_file(path: str) -> str:
    """以文本模式读取文件全部内容。

    文件可能正被 ``atomic_writes_file`` 原子替换，Windows 上偶尔会因
    共享冲突抛出 ``PermissionError``，此处做短暂重试。
    """
    target = ospath(path)
    for attempt in range(10):
        try:
            with open(target, "r", encoding="utf-8") as file:
                return file.read()
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.01 * (attempt + 1))
    raise AssertionError("unreachable")


def load_file(path: str) -> bytes:
    """以二进制模式读取文件全部内容。"""
    with open(ospath(path), "rb") as file:
        return file.read()


@retry(stop_max_attempt_number=3, wait_fixed=500)
def download(url: str, filepath: str) -> None:
    """下载文件（含重试机制）。

    doc88 的 EBT 文件使用网页端 ``fetch(..., {mode: "cors",
    credentials: "omit"})`` 的请求特征；GitHub 等外部资源则使用简单请求头。
    """
    host = urlsplit(url).hostname or ""
    is_doc88 = (
        host == "doc88.com"
        or host.endswith(".doc88.com")
        or host == "doc88.piglin.eu.org"
        or host.endswith(".doc88.piglin.eu.org")
    )
    if is_doc88:
        response = get_request(
            url,
            referer=True,
            profile="fetch",
            accept="*/*",
        )
    else:
        response = get_request(
            url,
            referer=False,
            profile="simple",
            accept="*/*",
        )
    write_file(response.content, filepath)


def extract(file_path: str, topath: str) -> None:
    """解压 zip 或 tar.gz 文件到指定目录。"""
    if file_path.endswith(".zip"):
        with zipfile.ZipFile(file_path, "r") as f:
            f.extractall(topath)
    elif file_path.endswith(".tar.gz") or file_path.endswith(".tgz"):
        with tarfile.open(file_path, "r:*") as tar:
            tar.extractall(path=topath)
    else:
        raise ValueError("Unsupported archive format: " + file_path)


def input_break() -> None:
    """等待用户按回车后退出。"""
    try:
        input("按回车键退出...")
    except KeyboardInterrupt:
        exit()


class GitHubRelease:
    """从 GitHub API 获取最新 release 信息。"""

    def __init__(self, repo: str, n: int = -1) -> None:
        self.releases: dict[str, str] = {}
        version_info = get_request(
            f"https://api.github.com/repos/{repo}/releases/latest",
            referer=False,
            profile="simple",
            accept="application/vnd.github+json",
        ).json()
        self.latest_version: str = version_info["tag_name"]
        if n != -1:
            self.download_url: str = version_info["assets"][n]["browser_download_url"]
            self.name: str = version_info["assets"][n]["name"]
        else:
            for i in range(len(version_info["assets"])):
                asset = version_info["assets"][i]
                self.releases[asset["name"]] = asset["browser_download_url"]
