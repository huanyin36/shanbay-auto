r"""
扇贝单词自动刷词 v4 - CDP + API 版
通过 Chrome DevTools Protocol 从浏览器提取 cookie，调用 API 完成刷词。
解决了新版 Edge cookie 加密格式变化导致 rookiepy 无法解密的问题。

依赖: pip install requests websocket-client
用法: python shanbay.py [--force] [--dry-run]

功能增强:
- 每日首次运行检测任务状态，完成后当天不再重复检测
- 日志按天轮转并保留 7 天
- 网络请求自动重试（指数退避）
- WebSocket 超时保护
- 学习时间随机化以规避风控
- 支持 Edge 和 Chrome 浏览器，浏览器未运行时自动启动
- 配置文件与状态文件原子写入，避免中断后损坏

配置说明:
- 浏览器选择通过 .shanbay_config.json 或环境变量 SHANBAY_BROWSER 指定（edge / chrome）
- 可通过环境变量 SHANBAY_BROWSER_PATH 自定义浏览器可执行文件路径
- 可通过环境变量 SHANBAY_EDGE_USER_DATA_DIR / SHANBAY_EDGE_DISK_CACHE_DIR 自定义 Edge 用户数据目录与缓存目录
- 可通过环境变量 SHANBAY_CHROME_USER_DATA_DIR / SHANBAY_CHROME_DISK_CACHE_DIR 自定义 Chrome 用户数据目录与缓存目录
"""

import sys
import os
import json
import logging
import logging.handlers
import argparse
import re
import subprocess
import time
import random
from datetime import datetime
from pathlib import Path

import requests
import websocket

# 配置路径
SCRIPT_DIR = Path(__file__).parent.resolve()
STATE_FILE = SCRIPT_DIR / ".shanbay_state.json"
LOG_FILE = SCRIPT_DIR / "shanbay.log"
CONFIG_FILE = SCRIPT_DIR / ".shanbay_config.json"
LOCK_FILE = SCRIPT_DIR / ".shanbay.lock"

# 网络请求重试配置
MAX_RETRIES = 3
RETRY_BACKOFF_BASE = 2  # 指数退避基数（秒）
DEFAULT_TIMEOUT = (5, 20)  # (连接超时, 读取超时)
RETRYABLE_STATUS_CODES = {408, 425, 429, 500, 502, 503, 504}

# 支持的浏览器类型
BROWSER_EDGE = "edge"
BROWSER_CHROME = "chrome"
DEBUG_PORT = 9222
DEBUG_START_TIMEOUT = 20
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

# 仅访问本机 CDP 端口，显式禁用系统代理
LOCAL_HTTP = requests.Session()
LOCAL_HTTP.trust_env = False

_SUBPROCESS_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class SensitiveDataFilter(logging.Filter):
    """过滤日志中的敏感数据。

    对记录做一次 getMessage()，确保通过 %s 参数传入的 cookie/token
    也会被脱敏，而不是只处理消息模板本身。
    """

    SENSITIVE_PATTERNS = [
        (re.compile(r'(?i)\b(csrftoken|sessionid|auth_token)=([^;\s,]+)'), r'\1=***'),
        (re.compile(r'(?i)(["\'](?:csrftoken|sessionid|auth_token)["\']\s*:\s*["\'])[^"\']+'), r'\1***'),
        (re.compile(r'(?i)\b(cookie|set-cookie)\s*:\s*[^\r\n]+'), r'\1: ***'),
    ]

    def filter(self, record):
        try:
            message = record.getMessage()
        except Exception:
            return True

        redacted = message
        for pattern, replacement in self.SENSITIVE_PATTERNS:
            redacted = pattern.sub(replacement, redacted)

        if redacted != message:
            record.msg = redacted
            record.args = ()
        return True


def _restrict_file_permissions(path):
    """在 Unix 上把含敏感信息的文件设置为仅当前用户可读写。"""
    if os.name == "nt":
        return
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def setup_logging():
    """配置日志：按天轮转、保留 7 天、统一脱敏。"""
    root = logging.getLogger()
    if getattr(root, "_shanbay_configured", False):
        return

    root.setLevel(logging.INFO)
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    handlers = []

    try:
        file_handler = logging.handlers.TimedRotatingFileHandler(
            LOG_FILE,
            when="midnight",
            backupCount=7,
            encoding="utf-8",
            delay=False,
        )
        file_handler.setFormatter(formatter)
        file_handler.addFilter(SensitiveDataFilter())
        handlers.append(file_handler)
        _restrict_file_permissions(LOG_FILE)
    except OSError as e:
        # 日志目录不可写时仍保留控制台输出，避免脚本直接崩溃
        print(f"[WARN] 无法写入日志文件 {LOG_FILE}: {e}", file=sys.stderr)

    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    stream_handler.addFilter(SensitiveDataFilter())
    handlers.append(stream_handler)

    root.handlers[:] = handlers
    root._shanbay_configured = True


setup_logging()
logger = logging.getLogger(__name__)


class ShanbayError(Exception):
    """扇贝脚本自定义异常"""
    pass


class SingleInstanceLock:
    """跨平台非阻塞单实例锁，进程退出后由系统自动释放。"""

    def __init__(self, path=LOCK_FILE):
        self.path = path
        self._file = None

    def __enter__(self):
        try:
            self._file = open(self.path, "a+b")
        except OSError as e:
            logger.warning(f"[!] 无法创建锁文件，跳过单实例保护：{e}")
            return self

        try:
            self._acquire()
        except OSError as e:
            self._file.close()
            self._file = None
            raise ShanbayError("另一个 shanbay.py 实例正在运行") from e
        return self

    def _acquire(self):
        # Windows 的 msvcrt.locking 需要锁定一个真实存在的字节
        self._file.seek(0, os.SEEK_END)
        if self._file.tell() == 0:
            self._file.write(b"\0")
            self._file.flush()
        self._file.seek(0)

        if os.name == "nt":
            import msvcrt
            msvcrt.locking(self._file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(self._file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _release(self):
        if self._file is None:
            return
        try:
            self._file.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self._file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._file.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self._file.close()
            self._file = None

    def __exit__(self, exc_type, exc, tb):
        self._release()
        return False


def load_config():
    """加载配置文件（浏览器选择等）"""
    if CONFIG_FILE.exists():
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, OSError) as e:
            logger.warning(f"配置文件读取失败：{e}")
    return {}


def _write_json_atomic(path, data):
    """原子写入 JSON，避免进程中断后留下损坏文件。"""
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
        _restrict_file_permissions(path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def save_config(config):
    """保存配置文件"""
    try:
        _write_json_atomic(CONFIG_FILE, config)
    except OSError as e:
        logger.error(f"配置文件写入失败：{e}")


def load_state():
    """加载本地状态文件"""
    if STATE_FILE.exists():
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except (json.JSONDecodeError, OSError) as e:
            logger.warning(f"状态文件读取失败：{e}")
    return {"last_check_date": None, "today_completed": False}


def save_state(state):
    """保存本地状态文件"""
    try:
        _write_json_atomic(STATE_FILE, state)
    except OSError as e:
        logger.error(f"状态文件写入失败：{e}")


def get_browser_type():
    """获取浏览器类型（edge / chrome），优先级：环境变量 > 配置文件 > 默认 edge"""
    env_browser = os.environ.get("SHANBAY_BROWSER", "").lower()
    if env_browser in (BROWSER_EDGE, BROWSER_CHROME):
        return env_browser
    config = load_config()
    config_browser = config.get("browser", "").lower()
    if config_browser in (BROWSER_EDGE, BROWSER_CHROME):
        return config_browser
    return BROWSER_EDGE  # 默认 Edge


def find_browser_exe(browser_type=None):
    """
    查找浏览器可执行文件路径
    支持 edge 和 chrome
    """
    if browser_type is None:
        browser_type = get_browser_type()

    # 环境变量指定的路径（最高优先级）
    custom_path = os.environ.get("SHANBAY_BROWSER_PATH")
    if not custom_path and browser_type == BROWSER_EDGE:
        custom_path = os.environ.get("SHANBAY_EDGE_PATH")
    if not custom_path and browser_type == BROWSER_CHROME:
        custom_path = os.environ.get("SHANBAY_CHROME_PATH")
    if custom_path and os.path.isfile(custom_path):
        return custom_path
    if custom_path:
        logger.warning(f"[!] 指定的浏览器路径不存在：{custom_path}")

    if browser_type == BROWSER_EDGE:
        return _find_edge_exe()
    elif browser_type == BROWSER_CHROME:
        return _find_chrome_exe()
    return None


def _find_browser_in_registry(exe_name):
    """从当前用户和系统注册表查找浏览器路径。"""
    try:
        import winreg
    except ImportError:
        return None

    key_path = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}"
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(root, key_path) as key:
                path, _ = winreg.QueryValueEx(key, None)
                if path and os.path.isfile(path):
                    return path
        except OSError:
            continue
    return None


def _find_edge_exe():
    """查找 Edge 可执行文件路径"""
    path = _find_browser_in_registry("msedge.exe")
    if path:
        return path

    for env_var in ["PROGRAMFILES", "PROGRAMFILES(X86)"]:
        p = os.path.join(os.environ.get(env_var, ""), r"Microsoft\Edge\Application\msedge.exe")
        if os.path.isfile(p):
            return p

    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        p = os.path.join(local_app, r"Microsoft\Edge\Application\msedge.exe")
        if os.path.isfile(p):
            return p

    return None


def _find_chrome_exe():
    """查找 Chrome 可执行文件路径"""
    path = _find_browser_in_registry("chrome.exe")
    if path:
        return path

    for env_var in ["PROGRAMFILES", "PROGRAMFILES(X86)"]:
        p = os.path.join(os.environ.get(env_var, ""), r"Google\Chrome\Application\chrome.exe")
        if os.path.isfile(p):
            return p

    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        p = os.path.join(local_app, r"Google\Chrome\Application\chrome.exe")
        if os.path.isfile(p):
            return p

    return None


def get_browser_dirs(browser_type):
    """获取浏览器的用户数据目录和缓存目录（从环境变量读取，未设置则返回 None）"""
    if browser_type == BROWSER_EDGE:
        user_data = os.environ.get("SHANBAY_EDGE_USER_DATA_DIR")
        disk_cache = os.environ.get("SHANBAY_EDGE_DISK_CACHE_DIR")
    else:
        user_data = os.environ.get("SHANBAY_CHROME_USER_DATA_DIR")
        disk_cache = os.environ.get("SHANBAY_CHROME_DISK_CACHE_DIR")
    return user_data, disk_cache


def _read_debug_version(port=DEBUG_PORT, timeout=1.0):
    """读取 CDP 版本信息；端口不可用或响应无效时返回 None。"""
    try:
        r = LOCAL_HTTP.get(f"http://127.0.0.1:{port}/json/version", timeout=timeout)
        if not r.ok:
            return None
        data = r.json()
        if isinstance(data, dict) and data.get("webSocketDebuggerUrl"):
            return data
    except (requests.RequestException, ValueError):
        pass
    return None


def _browser_matches(version_info, browser_type):
    """尽量确认调试端口属于所选浏览器。"""
    browser = str(version_info.get("Browser", ""))
    if not browser:
        return True
    if browser_type == BROWSER_EDGE:
        return "Edg/" in browser or "Edge" in browser
    return "Chrome/" in browser and "Edg/" not in browser


def _browser_process_running(browser_type):
    """Windows 下检查浏览器进程是否已存在。"""
    if os.name != "nt":
        return False

    image = "msedge.exe" if browser_type == BROWSER_EDGE else "chrome.exe"
    try:
        result = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {image}", "/NH"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            creationflags=_SUBPROCESS_CREATE_NO_WINDOW,
        )
        return image.lower() in (result.stdout or "").lower()
    except (OSError, subprocess.SubprocessError):
        return False


def ensure_debug_port(port=DEBUG_PORT):
    """确保浏览器开启了远程调试端口，未运行则自动启动。"""
    browser_type = get_browser_type()
    browser_name = "Edge" if browser_type == BROWSER_EDGE else "Chrome"

    version_info = _read_debug_version(port)
    if version_info:
        if not _browser_matches(version_info, browser_type):
            logger.warning(f"[!] {port} 端口被其他 Chromium 程序占用，仍将尝试读取 cookie")
        return True

    browser_exe = find_browser_exe(browser_type)
    if not browser_exe:
        logger.error(
            f"[-] 找不到 {browser_name} 浏览器，可通过环境变量 "
            "SHANBAY_BROWSER_PATH 指定完整路径"
        )
        return False

    user_data_dir, disk_cache_dir = get_browser_dirs(browser_type)
    if _browser_process_running(browser_type) and not user_data_dir:
        logger.error(
            f"[-] 检测到 {browser_name} 正在运行，但没有开启远程调试端口。"
            "请完全退出浏览器后重试；或设置对应的 USER_DATA_DIR 使用独立配置目录。"
        )
        return False

    logger.info(f"[*] 正在启动带调试端口的 {browser_name} 实例...")
    browser_args = [
        browser_exe,
        f"--remote-debugging-port={port}",
        "--remote-debugging-address=127.0.0.1",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if user_data_dir:
        browser_args.append(f"--user-data-dir={user_data_dir}")
    if disk_cache_dir:
        browser_args.append(f"--disk-cache-dir={disk_cache_dir}")

    try:
        proc = subprocess.Popen(
            browser_args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=_SUBPROCESS_CREATE_NO_WINDOW,
        )
    except OSError as e:
        logger.error(f"[-] 启动 {browser_name} 失败：{e}")
        return False

    deadline = time.monotonic() + DEBUG_START_TIMEOUT
    while time.monotonic() < deadline:
        version_info = _read_debug_version(port, timeout=0.5)
        if version_info:
            if not _browser_matches(version_info, browser_type):
                logger.warning(f"[!] {port} 端口被其他 Chromium 程序占用，仍将尝试读取 cookie")
            logger.info(f"[+] {browser_name} 调试端口就绪")
            return True
        if proc.poll() is not None:
            logger.error(f"[-] {browser_name} 启动后立即退出（退出码 {proc.returncode}）")
            return False
        time.sleep(0.5)

    logger.error(
        f"[-] {browser_name} 调试端口启动超时。若浏览器已在运行，请完全退出后重试。"
    )
    return False


def get_browser_user_agent(port=DEBUG_PORT):
    """优先使用当前浏览器的真实 User-Agent。"""
    version_info = _read_debug_version(port, timeout=1.0)
    if version_info:
        user_agent = version_info.get("User-Agent")
        if isinstance(user_agent, str) and user_agent:
            return user_agent
    return DEFAULT_USER_AGENT


def get_cookies_via_cdp(port=DEBUG_PORT):
    """通过 CDP 从浏览器提取扇贝 cookie"""
    try:
        r = LOCAL_HTTP.get(f"http://127.0.0.1:{port}/json", timeout=5)
        r.raise_for_status()
        pages = r.json()
    except (requests.RequestException, ValueError) as e:
        logger.error(f"[-] 无法连接浏览器调试端口：{e}")
        return {}

    if not isinstance(pages, list) or not pages:
        logger.error("[-] 浏览器没有打开的页面")
        return {}

    # 优先复用已打开扇贝页面的 target；没有时退回任意普通页面
    page = next(
        (
            p for p in pages
            if isinstance(p, dict)
            and p.get("type") == "page"
            and "shanbay" in p.get("url", "")
        ),
        None,
    )
    if page is None:
        page = next(
            (p for p in pages if isinstance(p, dict) and p.get("type") == "page"),
            None,
        )
    if page is None or not page.get("webSocketDebuggerUrl"):
        logger.error("[-] 未找到可用的浏览器页面 target")
        return {}

    ws_url = page["webSocketDebuggerUrl"]
    ws = websocket.WebSocket()
    ws.settimeout(10)
    resp = None
    try:
        ws.connect(
            ws_url,
            suppress_origin=True,
            http_no_proxy=["127.0.0.1", "localhost"],
        )

        ws.send(json.dumps({
            "id": 1,
            "method": "Network.getCookies",
            "params": {"urls": ["https://web.shanbay.com", "https://apiv3.shanbay.com"]}
        }))

        # 忽略可能先到达的 CDP 事件，只取 id=1 的响应
        for _ in range(10):
            message = json.loads(ws.recv())
            if message.get("id") == 1:
                resp = message
                break
    except websocket.WebSocketTimeoutException:
        logger.error("[-] CDP WebSocket 通信超时")
        return {}
    except websocket.WebSocketException as e:
        logger.error(f"[-] CDP WebSocket 通信失败：{e}")
        return {}
    except (ValueError, KeyError, TypeError) as e:
        logger.error(f"[-] CDP 响应解析失败：{e}")
        return {}
    finally:
        try:
            ws.close()
        except Exception:
            pass

    if not resp or "result" not in resp:
        error = resp.get("error") if isinstance(resp, dict) else "未收到响应"
        logger.error(f"[-] CDP 返回错误：{error}")
        return {}

    result = resp.get("result")
    cookies = {}
    for c in result.get("cookies", []) if isinstance(result, dict) else []:
        if (
            isinstance(c, dict)
            and "shanbay" in c.get("domain", "")
            and c.get("name")
        ):
            cookies[c["name"]] = c.get("value", "")

    return cookies


def get_session():
    """从浏览器提取扇贝 cookie，构建请求会话"""
    if not ensure_debug_port():
        raise ShanbayError("无法开启浏览器调试端口")

    jar = get_cookies_via_cdp()
    if not jar:
        raise ShanbayError("未找到扇贝 cookie，请先在浏览器中登录 web.shanbay.com")

    csrf = jar.get("csrftoken", "")
    if not csrf:
        raise ShanbayError("未找到 CSRF token，请检查 cookie 是否有效")

    s = requests.Session()
    s.cookies.update(jar)
    s.headers.update({
        "X-CSRFToken": csrf,
        "Content-Type": "application/json",
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://web.shanbay.com/wordsweb/",
        "Origin": "https://web.shanbay.com",
        "User-Agent": get_browser_user_agent(),
    })
    return s


def request_with_retry(session, method, url, **kwargs):
    """带指数退避重试的请求封装。

    只重试连接错误、超时、限流和服务端错误；401/403 等客户端错误
    立即返回，避免登录态失效时白等数秒。
    """
    kwargs.setdefault("timeout", DEFAULT_TIMEOUT)
    last_exception = None
    for attempt in range(MAX_RETRIES):
        try:
            r = session.request(method, url, **kwargs)
        except requests.exceptions.RequestException as e:
            last_exception = e
        else:
            if r.status_code < 400:
                return r
            if r.status_code not in RETRYABLE_STATUS_CODES:
                r.raise_for_status()

            last_exception = requests.HTTPError(
                f"HTTP {r.status_code} {r.reason}", response=r
            )

        if attempt >= MAX_RETRIES - 1:
            break

        response = getattr(last_exception, "response", None)
        retry_after = response.headers.get("Retry-After") if response is not None else None
        if retry_after and str(retry_after).isdigit():
            wait = min(int(retry_after), 60)
        else:
            wait = RETRY_BACKOFF_BASE ** attempt + random.uniform(0, 0.5)

        logger.warning(
            f"[!] 请求失败（第 {attempt + 1}/{MAX_RETRIES} 次），"
            f"{wait:.1f} 秒后重试：{last_exception}"
        )
        time.sleep(wait)

    if last_exception is not None:
        raise last_exception
    raise ShanbayError("请求失败：未知错误")


def get_book_id(s):
    """获取当前词书的 API 路径标识（如 segal/cet4 等短码）"""
    try:
        r = request_with_retry(s, "GET", "https://apiv3.shanbay.com/wordsapp/user_material_books/current")
        data = r.json()
        
        # 验证响应数据结构
        if not isinstance(data, dict):
            logger.error("[-] API 返回数据格式错误：非字典类型")
            raise ShanbayError("词书 API 返回数据格式错误")
            
        # 词书短码在 materialbook_id（顶层）或 materialbook.id 中；
        # learning_task_id 是任务 id，不能用于 URL，否则会 404
        book_id = data.get("materialbook_id")
        if not book_id:
            materialbook = data.get("materialbook")
            if isinstance(materialbook, dict):
                book_id = materialbook.get("id")
        if not book_id:
            raise ShanbayError("无法从 API 响应中获取词书 ID")

        return book_id
    except ShanbayError:
        raise
    except ValueError as e:
        logger.error(f"[-] 解析 API 响应失败：{e}")
        raise ShanbayError(f"解析词书 API 响应失败：{e}")
    except requests.HTTPError as e:
        status_code = e.response.status_code if e.response is not None else "?"
        raise ShanbayError(f"词书 API 请求失败：HTTP {status_code}") from e
    except requests.RequestException as e:
        raise ShanbayError(f"词书 API 网络请求失败：{e}") from e


def _as_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def complete_daily(s, book_id, dry_run=False):
    """完成每日背词任务"""
    base = f"https://apiv3.shanbay.com/wordsapp/user_material_books/{book_id}/learning"

    try:
        # 1. 检查状态
        r = request_with_retry(s, "GET", f"{base}/statuses")
        status = r.json()
        
        if not isinstance(status, dict):
            logger.error("[-] 状态响应格式错误")
            return False
            
        if status.get("is_finished"):
            logger.info("[+] 今日任务已完成，无需操作")
            return True

        a_count = _as_int(status.get("a_count"))
        c_count = _as_int(status.get("c_count"))
        logger.info(f"[*] 今日任务：{a_count} 新词 + {c_count} 复习")

        # 2. 获取待学词条
        r = request_with_retry(s, "GET", f"{base}/items/sync")
        data = r.json()
        
        if not isinstance(data, dict):
            logger.error("[-] 词条同步响应格式错误")
            return False
            
        a_items = data.get("a_not_finished_items") or []
        c_items = data.get("c_not_finished_items") or []
        if not isinstance(a_items, list) or not isinstance(c_items, list):
            logger.error("[-] 词条同步响应字段格式错误")
            return False

        if not a_items and not c_items:
            logger.warning("[-] 状态显示未完成，但没有待学词条，本次不标记完成")
            return False

        def to_item(i):
            if not isinstance(i, dict) or i.get("item_id") is None:
                return None
            return {
                "item_id": i["item_id"],
                "schedule": i.get("schedule", 0),
                "failed_count": i.get("failed_count", 0),
            }

        a_known = [item for item in (to_item(i) for i in a_items) if item]
        c_known = [item for item in (to_item(i) for i in c_items) if item]
        if not a_known and not c_known:
            logger.error("[-] 待学词条数据无效，本次不提交")
            return False
        invalid_count = len(a_items) + len(c_items) - len(a_known) - len(c_known)
        if invalid_count:
            logger.warning(f"[!] 已跳过 {invalid_count} 条格式异常的待学词条")

        # 3. 全部标记为"认识"提交
        # 学习时间随机化，每个词 3-8 秒，避免风控检测
        item_count = len(a_known) + len(c_known)
        learning_time = max(
            sum(random.randint(3, 8) for _ in range(item_count)),
            60,
        )
        body = {
            "a_items": [],
            "a_items_known": a_known,
            "c_items": [],
            "c_items_known": c_known,
            "date": status.get("date") or datetime.now().strftime("%Y-%m-%d"),
            "learning_time": learning_time,
        }

        if dry_run:
            logger.info(
                f"[*] DRY RUN：将提交 {len(a_known)} 新词 + {len(c_known)} 复习，"
                f"date={body['date']}，learning_time={learning_time}"
            )
            return True

        r = request_with_retry(s, "PUT", f"{base}/items/sync", json=body)
        if 200 <= r.status_code < 300:
            logger.info(f"[+] 完成！{len(a_known)} 新词 + {len(c_known)} 复习，全部标记为认识")
            return True
        else:
            logger.error(f"[-] 提交失败：HTTP {r.status_code}")
            return False
    except ValueError as e:
        logger.error(f"[-] JSON 解析失败：{e}")
        return False
    except requests.HTTPError as e:
        status_code = e.response.status_code if e.response is not None else "?"
        logger.error(f"[-] API 请求失败：HTTP {status_code}")
        return False
    except requests.exceptions.RequestException as e:
        logger.error(f"[-] 网络请求失败：{e}")
        return False
    except (KeyError, TypeError) as e:
        logger.error(f"[-] 数据处理错误：{e}")
        return False


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="扇贝单词每日自动刷词（CDP + API）"
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="忽略今日已完成的本地状态，强制执行一次",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只读取状态和待学词条，不提交，也不更新本地状态",
    )
    return parser.parse_args(argv)


def run_once(args):
    browser_type = get_browser_type()
    browser_name = "Edge" if browser_type == BROWSER_EDGE else "Chrome"
    logger.info(f"[*] 扇贝单词自动刷词 v4 (CDP+API) - {browser_name}")

    if args.force:
        logger.info("[*] --force：忽略今日已完成的本地状态")
    if args.dry_run:
        logger.info("[*] --dry-run：只检查状态和待学词条，不会提交或更新本地状态")

    state = load_state()
    today = datetime.now().strftime("%Y-%m-%d")

    if (
        not args.force
        and not args.dry_run
        and state.get("last_check_date") == today
        and state.get("today_completed")
    ):
        logger.info("[*] 今日已执行过检测，跳过")
        return True

    try:
        s = get_session()
        logger.info("[+] Cookie 有效")
        book_id = get_book_id(s)
        success = complete_daily(s, book_id=book_id, dry_run=args.dry_run)
    except ShanbayError as e:
        logger.error(f"[-] 任务执行失败：{e}")
        success = False
    except Exception:
        logger.exception("[-] 未预期的错误")
        success = False

    if success and not args.dry_run:
        state["last_check_date"] = today
        state["today_completed"] = True
        save_state(state)
        logger.info("[*] 状态已更新，今日不再重复检测")
    return success


def main(argv=None):
    args = parse_args(argv)
    try:
        with SingleInstanceLock():
            return run_once(args)
    except ShanbayError as e:
        logger.error(f"[-] {e}")
        return False


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
