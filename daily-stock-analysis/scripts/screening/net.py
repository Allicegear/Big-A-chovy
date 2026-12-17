"""网络核心：requests 会话、主机熔断、东财冷却、代理与网络模式、fetch_json。

行情、K 线、资金、公告等数据源都经 fetch_json 取数；路径择优委托 network_path，
TLS 校验来自 tls_context，冷却标记文件路径来自 runtime_paths（随 A_SHARE_STATE_DIR 隔离）。
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
import eastmoney_registry  # noqa: E402  东财端点注册表 + 全局请求预算/429冷却
import runtime_paths  # noqa: E402  运行状态路径唯一来源
import tls_context  # noqa: E402  TLS 校验上下文唯一来源

try:
    import requests
    requests.packages.urllib3.disable_warnings()
    REQUESTS_SESSION = requests.Session()
    REQUESTS_SESSION.trust_env = True
    REQUESTS_DIRECT_SESSION = requests.Session()
    REQUESTS_DIRECT_SESSION.trust_env = False
except Exception:  # keep stdlib fallback for minimal Python envs
    requests = None
    REQUESTS_SESSION = None
    REQUESTS_DIRECT_SESSION = None
_ORIG_REQUESTS_SESSION = REQUESTS_SESSION
_ORIG_REQUESTS_DIRECT_SESSION = REQUESTS_DIRECT_SESSION
_THREAD_HTTP_SESSIONS = threading.local()

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X) daily-stock-analysis/1.0"
# 默认做完整证书校验（实测所有行情主机证书链有效）。需要自签 CA 时配置
# A_SHARE_CA_BUNDLE 而不是关掉校验；证书失败按数据不可用处理。
SSL_CONTEXT = tls_context.build_context()
import network_path  # 多路径实测延迟择优（直连+候选代理端口），软件无关

# ── Per-host circuit breaker ──────────────────────────────────────────
# Maps hostname -> timestamp of last failure.  Hosts that failed within
# _HOST_COOLDOWN seconds are moved to the end of the URL list so the
# fetcher tries healthy hosts first.
_HOST_FAILURES: Dict[str, float] = {}
_HOST_COOLDOWN = 120  # seconds to keep a host deprioritised


def _rank_urls(urls: List[str]) -> List[str]:
    """Return *urls* sorted so that recently-failed hosts come last."""
    now = time.time()
    def _key(u: str) -> int:
        host = u.split("/")[2]
        fail_ts = _HOST_FAILURES.get(host, 0)
        return 0 if (now - fail_ts) > _HOST_COOLDOWN else 1
    return sorted(urls, key=_key)


def _mark_host_failed(url: str) -> None:
    host = url.split("/")[2]
    _HOST_FAILURES[host] = time.time()


def _mark_host_ok(url: str) -> None:
    host = url.split("/")[2]
    _HOST_FAILURES.pop(host, None)


# ── Persistent East Money cooldown ────────────────────────────────────
# When ALL hosts fail in a run, record the timestamp.  Subsequent runs
# within _EM_COOLDOWN seconds skip East Money entirely and go straight
# to the Sina fallback, saving ~30 s of wasted retry time.
_EM_COOLDOWN_FILE = runtime_paths.state_file(".em_cooldown")
# 指数退避：第1次封 120s → 第2次 300s → 第3次起 600s
_EM_COOLDOWN_BACKOFF = [120, 300, 600]

def _em_read_cooldown() -> Tuple[float, int]:
    """Return (timestamp, consecutive_failures) from cooldown file."""
    try:
        if _EM_COOLDOWN_FILE.exists():
            data = _EM_COOLDOWN_FILE.read_text().strip().split("\n")
            ts = float(data[0])
            count = int(data[1]) if len(data) > 1 else 1
            return ts, count
    except (ValueError, OSError):
        pass
    return 0.0, 0


def _em_in_cooldown() -> bool:
    ts, count = _em_read_cooldown()
    if ts == 0.0:
        return False
    idx = min(count - 1, len(_EM_COOLDOWN_BACKOFF) - 1)
    backoff = _EM_COOLDOWN_BACKOFF[idx]
    return (time.time() - ts) < backoff


def _em_set_cooldown() -> None:
    """Record a failed EM run with exponential backoff counter."""
    try:
        ts = time.time()
        _, prev_count = _em_read_cooldown()
        # If previous cooldown already expired, reset counter; else increment
        if prev_count > 0 and (ts - _em_read_cooldown()[0]) > _EM_COOLDOWN_BACKOFF[min(prev_count - 1, len(_EM_COOLDOWN_BACKOFF) - 1)]:
            count = 1  # previous ban expired, fresh start
        else:
            count = min(prev_count + 1, 99)
        _EM_COOLDOWN_FILE.write_text(f"{ts}\n{count}")
    except OSError:
        pass


def _em_clear_cooldown() -> None:
    """Remove cooldown file — call after a successful EM request."""
    try:
        _EM_COOLDOWN_FILE.unlink(missing_ok=True)
    except OSError:
        pass


NETWORK_MODE = "auto"


class NetworkUnavailable(RuntimeError):
    """Raised when none of the configured network paths can fetch data."""

    def __init__(self, url: str, errors: Dict[str, str]):
        self.url = url
        self.errors = errors
        super().__init__(f"network unavailable: {url}")


def set_network_mode(mode: str) -> None:
    global NETWORK_MODE
    NETWORK_MODE = mode


def format_network_failure(error: NetworkUnavailable) -> str:
    lines = [
        "网络连接失败：无法连接行情服务，本次未生成新的筛选结果。",
        "已尝试的连接方式：",
    ]
    for label, detail in error.errors.items():
        lines.append(f"- {label}：{detail}")
    lines.extend([
        "已自动尝试独立备用行情源。若仍失败，可在浏览器确认行情页能否打开后重试；",
        "如直连受限，请在 daily-stock-analysis/scripts/proxy_ports.json 配置可用的本机 HTTP 代理端口后重试；",
    ])
    return "\n".join(lines)


def _system_proxy_url():
    """proxy 模式下从环境变量 / scutil 实时读代理地址（不固化，避免死代理拖累）。"""
    import subprocess
    p = os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY")
    if p:
        return p
    try:
        out = subprocess.run(["scutil", "--proxy"], capture_output=True, text=True, timeout=5)
        if out.returncode == 0:
            import re
            txt = out.stdout or ""
            m = re.search(r"HTTPSProxy\s*:\s*([\d.]+)", txt)
            pm = re.search(r"HTTPSPort\s*:\s*(\d+)", txt)
            if m and pm:
                return f"http://{m.group(1)}:{pm.group(1)}"
    except Exception:
        pass
    return ""


def build_url_opener(network_mode: str):
    handlers = [urllib.request.HTTPSHandler(context=SSL_CONTEXT)]
    if network_mode == "direct":
        handlers.append(urllib.request.ProxyHandler({}))
    elif network_mode == "proxy":
        ph = _system_proxy_url()
        handlers.append(urllib.request.ProxyHandler({"http": ph, "https": ph} if ph else {}))
    else:
        # auto：实测最快的路径（直连或某个候选代理端口），不依赖系统代理设置
        paths = network_path.best_paths()
        if paths:
            proxy = paths[0]["proxy"]
            handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy} if proxy else {}))
        else:
            ph = _system_proxy_url()
            handlers.append(urllib.request.ProxyHandler({"http": ph, "https": ph} if ph else {}))
    return urllib.request.build_opener(*handlers)


def _get_thread_session(kind: str):
    """Return a thread-owned reusable requests.Session (preserving test monkeypatches)."""
    if requests is None:
        return None
    if kind == "direct":
        if REQUESTS_DIRECT_SESSION is not _ORIG_REQUESTS_DIRECT_SESSION:
            return REQUESTS_DIRECT_SESSION
    elif kind == "proxy":
        if REQUESTS_SESSION is not _ORIG_REQUESTS_SESSION:
            return REQUESTS_SESSION
    session_cls = getattr(requests, "Session", None)
    if not callable(session_cls):
        return REQUESTS_DIRECT_SESSION if kind == "direct" else REQUESTS_SESSION
    mapping = getattr(_THREAD_HTTP_SESSIONS, "sessions", None)
    if mapping is None:
        mapping = {}
        _THREAD_HTTP_SESSIONS.sessions = mapping
    sess = mapping.get(kind)
    if sess is None:
        sess = session_cls()
        sess.trust_env = (kind == "proxy")
        mapping[kind] = sess
    return sess


_BUDGET_CTX = threading.local()


class _BudgetCategoryScope:
    def __init__(self, category: str):
        self.category = category
        self._prev = None

    def __enter__(self):
        self._prev = getattr(_BUDGET_CTX, "category", None)
        _BUDGET_CTX.category = self.category
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._prev is None:
            if hasattr(_BUDGET_CTX, "category"):
                delattr(_BUDGET_CTX, "category")
        else:
            _BUDGET_CTX.category = self._prev
        return False


def _current_budget_category(explicit: Optional[str] = None) -> str:
    if explicit:
        return explicit
    return str(getattr(_BUDGET_CTX, "category", None) or "other")


def _reset_thread_session(kind: str, session_obj: Any = None, proxy_url: Optional[str] = None) -> None:
    """Reset only the calling thread's own session after a disconnect."""
    if proxy_url is not None:
        network_path.reset_thread_session(proxy_url)
        return
    mapping = getattr(_THREAD_HTTP_SESSIONS, "sessions", None)
    if isinstance(mapping, dict) and mapping.get(kind) is session_obj:
        old = mapping.pop(kind, None)
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
        return
    # Also reset network_path's thread-local direct/proxy session if matched.
    if session_obj is not None and session_obj not in (_ORIG_REQUESTS_DIRECT_SESSION, _ORIG_REQUESTS_SESSION):
        try:
            session_obj.close()
        except Exception:
            pass


def _is_eastmoney_url(url: str) -> bool:
    return "eastmoney.com" in (url or "").lower()


def fetch_json(
    url: str,
    params: Dict[str, Any],
    timeout: int = 6,
    retries: int = 0,
    *,
    deadline: float | None = None,
    budget_category: Optional[str] = None,
    direct_only: bool = False,
    max_routes: Optional[int] = None,
) -> Any:
    scoped = _current_budget_category(budget_category)
    effective_category, em_endpoint = eastmoney_registry.infer_budget_category(
        url, params, explicit=None if scoped == "other" else scoped
    )
    # 若线程 scope / 显式参数已给出细分类，保留之；否则用 URL/参数推断结果。
    if scoped != "other":
        effective_category = scoped
    errors: Dict[str, str] = {}
    independent_host = "sina.com.cn" in url
    is_em = _is_eastmoney_url(url)
    if requests is not None:
        direct_sess = _get_thread_session("direct")
        proxy_sess = _get_thread_session("proxy")
        if direct_only or NETWORK_MODE == "direct":
            sessions = [("直连", direct_sess)]
        elif NETWORK_MODE == "proxy":
            sessions = [("系统代理", proxy_sess)]
        elif independent_host:
            # 东财探测失败只说明东财不可用，不能因此把所有候选路径都从新浪
            # 备用源的探测/实际抓取中排除。
            sessions = network_path.ordered_independent_sessions(
                direct_sess,
                deadline=deadline,
            )
        else:
            # auto：实测所有路径（直连+各候选代理端口）延迟，最快优先，不依赖系统代理设置
            try:
                sessions = network_path.ordered_sessions(direct_sess, deadline=deadline)
            except TypeError:
                sessions = network_path.ordered_sessions(direct_sess)
        if max_routes is not None:
            sessions = sessions[:max_routes]

    for attempt in range(retries + 1):
        try:
            if requests is not None:
                headers = {
                    "User-Agent": UA,
                    "Referer": "https://finance.sina.com.cn/" if "sina.com.cn" in url else "https://quote.eastmoney.com/center/gridlist.html",
                    "Accept": "application/json,text/plain,*/*",
                    "Accept-Language": "zh-CN,zh;q=0.9",
                }
                for route_idx, (label, session) in enumerate(sessions):
                    remaining = deadline - time.monotonic() if deadline is not None else timeout
                    if remaining <= 0:
                        errors[label] = "deadline exceeded"
                        break
                    if is_em:
                        cat = "proxy_retry" if route_idx > 0 else effective_category
                        eastmoney_registry.GLOBAL_EM_BUDGET.acquire(cat, endpoint=em_endpoint)
                    try:
                        t_req = time.perf_counter()
                        resp = session.get(url, params=params, headers=headers, timeout=min(timeout, remaining),
                                           verify=tls_context.requests_verify())
                        if is_em:
                            eastmoney_registry.GLOBAL_EM_BUDGET.record_timing(
                                time.perf_counter() - t_req,
                                category=("proxy_retry" if route_idx > 0 else effective_category),
                                endpoint=em_endpoint,
                            )
                        status_code = getattr(resp, "status_code", 200)
                        if status_code == 429:
                            if is_em:
                                hdrs = getattr(resp, "headers", None) or {}
                                wait_s = eastmoney_registry.GLOBAL_EM_BUDGET.record_429(
                                    hdrs.get("Retry-After"), source=f"{label}:{url}"
                                )
                                raise eastmoney_registry.EastmoneyRateLimited(wait_s)
                        resp.raise_for_status()
                        try:
                            payload = resp.json()
                        except Exception as jexc:
                            if is_em:
                                eastmoney_registry.GLOBAL_EM_BUDGET.record_error(
                                    "json_parse", category=effective_category, endpoint=em_endpoint
                                )
                            raise jexc
                        if is_em and isinstance(payload, dict) and payload.get("rc", 0) not in (0, "0", None):
                            eastmoney_registry.GLOBAL_EM_BUDGET.record_error(
                                "em_rc", category=effective_category, endpoint=em_endpoint
                            )
                        _mark_host_ok(url)
                        return payload
                    except (eastmoney_registry.EastmoneyRateLimited, eastmoney_registry.EastmoneyBudgetExceeded):
                        raise
                    except Exception as exc:
                        detail = " ".join(str(exc).split())[:220]
                        errors[label] = f"{type(exc).__name__}: {detail}"
                        status_code = getattr(getattr(exc, "response", None), "status_code", None)
                        if is_em and status_code == 429:
                            hdrs = getattr(getattr(exc, "response", None), "headers", None) or {}
                            wait_s = eastmoney_registry.GLOBAL_EM_BUDGET.record_429(
                                hdrs.get("Retry-After"), source=f"{label}:{url}"
                            )
                            raise eastmoney_registry.EastmoneyRateLimited(wait_s) from exc
                        if is_em:
                            kind = eastmoney_registry.classify_request_error(exc, status_code=status_code)
                            eastmoney_registry.GLOBAL_EM_BUDGET.record_error(
                                kind, category=effective_category, endpoint=em_endpoint
                            )
                        # RemoteDisconnected = stale pooled connection; reset ONLY current thread's session
                        if "RemoteDisconnected" in detail or "ConnectionReset" in detail:
                            sess_proxies = getattr(session, "proxies", None) or {}
                            p_url = sess_proxies.get("https") or sess_proxies.get("http")
                            _reset_thread_session("proxy" if label == "系统代理" else "direct", session, proxy_url=p_url)
                _mark_host_failed(url)
                raise NetworkUnavailable(url, errors)
            query = urllib.parse.urlencode(params)
            request_url = f"{url}?{query}"
            req = urllib.request.Request(request_url, headers={"User-Agent": UA})
            if independent_host and NETWORK_MODE == "auto":
                paths = network_path.independent_path_candidates(deadline=deadline)
                for label, proxy in paths:
                    remaining = deadline - time.monotonic() if deadline is not None else timeout
                    if remaining <= 0:
                        errors[label] = "deadline exceeded"
                        break
                    handlers = [urllib.request.HTTPSHandler(context=SSL_CONTEXT)]
                    handlers.append(urllib.request.ProxyHandler(
                        {"http": proxy, "https": proxy} if proxy else {}
                    ))
                    opener = urllib.request.build_opener(*handlers)
                    try:
                        with opener.open(req, timeout=min(timeout, remaining)) as resp:
                            data = resp.read().decode("utf-8", errors="replace")
                        result = json.loads(data)
                        _mark_host_ok(url)
                        return result
                    except Exception as exc:
                        errors[label] = f"{type(exc).__name__}: {' '.join(str(exc).split())[:220]}"
            else:
                if is_em:
                    eastmoney_registry.GLOBAL_EM_BUDGET.acquire(effective_category, endpoint=em_endpoint)
                opener = build_url_opener(NETWORK_MODE)
                remaining = deadline - time.monotonic() if deadline is not None else timeout
                if remaining <= 0:
                    raise TimeoutError("deadline exceeded")
                t_req = time.perf_counter()
                with opener.open(req, timeout=min(timeout, remaining)) as resp:
                    if getattr(resp, "status", 200) == 429 and is_em:
                        wait_s = eastmoney_registry.GLOBAL_EM_BUDGET.record_429(
                            resp.headers.get("Retry-After") if resp.headers else None, source=url
                        )
                        raise eastmoney_registry.EastmoneyRateLimited(wait_s)
                    data = resp.read().decode("utf-8", errors="replace")
                if is_em:
                    eastmoney_registry.GLOBAL_EM_BUDGET.record_timing(
                        time.perf_counter() - t_req,
                        category=effective_category,
                        endpoint=em_endpoint,
                    )
                try:
                    result = json.loads(data)
                except Exception as jexc:
                    if is_em:
                        eastmoney_registry.GLOBAL_EM_BUDGET.record_error(
                            "json_parse", category=effective_category, endpoint=em_endpoint
                        )
                    raise jexc
                _mark_host_ok(url)
                return result
            _mark_host_failed(url)
            raise NetworkUnavailable(url, errors)
        except (eastmoney_registry.EastmoneyRateLimited, eastmoney_registry.EastmoneyBudgetExceeded):
            raise
        except NetworkUnavailable:
            pass
        except urllib.error.HTTPError as exc:
            if is_em and exc.code == 429:
                wait_s = eastmoney_registry.GLOBAL_EM_BUDGET.record_429(
                    exc.headers.get("Retry-After") if exc.headers else None, source=url
                )
                raise eastmoney_registry.EastmoneyRateLimited(wait_s) from exc
            if is_em:
                eastmoney_registry.GLOBAL_EM_BUDGET.record_error(
                    "http_403" if exc.code == 403 else "http_other",
                    category=effective_category,
                    endpoint=em_endpoint,
                )
            detail = " ".join(str(exc).split())[:220]
            errors["直连" if NETWORK_MODE == "direct" else "系统代理"] = f"{type(exc).__name__}: {detail}"
        except Exception as exc:  # network providers are not fully stable
            if is_em:
                eastmoney_registry.GLOBAL_EM_BUDGET.record_error(
                    eastmoney_registry.classify_request_error(exc),
                    category=effective_category,
                    endpoint=em_endpoint,
                )
            detail = " ".join(str(exc).split())[:220]
            errors["直连" if NETWORK_MODE == "direct" else "系统代理"] = f"{type(exc).__name__}: {detail}"
        if attempt < retries:
            time.sleep(0.5 * (attempt + 1))
    # 仅核心东财端点全部路径失败时才按限频规则丢弃全局测速缓存；
    # 可选端点（如 fflow_daykline / push2ex / slist）持续断连不得清空全局测速缓存，防止探针风暴。
    # 非东财源（腾讯/新浪日 K、巨潮公告等）失败与东财路径无关，同样不得清缓存。
    # 东财 push2his 日 K（category=kline）是「腾讯 → 东财 → 新浪」链的备源，
    # 该主机常断连但 push2 核心路径正常，不得据此重探。
    optional_url = (
        not is_em
        or effective_category in {"fflow_daily", "sentiment", "theme_slist", "kline"}
        or "fflow/daykline" in (url or "")
        or "push2ex.eastmoney.com" in (url or "")
        or "stock/slist/get" in (url or "")
    )
    if not optional_url:
        network_path.invalidate(reason=f"fetch_failed:{effective_category}", force=False)
    raise NetworkUnavailable(url, errors)
