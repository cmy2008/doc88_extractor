# -*- coding: utf-8 -*-
"""DOC88 文档提取工具 — 主入口模块。

功能流程：
  输入 URL/ID/m_main 数据 → 下载 SWF 资源 → 转换为 PDF（可选 SVG 中转）。
"""

import sys
import os

# 设置程序目录
if getattr(sys, 'frozen', False):
    app_dir = os.path.dirname(sys.executable)
else:
    app_dir = os.path.dirname(os.path.abspath(__file__))
os.chdir(app_dir)

import gc  # noqa: E402
import json  # noqa: E402
import re  # noqa: E402
import shutil  # noqa: E402
import subprocess  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
from concurrent.futures import ThreadPoolExecutor  # noqa: E402
from coder import decode, encode, key2  # noqa: E402
from compressor import make_swf  # noqa: E402
from swf_resize import swf_resize  # noqa: E402
from config import Config, cfg2  # noqa: E402
from ebt_import import build_cfg, import_ebt, import_xml  # noqa: E402
from gen_cfg import GenConfig, ph_cache_name, pk_cache_name  # noqa: E402
from get_more import GetMore  # noqa: E402
from updater import Update  # noqa: E402
from xml.parsers.expat import ExpatError
from login import main as login  # noqa: E402
from utils import (  # noqa: E402
    atomic_writes_file,
    choose,
    download,
    ensure_user_agent,
    get_request,
    logw,
    ospath,
    read_file,
    special_path,
    write_file,
)

# ---------------------------------------------------------------------------
# 全局变量
# ---------------------------------------------------------------------------
_DEBUG = False
_DOC88_DOMAIN = "doc88.com"
_DOC88_HOME = f"https://www.{_DOC88_DOMAIN}/"
_CDN_DOMAIN = "doc88.piglin.eu.org"
_API_DOCINFO = "doc.php?act=info&p_code="
_RESIZE_SWF = True


# ---------------------------------------------------------------------------
# Cookie 管理
# ---------------------------------------------------------------------------

def load_cookie(path: str = "cookie.txt") -> dict:
    """读取 cookie 文件"""
    try:
        raw = read_file(path)
    except OSError:
        return {}

    try:
        data = json.loads(decode(raw))
    except (TypeError, ValueError):
        if choose("cookie.txt 无效，是否删除并重新获取？ (Y/n): "):
            os.remove(path)
            cookie = get_cookie()
            save_cookie(cookie)
            return cookie
        return {}
    if isinstance(data, dict):
        return data
    return {}


def save_cookie(cookie: dict, path: str = "cookie.txt") -> None:
    """使用 base 变体 1 加密保存 cookie 文件。"""
    atomic_writes_file(encode(json.dumps(cookie)), path)


def get_cookie(cookie: dict | None = None) -> dict:
    """携带已有 Cookie 请求 doc88 首页，返回响应中新增/变更的 Cookie。"""
    response = get_request(
        _DOC88_HOME, referer=True, cffi=True, cookie=cookie
    )
    if response.status_code != 200:
        raise RuntimeError(f"HTTP {response.status_code}")
    return response.cookies.get_dict()


def refresh_cookie(retries: int = 3) -> bool:
    """携带已有 Cookie 请求 doc88 首页，并按需加密更新 cookie.txt。

    保留已有 Cookie（例如手动填写的 JSESSIONID），同名项以新值为准。
    若响应未返回 Cookie，或返回的 Cookie 与已有内容一致，则跳过写入。
    请求失败时最多重试 ``retries`` 次，仍失败则提示用户并继续运行。

    Returns:
        请求是否成功（无变化时也视为成功）。
    """
    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            cookie = load_cookie()
            new_cookies = get_cookie(cookie)
            if not new_cookies:
                print("响应中未包含 Cookie，保持现有 Cookie 不变。")
                return True
            merged = dict(cookie)
            merged.update(new_cookies)
            if merged == cookie:
                print("Cookie 无变化，跳过更新。")
                return True
            save_cookie(merged)
            print(f"已更新 Cookie（本次获取 {len(new_cookies)} 项）。")
            return True
        except Exception as err:
            last_error = err
            logw(f"获取 Cookie 失败（第 {attempt}/{retries} 次）：{err}")
            if attempt < retries:
                time.sleep(1)
    print(f"警告：获取 Cookie 失败（已重试 {retries} 次）：{last_error}")
    print("将继续使用已有 Cookie（如有）运行。")
    return False


# ---------------------------------------------------------------------------
# URL 解析
# ---------------------------------------------------------------------------

def get_main_from_url(url: str, way: int = 1) -> dict | bool:
    """从 doc88 页面 URL 提取文档配置数据。

    Returns:
        配置字典，或 False（WAF 检测且用户拒绝使用 CDN）。
    """
    if url.find(f"{_DOC88_DOMAIN}/p-") == -1 and url.find(f"{_CDN_DOMAIN}/p-") == -1:
        raise Exception("Invalid URL!")
    # 加载 cookie.txt
    cookie = load_cookie()
    # 方法 1
    if way == 1:
        try:
            p_code = url.split("/p-")[1].split(".html")[0]
            if p_code.isdigit():
                return get_main_from_xml(p_code, cookie)
            else:
                return get_main_from_url(url,2)
        except (KeyError, TypeError, ExpatError, Exception) as e:
            print("方法 1 获取失败，切换至方法 2...", e)
            return get_main_from_url(url,2)
    # 方法 2
    elif way == 2:
        reponse = get_request(url, referer=True, cffi=True, cookie=cookie)
        if reponse.status_code == 404:
            raise Exception("404 Not found!")
        content = reponse.text
        if re.search("网络环境安全验证", content):
            print("WAF detected!")
            if choose("Do you want to use CDN?(Y/n): "):
                url = f"https://{_CDN_DOMAIN}{url.split(_DOC88_DOMAIN)[1]}"
                return get_main_from_url(url, 2)
            return False
        encode_data = re.findall(r'm_main\.init\(\s*"((?:[^"\\]|\\.)*)"\s*\)', content)[0]
        try:
            result = json.loads(decode(encode_data))
        except json.decoder.JSONDecodeError:
            raise Exception("Can't read data!")
        except (ValueError, UnicodeDecodeError):
            raise Exception("Can't read data! Maybe keys were changed?")
        if result.get("headerInfo") is None:
            print("检测到人机验证，请选择进行如下操作：\n1. 在浏览器中完成验证并*刷新*，再获取 m_main.init 数据，粘贴到本程序中\n2. 在浏览器中完成验证，打开网络控制台，转到应用程序（Application）选项卡，转到Cookie-stat.doc88.com，选择并复制粘贴相关 Cookie 以继续获取")
            if choose("是否使用 Cookie 继续获取？ (Y/n): "):
                cookie["cdb_sys_sid"] = input("请输入 cdb_sys_sid 值: ")
                if cookie.get("cdb_sys_sid") is None:
                    print("cdb_sys_sid 不能为空！")
                    return False
                #值应为小写字母和数字组合
                elif not re.match(r'^[a-z0-9]+$', cookie["cdb_sys_sid"]):
                    print("cdb_sys_sid 格式不正确！")
                    return False
                cookie["JSESSIONID"] = input("请输入 JSESSIONID 值: ")
                if cookie.get("JSESSIONID") is None:
                    print("JSESSIONID 不能为空！")
                    return False
                # 大写字母和数字组合
                elif not re.match(r'^[A-Z0-9]+$', cookie["JSESSIONID"]):
                    print("JSESSIONID 格式不正确！")
                    return False
                save_cookie(cookie)
                return get_main_from_url(url, 2)
        return result

def get_main_from_xml(p_code: str, cookie: dict = None) -> dict:
    """从 doc88 XML 接口获取文档配置数据。"""
    url = f"https://www.{_DOC88_DOMAIN}/{_API_DOCINFO}{p_code}"
    reponse = get_request(
        url,
        referer=True,
        cffi=True,
        cookie=cookie,
        profile="xhr",
    )
    if not reponse.text:
        raise KeyError
    xml = decode(reponse.text, key2)
    return build_cfg(*import_xml(xml))

# ---------------------------------------------------------------------------
# 初始化
# ---------------------------------------------------------------------------

def init(config: dict) -> None:
    """根据文档配置初始化输出目录结构。"""
    cfg2.dir_path = cfg2.o_dir_path + config["p_code"] + "/"
    cfg2.swf_path = cfg2.dir_path + cfg2.o_swf_path
    cfg2.svg_path = cfg2.dir_path + cfg2.o_svg_path
    cfg2.pdf_path = cfg2.dir_path + cfg2.o_pdf_path

    try:
        os.makedirs(ospath(cfg2.dir_path))
    except FileExistsError:
        if not choose("exists"):
            raise Exception("Canceled.")

    if not os.path.exists(ospath(f"{cfg2.dir_path}index.json")):
        write_file(
            bytes(json.dumps(config), encoding="utf-8"),
            cfg2.dir_path + "index.json",
        )

    try:
        os.makedirs(ospath(cfg2.swf_path))
        os.makedirs(ospath(cfg2.svg_path))
        os.makedirs(ospath(cfg2.pdf_path))
    except FileExistsError:
        pass


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def main(config: dict, more: bool = False, initial: bool = True) -> bool:
    """文档提取主流程。

    Args:
        config: 文档配置字典。
        more: 是否尝试扫描额外页面。
        initial: 是否首次调用（需要初始化目录）。

    Returns:
        提取是否成功。
    """
    global _RESIZE_SWF

    cfg = GenConfig(config)
    if os.path.exists(ospath(f"{cfg2.o_dir_path}{config['p_code']}/index.json")):
        cfg = GenConfig(json.loads(read_file(f"{cfg2.o_dir_path}{config['p_code']}/index.json")))

    print(f"文档名：{cfg.p_name}")
    print(f"文档 ID：{cfg.p_code}")
    print(f"上传日期：{cfg.p_date}")
    print(f"页数：{cfg.p_pagecount}")
    # 免费直接下载逻辑非必要，仅提示
    if cfg.p_download == "1":
        print("提示：该文档为免费文档，可直接通过网页下载！")
    '''
    if cfg.p_download == "1":
        print("该文档为免费文档，可直接下载！")
        if choose("down"):
            try:
                doc_format = (
                    "zip" if config.get("if_zip", 0) != 0
                    else str.lower(cfg.p_doc_format)
                )
                file_path = "docs/" + cfg.p_name + "." + doc_format
                download(
                    get_request(
                        "https://www.doc88.com/doc.php?act=download&pcode="
                        + cfg.p_code,
                        referer=True,
                        cffi=True,
                    ).text,
                    file_path,
                )
                print("Saved file to " + file_path)
                return True
            except Exception as err:
                print("Download error: " + str(err))
                logw("Download error: " + str(err))
        else:
            print("Continuing...")
    '''
    if int(cfg.p_pagecount) != cfg.p_count:
        more = True
        print(f"可预览页数：{cfg.p_count_info}")
        print(f"可直接获取页数：{cfg.p_count}")
        print("可能有额外页面（需扫描）！")

    if not choose("开始提取？ (Y/n): "):
        return False
    if initial:
        init(config)
    # 额外页面扫描
    if more:
        if choose("即将通过扫描获取页面，是否继续（否则正常下载）？ (Y/n): "):
            print("尝试通过扫描获取页面...")
            newpageids: list[str] = []
            cfg.p_count = 0
            for i in range(1, cfg.ph_nums() + 1):
                getter = GetMore(cfg, i, cfg2.dir_path, cfg.p_count)
                getter.start()
                newpageids += getter.newpageids
                cfg.p_count += len(getter.newpageids)
                del getter
            cfg.pageids = newpageids
            config["pageInfo"] = encode(",".join(newpageids))
            config["p_count"] = cfg.p_count
            write_file(
                bytes(json.dumps(config), encoding="utf-8"),
                cfg2.dir_path + "index.json",
            )
            print(f"成功扫描页数：{cfg.p_count}")
            del newpageids
            gc.collect()
            _RESIZE_SWF = False
            time.sleep(2)
        else:
            print("普通下载模式...")
            more = False

    try:
        if not more:
            get_swf(cfg)
        gc.collect()
        convert(cfg)
        del cfg
        return True
    except Exception as err:
        print(err)
        return False


# ---------------------------------------------------------------------------
# SWF 下载器
# ---------------------------------------------------------------------------

class Downloader:
    """并发下载 PH/PK 文件并合成为 SWF。"""

    def __init__(self, cfg: GenConfig) -> None:
        self.cfg = cfg
        self.downloaded = True
        self.progressfile = cfg2.dir_path + "progress.json"
        # 多个下载线程会并发更新进度，所有进度写入都必须串行化
        self._progress_lock = threading.Lock()
        if os.path.isfile(ospath(self.progressfile)):
            self._read_progress()
        else:
            self.progress: dict[str, list[int]] = {"pk": [], "ph": []}

    def _read_progress(self) -> None:
        try:
            progress = json.loads(read_file(self.progressfile))
            if not isinstance(progress, dict):
                progress = {}
        except (OSError, ValueError):
            progress = {}

        def valid_items(ptype: str, items: list) -> list[int]:
            """去重，并仅保留确实存在对应缓存文件的进度条目。"""
            name = ph_cache_name if ptype == "ph" else pk_cache_name
            result: list[int] = []
            seen: set[int] = set()
            for item in items if isinstance(items, list) else []:
                if not isinstance(item, int) or item in seen:
                    continue
                if os.path.isfile(ospath(cfg2.dir_path + name(item))):
                    seen.add(item)
                    result.append(item)
            return result

        # 仅信任确实存在对应缓存文件的进度条目，兼容旧命名缓存
        self.progress = {
            "ph": valid_items("ph", progress.get("ph", [])),
            "pk": valid_items("pk", progress.get("pk", [])),
        }

    def save_progress(self, ptype: str, page: int) -> None:
        # 整个“追加 + 序列化 + 落盘”过程加锁，避免线程间互相覆盖或写出半截 JSON；
        # 原子替换则保证其他进程读取时不会读到中间状态。
        with self._progress_lock:
            pages = self.progress[ptype]
            if page not in pages:
                pages.append(page)
            atomic_writes_file(json.dumps(self.progress), self.progressfile)

    def download_ph(self, i: int) -> None:
        """下载单个 PH 文件。"""
        url = self.cfg.ph(i)
        print(f"Downloading PH {i}: \n{url.url}")
        file_path = cfg2.dir_path + url.name
        if i in self.progress["ph"]:
            print("Using Cache...")
            return
        try:
            download(url.url, file_path)
            self.save_progress("ph", i)
        except Exception as e:
            logw(f"Download PH {i} error: {e}")
            self.downloaded = False

    def download_pk(self, i: int) -> None:
        """下载单个 PK 文件。"""
        url = self.cfg.pk(i)
        print(f"Downloading page {i}: \n{url.url}")
        file_path = cfg2.dir_path + url.name
        if i in self.progress["pk"]:
            print("Using Cache...")
            return
        try:
            download(url.url, file_path)
            self.save_progress("pk", i)
        except Exception as e:
            logw(f"Download page {i} error: {e}")
            self.downloaded = False

    def make_swf(self, i: int) -> None:
        """将 PH+PK 合成为 SWF。"""
        try:
            level_num = self.cfg.ph_num(i)
            make_swf(
                cfg2.dir_path + self.cfg.ph(level_num).name,
                cfg2.dir_path + self.cfg.pk(i).name,
                cfg2.swf_path + str(i) + ".swf",
            )
        except Exception as e:
            print(f"Can't decompress page {i}! Skipping...")
            logw(str(e))
            self.cfg.p_count -= 1


def get_swf(cfg: GenConfig) -> None:
    """并发下载并合成所有页面的 SWF 文件。"""
    max_workers = cfg2.download_workers
    down = Downloader(cfg)

    print("Downloading PH...")
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        for i in range(1, cfg.ph_nums() + 1):
            executor.submit(down.download_ph, i)
    gc.collect()

    print("Downloading PK...")
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        for i in range(1, cfg.p_count + 1):
            executor.submit(down.download_pk, i)
    gc.collect()

    if not down.downloaded:
        raise Exception("Download error")

    print("Making pages...")
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        for i in range(1, cfg.p_count + 1):
            executor.submit(down.make_swf, i)
    gc.collect()

    # 清理下载进度缓存
    down.progress.clear()

    print(f"Download done. (total page: {cfg.p_count})")


# ---------------------------------------------------------------------------
# 格式转换器 (SWF → SVG/PDF)
# ---------------------------------------------------------------------------

class Converter:
    """SWF → SVG/PDF 转换器。

    通过 ffdec (Java) 将 SWF 转为 SVG 或 PDF 帧，最终合并为单个 PDF。
    """

    def __init__(self, config: Config) -> None:
        self.cfg2 = config

    # -- SWF 帧画布修正 --

    def fix_swf(self, i: int, w: str, h: str) -> None:
        """修正 SWF 帧的宽高及数量。"""
        path = f"{self.cfg2.swf_path}{i}.swf"
        if _RESIZE_SWF:
            swf_resize(path, path, width=int(w), height=int(h), framecount=1)
        else:
            swf_resize(path, path, framecount=1)

    # -- SWF 分组 --

    def divide_swfs(self, count: int) -> None:
        """将 SWF 文件按工作线程数均匀分配到子目录。"""
        swf_path = ospath(self.cfg2.swf_path)
        file_index = os.listdir(swf_path)
        swf_files = sorted(
            [f for f in file_index if f.endswith(".swf")],
            key=lambda x: int(x[:-4]),
        )
        for idx, swf_file in enumerate(swf_files):
            group_num = idx % count
            group_path = ospath(f"{self.cfg2.swf_path}{group_num}/")
            try:
                os.makedirs(group_path)
            except FileExistsError:
                pass
            shutil.copy(
                os.path.join(swf_path, swf_file),
                os.path.join(group_path, swf_file),
            )

    # -- SWF → SVG --

    def swf2svg(self, group_id: int) -> None:
        """将分组内的 SWF 转为 SVG 帧。"""
        swf_dir = ospath(f"{self.cfg2.swf_path}{group_id}")
        if os.listdir(swf_dir) == []:
            return
        print(f"SWF -> SVG converting worker {group_id} started.")
        log = ""
        try:
            dirpath = self.cfg2.svg_path + str(group_id) + "/"
            run = subprocess.run(
                [
                    "java", "-jar", "ffdec/ffdec.jar",
                    "-format", "frame:svg",
                    "-select", "1",
                    "-export", "frame", dirpath,
                    f"{self.cfg2.swf_path}{group_id}",
                ],
                capture_output=True,
                text=True,
            )
            log = run.stdout
            if run.returncode != 0:
                logw("SVG converting error: " + (run.stderr or run.stdout))

            # 移动输出文件
            for f in os.listdir(ospath(dirpath)):
                if os.path.isdir(ospath(f"{dirpath}{f}")):
                    shutil.move(
                        ospath(f"{dirpath}{f}/1.svg"),
                        ospath(f"{self.cfg2.svg_path}{f[:-4]}.svg"),
                    )
            # 清理 ffdec 临时目录
            _safe_rmtree(ospath(dirpath))
            # 删除分组文件夹
            _safe_rmtree(ospath(swf_dir))
        except FileNotFoundError:
            print("Can't convert this page! Skipping...")
            logw("SVG converting error: " + log)

    # -- SWF → PDF --

    def swf2pdf(self, group_id: int) -> None:
        """将分组内的 SWF 直接转为 PDF 帧。"""
        swf_dir = ospath(f"{self.cfg2.swf_path}{group_id}")
        if os.listdir(swf_dir) == []:
            return
        print(f"SWF -> PDF converting worker {group_id} started.")
        log = ""
        try:
            dirpath = self.cfg2.pdf_path + str(group_id) + "/"
            run = subprocess.run(
                [
                    "java", "-jar", "ffdec/ffdec.jar",
                    "-format", "frame:pdf",
                    "-zoom", str(self.cfg2.pdf_scale),
                    "-select", "1",
                    "-export", "frame", dirpath,
                    f"{self.cfg2.swf_path}{group_id}",
                ],
                capture_output=True,
                text=True,
                errors="replace",
            )
            log = run.stdout
            if run.returncode != 0:
                logw("PDF converting error: " + (run.stderr or run.stdout))

            for f in os.listdir(ospath(dirpath)):
                if os.path.isdir(ospath(f"{dirpath}{f}")):
                    shutil.move(
                        ospath(f"{dirpath}{f}/frames.pdf"),
                        ospath(f"{self.cfg2.pdf_path}{f[:-4]}.pdf"),
                    )
            _safe_rmtree(ospath(dirpath))
            _safe_rmtree(ospath(swf_dir))
        except FileNotFoundError:
            print("Can't convert this page! Skipping...")
            logw("PDF converting error: " + log)

    # -- SVG → PDF --

    def svg2pdf(self, i: int) -> None:
        """将单页 SVG 转为 PDF。"""
        try:
            print(f"Converting page {i} to pdf...")
            subprocess.run(
                [
                    "./svg2pdf",
                    f"{self.cfg2.svg_path}{i}.svg",
                    f"{self.cfg2.pdf_path}{i}.pdf",
                ],
                capture_output=True,
                check=True,
                text=True,
                errors="replace",
            )
        except subprocess.CalledProcessError as run:
            logw("SVG to PDF converting error: " + (run.stderr or run.stdout))
            raise Exception("SVG to PDF converting error! Please check logs.")

    # -- 合并 PDF --

    def makepdf(self, path: str) -> None:
        """合并所有单页 PDF 为最终文档。"""
        try:
            run = subprocess.run(
                [
                    "./presse",
                    "merge",
                    f"{self.cfg2.pdf_path}*.pdf",
                    "--optimize",
                    "-o",
                    path
                ],
                capture_output=True,
                check=True,
                text=True,
                errors="replace",
            )
        except subprocess.CalledProcessError as run:
            logw("PDF merging error: " + (run.stderr or run.stdout))
            raise Exception("PDF merging error! Please check logs.")


def _safe_rmtree(path: str) -> None:
    """安全删除目录（忽略权限错误和文件不存在）。"""
    try:
        shutil.rmtree(path)
    except PermissionError:
        print("Can't delete temporary folder, maybe file is opened?")
    except FileNotFoundError:
        pass


# ---------------------------------------------------------------------------
# 转换调度
# ---------------------------------------------------------------------------

def convert(cfg: GenConfig) -> None:
    """协调多线程 SWF → PDF 转换流程。"""
    print("开始转换...")
    if cfg2.swf2svg:
        print(
            "!! 警告: 此过程可能会使用较高的 CPU 使用率。"
            "您可以在配置文件中修改线程数以平衡性能 !!"
        )
    else:
        print(
            "!! 警告: 此过程可能会使用较高的 CPU 使用率，以及较长的时间。"
            "您可以在配置文件中修改线程数以平衡性能 !!"
        )

    max_workers = cfg2.convert_workers
    doc = Converter(cfg2)

    # 修正 SWF 帧画布大小及数量
    print("Now start fixing swf, please wait...")
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        for i in range(1, cfg.p_count + 1):
            parts = cfg.pageids[i - 1].split("-")
            executor.submit(doc.fix_swf, i, parts[1], parts[2])
    gc.collect()

    doc.divide_swfs(cfg2.convert_workers)
    gc.collect()

    if not cfg2.swf2svg:
        print("Now start SWF -> PDF converting, please wait...")
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            for i in range(max_workers):
                executor.submit(doc.swf2pdf, i)
        gc.collect()
    else:
        print("Now start SWF -> SVG converting, please wait...")
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            for i in range(max_workers):
                executor.submit(doc.swf2svg, i)
        gc.collect()
        print("Now start SVG -> PDF converting, please wait...")
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            for i in range(1, cfg.p_count + 1):
                executor.submit(doc.svg2pdf, i)
        gc.collect()

    print("Now start making pdf, please wait...")
    pdf_name = cfg2.o_dir_path + special_path(cfg.p_name) + ".pdf"
    doc.makepdf(str(ospath(pdf_name)))
    gc.collect()
    print("转换完成！")
    print("已将文件保存至 " + pdf_name)
    print(
        "Tip: 在 Edge 中查看文档可能会无法正常显示文本，"
        "但您也可以使用其他阅读器，例如 Chrome。"
    )


# ---------------------------------------------------------------------------
# 清理
# ---------------------------------------------------------------------------

def clean(config: Config) -> None:
    """清理文档处理过程中产生的缓存和临时文件。"""
    print("正在清理缓存...")
    shutil.rmtree(ospath(config.swf_path))
    shutil.rmtree(ospath(config.pdf_path))
    shutil.rmtree(ospath(config.svg_path))
    for i in os.listdir(ospath(config.dir_path)):
        if i.endswith(".ebt") or i == "progress.json":
            os.remove(ospath(config.dir_path + i))


# ---------------------------------------------------------------------------
# 交互模式
# ---------------------------------------------------------------------------

class Mode:
    """命令行交互模式路由器。

    根据用户输入的类型（URL/ID/路径/m_main数据）分发到对应的处理流程。
    """

    def cli(self) -> bool:
        """读取用户输入并路由到对应的处理方法。"""
        try:
            user_input = input("请输入：").strip()
        except KeyboardInterrupt:
            exit()
        if user_input == "":
            return False
        if user_input.startswith("http"):
            return self._from_url(user_input)
        if user_input.isdigit():
            return self._from_pcode(user_input)
        if os.path.isfile(ospath(user_input)):
            if user_input.endswith(".xdf"):
                return self._from_dirs(user_input)
            print("错误的文件类型！")
            return False
        if os.path.isdir(ospath(user_input)):
            try:
                if any(f.endswith(".ebt") for f in os.listdir(ospath(user_input))):
                    return self._from_dirs(user_input)
                print("该文件夹内没有ebt文件！")
                return False
            except PermissionError:
                print("无权访问该文件夹！")
                return False

        # 尝试作为 m_main 数据解码
        try:
            config = json.loads(decode(user_input))
            if config.get("headerInfo") is None:
                print("无效 m_main 数据！可能需要进行人机验证！")
                return False
            main(config, cfg2.get_more)
            return True
        except Exception:
            print("无效输入！")
            return False

    @staticmethod
    def _from_url(url: str) -> bool:
        try:
            return main(get_main_from_url(url), cfg2.get_more)
        except Exception as err:
            print(err)
            return False

    @staticmethod
    def _from_pcode(p_code: str) -> bool:
        try:
            return Mode._from_url(
                f"https://www.doc88.com/p-{p_code}.html"
            )
        except Exception as err:
            print(err)
            return False

    @staticmethod
    def _from_dirs(dir_path: str) -> bool:
        """从本地 EBT 文件目录导入文档。"""
        global _RESIZE_SWF
        try:
            _RESIZE_SWF = False
            ebts = import_ebt(dir_path)
            config = build_cfg(ebts[0], ebts[1])
            cfg = GenConfig(config)
            init(config)
            # 复制文件到对应目录并生成下载缓存（统一使用短命名）
            progress = Downloader(cfg)
            for ph in ebts[0]:
                dst = cfg2.dir_path + ph_cache_name(int(ph["level"]))
                shutil.copy(ospath(ph["path"]), ospath(dst))
                progress.save_progress("ph", int(ph["level"]))
            for pk in ebts[1]:
                dst = cfg2.dir_path + pk_cache_name(int(pk["page"]))
                shutil.copy(ospath(pk["path"]), ospath(dst))
                progress.save_progress("pk", int(pk["page"]))
            return main(config, cfg2.get_more, initial=False)
        except Exception as err:
            print(err)
            return False


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    print(
        f"DOC88 （预览）文档提取工具 V{cfg2.default_config['version']}"
    )
    print("by: Cuite_Piglin")
    print(
        "\n免责声明： 仅供学习或交流用，请在 24 小时内删除本程序，"
        "严禁用于任何商业或非法用途，使用该工具而产生的任何法律后果，"
        "用户需自行承担全部责任\n"
    )

    # 确保 config.json 中已持久化 User-Agent（首次启动或配置缺失时自动生成）
    ensure_user_agent()

    # 启动时先获取一次 doc88 Cookie，后续请求将自动复用
    refresh_cookie()

    # 检测登录状态；未登录时询问是否微信扫码登录。
    # 登录过程中按 Ctrl+C 会取消登录，并以游客方式继续。
    try:
        from login import prompt_login

        prompt_login()
    except KeyboardInterrupt:
        print("\n已取消登录，将以游客方式继续。")
    except Exception as err:
        logw(f"登录流程异常：{err}")

    # 初始化更新管理器并检查必需/可选工具依赖
    update = Update(cfg2)
    if not update.check_tools():
        exit()

    # 调试模式
    _DEBUG = "--debug" in sys.argv

    # 交互主循环
    print("支持输入网址/文档ID/含有ebt文件的文件夹路径/m_main数据")
    print("注：浏览器控制台输入以下代码并回车即可一键复制m_main数据")
    print(
        "(match = document.documentElement.outerHTML.match("
        "/m_main\\.init\\(\"([^\"]*)\"\\);/)) ? "
        "(copy(match[1]), console.log('复制成功')) : "
        "console.log('未找到')"
    )
    print("注意：若出现人机验证，验证成功后*刷新网页*再获取 m_main 数据")
    print(
        "输入示例：\n"
        "网址：https://www.doc88.com/p-12345678.html\n"
        "文档ID：12345678\n"
        "含有ebt文件的文件夹路径：./ebtfiles/\n"
        "m_main数据：eyJwX2NvZGVz..."
    )

    user = Mode()
    while True:
        _RESIZE_SWF = True
        if user.cli():
            if cfg2.clean:
                try:
                    clean(cfg2)
                except NameError:
                    pass
            if not choose():
                exit()
