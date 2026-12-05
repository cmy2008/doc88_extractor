# -*- coding: utf-8 -*-
"""DOC88 登录模块。

当前仅实现微信扫码登录：

1. 请求 ``member.php?act=get_wxlogin_img`` 获取微信登录二维码内容；
2. 在终端以 UTF-8 方块字符绘制二维码；
3. 轮询 ``member.php?act=wx_login_check`` 等待扫码确认；
4. 登录成功后把 Cookie 合并并加密写入 ``cookie.txt``。

用法::

    python login.py            # 已登录时直接显示当前账号
    python login.py --relogin  # 强制重新扫码登录
    python login.py --logout   # 退出当前账号
"""

from __future__ import annotations

import re
import sys
import time

from curl_cffi import requests as requests_cffi

from utils import (
    build_headers,
    ensure_user_agent,
    impersonate_for_user_agent,
    logw,
)

_DOC88_HOME = "https://www.doc88.com/"
_GET_WX_LOGIN_IMG_URL = "https://www.doc88.com/member.php?act=get_wxlogin_img"
_WX_LOGIN_CHECK_URL = "https://www.doc88.com/member.php?act=wx_login_check"
_LOGOUT_URL = "https://www.doc88.com/member.php?act=logout"
_USER_CENTER_URL = "https://www.doc88.com/uc/index.php"

# 退出登录时需要清除的账号相关 Cookie
_LOGIN_COOKIE_KEYS = {
    "cdb_token",
    "cdb_uid",
    "cdb_logined",
    "cdb_login_if",
    "cdb_tokenid",
    "cdb_msg_time",
    "cdb_msg_num",
    "cdb_change_message",
}

_POLL_INTERVAL = 5
_POLL_TIMES = 30
# 标准二维码要求至少 4 个模块的静区，便于扫码识别
_QR_BORDER = 4
_USER_NAME_RE = re.compile(
    r'class="[^"]*\buser-name\b[^"]*"[^>]*>(.*?)</div>',
    re.S,
)


def _request(
    method: str,
    url: str,
    cookies: dict,
    *,
    profile: str = "xhr",
    accept: str | None = None,
    origin: str | None = None,
    headers: dict | None = None,
    **kwargs,
):
    """发送请求，并把响应中的 Set-Cookie 合并回 ``cookies``。"""
    request_headers = build_headers(
        url=url,
        profile=profile,
        referer=True,
        accept=accept,
        origin=origin,
    )
    if headers:
        request_headers.update(headers)
    response = requests_cffi.request(
        method,
        url,
        headers=request_headers,
        cookies=cookies,
        impersonate=impersonate_for_user_agent(request_headers["User-Agent"]),
        timeout=30,
        **kwargs,
    )
    try:
        cookies.update(response.cookies.get_dict())
    except Exception:
        pass
    return response


def _qrcode_char(upper: bool, lower: bool) -> str:
    """把 QR 码上下两个模块合并成一个 UTF-8 字符。"""
    if upper and lower:
        return "█"
    if upper:
        return "▀"
    if lower:
        return "▄"
    return " "


def qrcode_text(data: str) -> str:
    """把文本编码成可在终端显示的 UTF-8 字符二维码。"""
    # 延迟导入：main.py 只需要 get_login_user 检测状态，不依赖 qrcode
    import qrcode

    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_Q,
        box_size=1,
        border=_QR_BORDER,
    )
    qr.add_data(data)
    qr.make(fit=True)
    matrix = qr.get_matrix()

    lines: list[str] = []
    # 每个字符显示上下两个模块，使二维码在终端中更接近正方形
    for row in range(0, len(matrix), 2):
        upper = matrix[row]
        lower = (
            matrix[row + 1]
            if row + 1 < len(matrix)
            else [False] * len(matrix[row])
        )
        lines.append(
            "".join(
                _qrcode_char(top, bottom)
                for top, bottom in zip(upper, lower)
            )
        )
    return "\n".join(lines)


def print_qrcode(data: str) -> None:
    """在终端打印 UTF-8 字符二维码。"""
    text = qrcode_text(data)
    # Windows 控制台可能仍使用 GBK，显式切换到 UTF-8 以显示方块字符
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    print(text)


def get_login_user(cookies: dict) -> str | None:
    """请求 doc88 首页，返回当前登录用户名。

    首页登录后会包含 ``<div class="user-name">用户名</div>``；
    未登录时不存在该节点，因此以此判断登录状态。

    Args:
        cookies: 当前 Cookie，会在请求过程中就地更新。

    Returns:
        登录用户名；未登录返回 None。
    """
    response = _request(
        "GET",
        _DOC88_HOME,
        cookies,
        profile="navigate",
    )
    if response.status_code != 200:
        raise RuntimeError(f"HTTP {response.status_code}")

    match = _USER_NAME_RE.search(response.text)
    if not match:
        return None
    user_name = re.sub(r"<[^>]+>", "", match.group(1)).strip()
    return user_name or "已登录"


def is_logged_in(cookies: dict) -> bool:
    """通过首页是否出现 user-name 判断当前是否已登录。"""
    return get_login_user(cookies) is not None


def get_wx_code(cookies: dict) -> str:
    """获取微信扫码登录的二维码内容。

    Args:
        cookies: 当前 Cookie，会在请求过程中就地更新。

    Returns:
        二维码中包含的微信登录链接。
    """
    # 网页端在展示二维码前会先设置 doc88_lt=wx
    cookies["doc88_lt"] = "wx"
    response = _request(
        "GET",
        _GET_WX_LOGIN_IMG_URL,
        cookies,
        accept="text/html, */*; q=0.01",
    )
    if response.status_code != 200:
        raise RuntimeError(f"HTTP {response.status_code}")

    try:
        data = response.json()
    except ValueError as err:
        raise RuntimeError(
            f"响应不是 JSON：{response.text[:200]}"
        ) from err
    if not isinstance(data, dict):
        raise RuntimeError(f"响应格式异常：{response.text[:200]}")

    if str(data.get("result")) == "1" and data.get("url"):
        return str(data["url"])

    # 风控要求先完成滑块验证，终端无法自动处理
    if str(data.get("result")) == "0" and str(data.get("need_slider")) == "1":
        raise RuntimeError("触发滑块验证，请在浏览器中完成一次登录后再重试")

    raise RuntimeError(f"获取二维码失败：{response.text[:200]}")


def check_login(cookies: dict) -> bool:
    """查询一次微信扫码登录状态。

    Args:
        cookies: 当前 Cookie，会在请求过程中就地更新。

    Returns:
        扫码并确认登录后返回 True，否则返回 False。
    """
    response = _request(
        "GET",
        _WX_LOGIN_CHECK_URL,
        cookies,
        accept="application/json, text/javascript, */*; q=0.01",
    )
    if response.status_code != 200:
        raise RuntimeError(f"HTTP {response.status_code}")

    try:
        result = response.json()
    except ValueError as err:
        raise RuntimeError(f"响应不是 JSON：{response.text[:100]}") from err
    if not isinstance(result, dict):
        raise RuntimeError(f"响应格式异常：{response.text[:100]}")
    return str(result.get("result")) == "1"


def _fetch_user_center(cookies: dict) -> None:
    """登录成功后访问一次用户中心，收集可能下发的后续 Cookie。"""
    try:
        _request("GET", _USER_CENTER_URL, cookies, profile="navigate")
    except Exception as err:
        logw(f"微信登录后访问用户中心失败：{err}")


def save_login_cookie(cookies: dict) -> None:
    """把登录 Cookie 合并进 cookie.txt 并加密保存。"""
    # 延迟导入，避免 main 导入 login 时产生循环依赖
    from main import load_cookie, save_cookie

    merged = load_cookie()
    merged.update(cookies)
    save_cookie(merged)


def logout(cookies: dict) -> bool:
    """退出当前账号，清除登录 Cookie 并保存。

    Args:
        cookies: 当前 Cookie，会在请求过程中就地更新。

    Returns:
        首页已不再显示 user-name 时返回 True。
    """
    response = _request(
        "GET",
        _LOGOUT_URL,
        cookies,
        profile="navigate",
    )
    if response.status_code not in (200, 302):
        raise RuntimeError(f"HTTP {response.status_code}")

    # 服务端一般会通过 Set-Cookie 清除登录态；本地再兜底删除账号相关项
    for key in _LOGIN_COOKIE_KEYS:
        cookies.pop(key, None)

    from main import save_cookie

    save_cookie(cookies)
    return not is_logged_in(cookies)


def prompt_login() -> bool:
    """启动时检测登录状态，并在未登录时询问是否扫码登录。

    Returns:
        已登录或登录成功返回 True；用户取消或按 Ctrl+C 时返回 False。
    """
    from main import load_cookie

    try:
        cookies = load_cookie()
        user_name = get_login_user(cookies)
    except Exception as err:
        logw(f"检测登录状态失败：{err}")
        user_name = None

    if user_name:
        print(f"当前登录账号：{user_name}")
        print("如需切换账号，请运行：python login.py --logout")
        return True

    print("当前未登录。")
    try:
        answer = input("是否使用微信扫码登录？(Y/n): ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print("\n已取消登录，将以游客方式继续。")
        return False

    if answer in ("n", "no"):
        print("将以游客方式继续。")
        return False

    try:
        return wechat_login(force=True)
    except KeyboardInterrupt:
        print("\n已取消登录，将以游客方式继续。")
        return False


def wechat_login(
    poll_times: int = _POLL_TIMES,
    poll_interval: float = _POLL_INTERVAL,
    force: bool = False,
) -> bool:
    """执行微信扫码登录，成功后保存 Cookie。

    Args:
        poll_times: 最多查询登录状态的次数，默认 30 次。
        poll_interval: 每次查询之间的间隔（秒），默认 5 秒。
        force: 已登录时是否仍重新扫码登录。

    Returns:
        是否登录成功。
    """
    from main import load_cookie

    ensure_user_agent()
    cookies = load_cookie()

    if not force:
        try:
            user_name = get_login_user(cookies)
        except Exception as err:
            logw(f"检测登录状态失败：{err}")
        else:
            if user_name:
                print(f"当前已登录：{user_name}")
                return True

    try:
        qr_url = get_wx_code(cookies)
    except Exception as err:
        print(f"获取微信二维码失败：{err}")
        logw(f"获取微信二维码失败：{err}")
        return False

    print("请使用微信扫描下方二维码：")
    print_qrcode(qr_url)
    print(f"二维码内容：{qr_url}")
    print(
        f"请在约 {poll_times * poll_interval:.0f} 秒内扫码，"
        "并在手机上确认登录。"
    )
    print("提示：若二维码无法识别，可将终端切换为白底黑字后重试。")

    error_times = 0
    for _ in range(poll_times):
        try:
            if check_login(cookies):
                _fetch_user_center(cookies)
                user_name = None
                try:
                    user_name = get_login_user(cookies)
                except Exception as err:
                    logw(f"登录后检测账号失败：{err}")
                try:
                    save_login_cookie(cookies)
                except Exception as err:
                    print(f"登录成功，但保存 Cookie 失败：{err}")
                    logw(f"微信登录后保存 Cookie 失败：{err}")
                    return False
                if user_name:
                    print(
                        f"微信登录成功，当前账号：{user_name}，"
                        "Cookie 已保存到 cookie.txt。"
                    )
                else:
                    print("微信登录成功，Cookie 已保存到 cookie.txt。")
                return True
            error_times = 0
        except Exception as err:
            error_times += 1
            logw(f"查询微信登录状态失败：{err}")
            if error_times >= 3:
                print("多次查询登录状态失败，请检查网络后重试。")
                return False
        time.sleep(poll_interval)

    print("二维码已过期或登录超时。")
    return False


def main() -> int:
    """命令行入口：失败时询问是否重新获取二维码。"""
    if "--logout" in sys.argv:
        from main import load_cookie

        cookies = load_cookie()
        try:
            ok = logout(cookies)
        except Exception as err:
            print(f"退出登录失败：{err}")
            logw(f"退出登录失败：{err}")
            return 1
        if ok:
            print("已退出登录，Cookie 已更新。")
            return 0
        print("退出请求已发送，但首页仍显示登录状态。")
        return 1

    force = "--relogin" in sys.argv or "-r" in sys.argv
    while True:
        try:
            if wechat_login(force=force):
                return 0
        except KeyboardInterrupt:
            print("\n已取消登录。")
            return 1
        try:
            again = input("是否重新获取二维码？ (y/N): ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return 1
        if again != "y":
            return 1


if __name__ == "__main__":
    sys.exit(main())
