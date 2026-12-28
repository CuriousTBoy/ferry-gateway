"""渡口 Ferry — 本地 AI 网关（v2）

对外：OpenAI Chat Completions + Anthropic Messages，按「渠道前缀/模型 id」路由到上游渠道。
对内：同端口挂管理页（渠道 / 模型 / 切换策略 / 网关 / 用量 五个页签）：
      - 渠道可自定义新增、编辑、删除；API Key 只在页面录入并保存到本机 data/config.json；
      - 渠道连通后拉取的模型池缓存在 available_models，启用哪些模型在「模型」页勾选；
      - 额度耗尽自动切换的顺序由一张有序表 fallback.order 决定（「按渠道」「按模型」只是它的两种编辑视图）：
        请求失败后，只沿 order 中失败项之后的位置往后找「同分类、渠道启用且有 Key、模型已启用」的候选。
        未列入 order 的模型（如空清单渠道的透传模型）不参与自动切换。
        「仅后继」是相对 v1 的显式行为变更：失败模型之前的同渠道模型、更早的渠道不再环绕重试。
      - 写配置统一走 update_config（锁内重读-变更-原子写），data/ 目录首次启动收紧 ACL 后不再逐次跑 icacls；
      - 管理写接口要求 X-Gateway-Admin: 1 请求头并校验 Host。
"""
from __future__ import annotations

import asyncio
import copy
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("GATEWAY_DATA_DIR", str(BASE_DIR / "data")))
CONFIG_PATH = DATA_DIR / "config.json"
BACKUP_PATH = DATA_DIR / "config.json.bak"
USAGE_PATH = DATA_DIR / "usage.jsonl"
UI_DIR = BASE_DIR / "ui"
UI_PATH = UI_DIR / "index.html"

PORT = int(os.environ.get("GATEWAY_PORT", "18901"))
LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}
LOCAL_HOSTNAMES = {"127.0.0.1", "localhost", "::1", "testserver", "testclient"}

USAGE_MAX_BYTES = int(os.environ.get("GATEWAY_USAGE_MAX_BYTES", str(5 * 1024 * 1024)))
USAGE_KEEP = int(os.environ.get("GATEWAY_USAGE_KEEP", "2"))
CANDIDATE_CONNECT_TIMEOUT = float(os.environ.get("GATEWAY_CANDIDATE_CONNECT_TIMEOUT", "5"))
FALLBACK_BUDGET = float(os.environ.get("GATEWAY_FALLBACK_BUDGET", "30"))
SNIFF_TIMEOUT = float(os.environ.get("GATEWAY_SNIFF_TIMEOUT", "5"))
MAX_MODELS_PER_CHANNEL = 500

DEFAULT_CHANNELS = [
    {
        "id": "ant",
        "name": "蚂蚁数科 DT MaaS",
        "prefix": "ant",
        "base_url": "https://maas-api.antdigital.com/v1",
        "api_key": "",
        "enabled": True,
        "models": [],
    },
    {
        "id": "tx",
        "name": "腾讯云 TokenHub",
        "prefix": "tx",
        "base_url": "https://tokenhub.tencentmaas.com/v1",
        "api_key": "",
        "enabled": True,
        "models": [],
    },
]


class ConfigError(RuntimeError):
    """data/config.json 损坏或不可读。"""


# --------------------------------------------------------------------------- 配置存储：ACL / 缓存 / 锁 / 原子写 / 迁移


_ACL_STATE: dict[str, Any] = {"checked": False, "dir_ok": False}
_CONFIG_LOCK = threading.RLock()
_CONFIG_CACHE: dict[str, Any] = {"key": None, "cfg": None}


def _harden_path(path: Path, *, is_dir: bool) -> None:
    """把文件/目录收紧到仅当前用户可访问（POSIX chmod / Windows icacls）。"""
    user = os.environ.get("USERNAME") or os.environ.get("USER") or ""
    if os.name == "nt":
        if not user:
            raise RuntimeError("无法获取当前用户名")
        grant = f"{user}:(OI)(CI)F" if is_dir else f"{user}:F"
        subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", grant],
                       capture_output=True, timeout=20, check=True)
    else:
        os.chmod(path, 0o700 if is_dir else 0o600)


def ensure_data_dir_acl() -> bool:
    """启动/首次保存时收紧 data/ 目录 ACL 一次：之后新建的 tmp/config/usage 都继承仅当前用户。

    返回是否已成功收紧目录（失败时保存路径回退为逐文件收紧）。
    """
    if _ACL_STATE["checked"]:
        return _ACL_STATE["dir_ok"]
    _ACL_STATE["checked"] = True
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        _harden_path(DATA_DIR, is_dir=True)
        for p in DATA_DIR.iterdir():
            if p.is_file():
                try:
                    _harden_path(p, is_dir=False)
                except Exception:
                    pass
        _ACL_STATE["dir_ok"] = True
    except Exception:
        _ACL_STATE["dir_ok"] = False
    return _ACL_STATE["dir_ok"]


def new_gateway_key() -> str:
    return "sk-local-" + secrets.token_hex(16)


def _stat_key() -> tuple | None:
    try:
        st = CONFIG_PATH.stat()
        return (st.st_ino, st.st_mtime_ns, st.st_size)
    except FileNotFoundError:
        return None


def _enabled_keys(cfg: dict) -> list[str]:
    out: list[str] = []
    for ch in cfg.get("channels", []):
        cid = ch.get("id")
        for m in ch.get("models", []):
            out.append(f"{cid}:{m}")
    return out


def normalize_order(cfg: dict, order: Any) -> list[str]:
    """规范化切换顺序：只保留指向「已启用模型」的合法键、去重；缺失的已启用模型按渠道顺序追加到末尾。"""
    valid = set(_enabled_keys(cfg))
    seen: set[str] = set()
    out: list[str] = []
    if isinstance(order, list):
        for k in order:
            if isinstance(k, str) and k in valid and k not in seen:
                seen.add(k)
                out.append(k)
    for k in _enabled_keys(cfg):
        if k not in seen:
            seen.add(k)
            out.append(k)
    return out


def ensure_schema(cfg: dict) -> bool:
    """补全缺失字段并迁移旧配置。返回是否有改动。"""
    changed = False
    if not cfg.get("gateway_key"):
        cfg["gateway_key"] = new_gateway_key()
        changed = True
    if "auto_fallback" not in cfg:
        cfg["auto_fallback"] = True
        changed = True
    if not isinstance(cfg.get("channels"), list):
        cfg["channels"] = []
        changed = True
    for ch in cfg["channels"]:
        if "available_models" not in ch or not isinstance(ch["available_models"], list):
            ch["available_models"] = []
            changed = True
        if "available_fetched_at" not in ch:
            ch["available_fetched_at"] = None
            changed = True
        if "available_source_url" not in ch:
            ch["available_source_url"] = None
            changed = True
        if "models" not in ch or not isinstance(ch["models"], list):
            ch["models"] = []
            changed = True
        if "enabled" not in ch:
            ch["enabled"] = True
            changed = True
        if "api_key" not in ch:
            ch["api_key"] = ""
            changed = True
    fb = cfg.get("fallback")
    if not isinstance(fb, dict):
        fb = {}
    order = normalize_order(cfg, fb.get("order"))
    new_fb = {"order": order}
    if fb != new_fb:
        cfg["fallback"] = new_fb
        changed = True
    return changed


def _read_config_from_disk() -> dict:
    if not CONFIG_PATH.exists():
        cfg = {
            "gateway_key": new_gateway_key(),
            "auto_fallback": True,
            "channels": [copy.deepcopy(c) for c in DEFAULT_CHANNELS],
            "fallback": {"order": []},
        }
        ensure_schema(cfg)
        return cfg
    try:
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise ConfigError("data/config.json 无法解析：请修复它，或从同目录 config.json.bak 恢复后重试") from exc
    if not isinstance(cfg, dict):
        raise ConfigError("data/config.json 格式不是对象")
    return cfg


def _write_config_locked(cfg: dict) -> None:
    """持锁调用：写 tmp → 备份旧文件 → 原子替换 → 更新缓存。稳态不跑 icacls（目录已在上次收紧）。"""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    dir_ok = ensure_data_dir_acl()
    tmp = CONFIG_PATH.with_name("config.json.tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    if not dir_ok:
        _harden_path(tmp, is_dir=False)
    try:
        if CONFIG_PATH.exists():
            shutil.copyfile(CONFIG_PATH, BACKUP_PATH)
            if not dir_ok:
                _harden_path(BACKUP_PATH, is_dir=False)
    except Exception:
        pass
    os.replace(tmp, CONFIG_PATH)
    if not dir_ok:
        _harden_path(CONFIG_PATH, is_dir=False)
    _CONFIG_CACHE["key"] = _stat_key()
    _CONFIG_CACHE["cfg"] = copy.deepcopy(cfg)


def _load_or_migrate_locked() -> dict:
    """持锁调用：读盘/首次生成 + 补全迁移 + 必要时写回；返回缓存快照（不做深拷贝）。"""
    cfg = _read_config_from_disk()
    changed = ensure_schema(cfg)
    if changed or not CONFIG_PATH.exists():
        _write_config_locked(cfg)
    else:
        _CONFIG_CACHE["key"] = _stat_key()
        _CONFIG_CACHE["cfg"] = copy.deepcopy(cfg)
    return _CONFIG_CACHE["cfg"]


def get_config() -> dict:
    """只读入口：按 (inode, mtime_ns, size) 命中缓存；返回只读快照（不做深拷贝）。

    调用方不得修改返回值；需要修改请走 update_config（在锁内深拷贝后变更再写盘）。
    并发请求持有的旧快照不会被后续配置更新修改，因为 update_config 只替换缓存指针。
    """
    key = _stat_key()
    if key is not None and key == _CONFIG_CACHE["key"] and _CONFIG_CACHE["cfg"] is not None:
        return _CONFIG_CACHE["cfg"]
    with _CONFIG_LOCK:
        return _load_or_migrate_locked()


def update_config(mutator):
    """写入口：锁内「读最新盘上配置 → 深拷贝变更（可抛 HTTPException 中止）→ 规范化 → 原子写 → 更新缓存」。

    返回 (新配置深拷贝, mutator 返回值)。配置写盘很小，锁内无 await，所有 async/sync 处理器共用同一把线程锁。
    """
    with _CONFIG_LOCK:
        cfg = _load_or_migrate_locked()
        work = copy.deepcopy(cfg)
        result = mutator(work)
        ensure_schema(work)
        _write_config_locked(work)
        return copy.deepcopy(work), result


def key_hint(key: str) -> str | None:
    if not key:
        return None
    return "…" + key[-4:] if len(key) >= 4 else "…"


def _clean_quota_scope(value: Any) -> str:
    scope = str(value or "model").strip().lower()
    if scope not in ("model", "channel"):
        raise HTTPException(status_code=400, detail="quota_scope 只能是 model 或 channel")
    return scope


def public_channel(ch: dict) -> dict:
    """管理页展示用的渠道视图：绝不包含 api_key 明文。"""
    pool = list(dict.fromkeys([*ch.get("models", []), *ch.get("available_models", [])]))
    return {
        "id": ch["id"],
        "name": ch["name"],
        "prefix": ch["prefix"],
        "base_url": ch["base_url"],
        "quotaScope": ch.get("quota_scope", "model"),
        "enabled": bool(ch.get("enabled")),
        "hasKey": bool(ch.get("api_key")),
        "keyHint": key_hint(ch.get("api_key", "")),
        "models": list(ch.get("models", [])),
        "availableModels": list(ch.get("available_models", [])),
        "availableFetchedAt": ch.get("available_fetched_at"),
        "availableSourceUrl": ch.get("available_source_url"),
        "modelCategories": {m: classify_model(m) for m in pool},
    }


# --------------------------------------------------------------------------- 用量日志：追加 + 轮转 + 尾部读取


_USAGE_LOCK = threading.Lock()


def _rotate_usage_locked() -> None:
    try:
        if not USAGE_PATH.exists() or USAGE_PATH.stat().st_size < USAGE_MAX_BYTES:
            return
        for i in range(USAGE_KEEP, 1, -1):
            src = USAGE_PATH.with_name(f"usage.jsonl.{i - 1}")
            dst = USAGE_PATH.with_name(f"usage.jsonl.{i}")
            if src.exists():
                os.replace(src, dst)
        os.replace(USAGE_PATH, USAGE_PATH.with_name("usage.jsonl.1"))
    except Exception:
        pass


def log_usage(entry: dict) -> None:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        row = {"ts": datetime.now().astimezone().isoformat(timespec="seconds"), **entry}
        line = json.dumps(row, ensure_ascii=False) + "\n"
        with _USAGE_LOCK:
            _rotate_usage_locked()
            with USAGE_PATH.open("a", encoding="utf-8") as fh:
                fh.write(line)
    except Exception:
        pass


def read_usage_tail(limit: int) -> list[dict]:
    """从文件末尾按块回读最后 limit 行（行数不足则扩大窗口），避免整文件读入。"""
    with _USAGE_LOCK:
        if not USAGE_PATH.exists():
            return []
        size = USAGE_PATH.stat().st_size
        if size <= 0:
            return []
        chunk = 128 * 1024
        lines: list[str] = []
        with USAGE_PATH.open("rb") as fh:
            while True:
                start = max(0, size - chunk)
                fh.seek(start)
                data = fh.read(size - start)
                text = data.decode("utf-8", "ignore")
                lines = text.splitlines()
                if start > 0 and lines:
                    lines = lines[1:]  # 丢弃可能被截断的首行
                if len(lines) >= limit or start == 0:
                    break
                chunk *= 2
        items: list[dict] = []
        for ln in reversed(lines[-limit:]):
            try:
                obj = json.loads(ln)
            except Exception:
                continue
            if isinstance(obj, dict):
                items.append(obj)
        return items


# --------------------------------------------------------------------------- 模型分类（唯一来源）与额度错误识别


CLASSIFY_RULES = [
    ("embed", re.compile(r"embed")),
    ("audio", re.compile(r"speech|asr|tts|voice|music|dubbing|simulmt|realtime|indextts|mureka|audio")),
    ("3d", re.compile(r"3d|polygen|mesh|rigging|retopology|texture|(^|[-_/])uv([-_/]|$)|world|panorama")),
    ("vision", re.compile(r"vision|(^|[-_/])vl([-_/]|$)|omni")),
    ("gen", re.compile(r"image|video|pixverse|previs|motion")),
]
FALLBACK_CLASSES = ("chat", "vision")


def classify_model(model_id: str) -> str:
    s = str(model_id).lower()
    for key, rx in CLASSIFY_RULES:
        if rx.search(s):
            return key
    return "chat"


QUOTA_CODES = {
    "401008", "insufficient_quota", "quota_exhausted", "insufficient_balance",
    "billing_hard_limit_reached", "insufficient_funds", "account_balance_insufficient",
}
QUOTA_TEXT_RE = re.compile(
    r"quota|exhaust|insufficient[ _-]?(?:quota|balance|credit|funds)|balance|credit|billing|payment|"
    r"too[ _-]?many[ _-]?requests|rate.?limit|\b401008\b|额度|余额|欠费|配额",
    re.IGNORECASE,
)


def _iter_error_codes(obj: Any, depth: int = 0):
    if depth > 6:
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() in ("code", "type", "status", "error_code", "reason"):
                if isinstance(v, (str, int)) and str(v).strip():
                    yield str(v).strip().lower()
                elif isinstance(v, dict):
                    for kk in ("value", "code", "id"):
                        if kk in v and isinstance(v[kk], (str, int)):
                            yield str(v[kk]).strip().lower()
            if isinstance(v, (dict, list)):
                yield from _iter_error_codes(v, depth + 1)
    elif isinstance(obj, list):
        for it in obj[:20]:
            yield from _iter_error_codes(it, depth + 1)


def _iter_strings(obj: Any, depth: int = 0):
    if depth > 6:
        return
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _iter_strings(v, depth + 1)
    elif isinstance(obj, list):
        for it in obj[:50]:
            yield from _iter_strings(it, depth + 1)


def _body_quota_hit(raw: bytes) -> bool:
    """响应体是否带额度耗尽/限流特征：优先解析 JSON（处理 \\uXXXX 转义中文）后匹配精确错误码与关键词。"""
    text = raw[:64000].decode("utf-8", "ignore")
    try:
        parsed = json.loads(text)
    except Exception:
        parsed = None
    if parsed is not None:
        for code in _iter_error_codes(parsed):
            if code in QUOTA_CODES:
                return True
        joined = " ".join(_iter_strings(parsed))
        if QUOTA_TEXT_RE.search(joined):
            return True
        return False
    return bool(QUOTA_TEXT_RE.search(text))


def is_quota_failure(status: int, raw: bytes) -> bool:
    """额度耗尽/限流类失败：402/429，或 4xx 中错误码/文本命中。5xx 不按额度处理（原样透传）。"""
    if status in (402, 429):
        return True
    if 400 <= status < 500:
        return _body_quota_hit(raw)
    return False


def extract_error_payload(obj: Any) -> Any | None:
    """判断响应体是否「错误形状」，是则返回错误内容；正常补全/消息对象返回 None。"""
    if isinstance(obj, dict):
        err = obj.get("error")
        if err and "choices" not in obj and "content" not in obj:
            return err
    return None


# --------------------------------------------------------------------------- 路由解析与切换候选（唯一算法）


def resolve_model(cfg: dict, model: Any):
    """把请求里的 model 解析成 (渠道, 上游模型 id)；失败返回错误文案字符串。

    说明：渠道 models 为空 = 透传模式（带该前缀的任意模型 id 都可调用，但不参与自动切换）。
    """
    if not isinstance(model, str) or not model.strip():
        return "model 不能为空"
    model = model.strip()
    prefix, rest = None, model
    if "/" in model:
        p, r = model.split("/", 1)
        if r:
            prefix, rest = p, r
    if prefix is not None:
        ch = next((c for c in cfg["channels"] if c["prefix"] == prefix), None)
        if ch is None:
            avail = ", ".join(c["prefix"] for c in cfg["channels"]) or "无"
            return f"未知的渠道前缀「{prefix}」，可用前缀：{avail}"
        if not ch.get("enabled"):
            return f"渠道「{ch['name']}」已停用"
        if not ch.get("api_key"):
            return f"渠道「{ch['name']}」尚未配置 API Key，请到管理页填写"
        if ch.get("models") and rest not in ch["models"]:
            return f"模型「{rest}」不在渠道「{ch['name']}」已启用的模型清单中，请先在管理页勾选并保存"
        return ch, rest
    hits = [c for c in cfg["channels"] if c.get("enabled") and model in c.get("models", [])]
    if len(hits) == 1:
        ch = hits[0]
        if not ch.get("api_key"):
            return f"渠道「{ch['name']}」尚未配置 API Key，请到管理页填写"
        return ch, model
    return f"模型「{model}」需要带渠道前缀，例如 ant/{model} 或 tx/{model}"


def order_key(cid: str, model: str) -> str:
    return f"{cid}:{model}"


def split_key(key: str) -> tuple[str, str] | None:
    cid, sep, mid = str(key).partition(":")
    if not sep or not cid or not mid:
        return None
    return cid, mid


def fallback_candidates(cfg: dict, failed_ch: dict, failed_model: str, *, same_channel_allowed: bool = True) -> list[tuple[dict, str]]:
    """唯一候选算法：在 fallback.order 中取失败项之后、同分类、渠道启用且有 Key、模型已启用的项（仅后继，不环绕）。

    quota_scope=channel 的渠道额度由整个客户端/端点共享，换同渠道（或同一 base_url）的模型
    无法绕开限流，只会对同一上游连续试探，因此此类渠道不生成同渠道候选。
    """
    cls = classify_model(failed_model)
    if cls not in FALLBACK_CLASSES:
        return []
    order = (cfg.get("fallback") or {}).get("order") or []
    key0 = order_key(str(failed_ch.get("id")), failed_model)
    try:
        start = order.index(key0) + 1
    except (ValueError, AttributeError):
        return []
    # 只对当前可参与切换的渠道建索引；用 set 做 O(1) 模型启用判断，避免大模型池下退化为 O(N²)。
    failed_id = str(failed_ch.get("id") or "")
    failed_ep = str(failed_ch.get("base_url") or "").strip().rstrip("/").lower()
    eligible: dict[str, tuple[dict, set[str]]] = {}
    for c in cfg.get("channels", []):
        if not c or not c.get("enabled") or not c.get("api_key"):
            continue
        cid = str(c.get("id") or "")
        ep = str(c.get("base_url") or "").strip().rstrip("/").lower()
        if not same_channel_allowed and (cid == failed_id or (failed_ep and ep == failed_ep)):
            continue
        models = c.get("models") or []
        if not models:
            continue
        eligible[cid] = (c, set(models))
    out: list[tuple[dict, str]] = []
    seen: set[str] = set()
    cat_cache: dict[str, str] = {}
    for k in order[start:]:
        pair = split_key(k)
        if not pair:
            continue
        cid, mid = pair
        entry = eligible.get(cid)
        if entry is None or mid not in entry[1]:
            continue
        mid_cls = cat_cache.get(mid)
        if mid_cls is None:
            mid_cls = classify_model(mid)
            cat_cache[mid] = mid_cls
        if mid_cls != cls:
            continue
        if k in seen:
            continue
        seen.add(k)
        out.append((entry[0], mid))
    return out


def label_of(ch: dict, model: str) -> str:
    return f"{ch.get('prefix')}/{model}"


# --------------------------------------------------------------------------- 生命周期


@asynccontextmanager
async def lifespan(app: FastAPI):
    ensure_data_dir_acl()
    try:
        get_config()
    except ConfigError as exc:
        print(f"[ferry-gateway] 警告：{exc}")
    app.state.client = httpx.AsyncClient(
        timeout=httpx.Timeout(connect=15.0, read=900.0, write=60.0, pool=30.0),
        limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
    )
    print(f"[ferry-gateway] 管理页   http://127.0.0.1:{PORT}/")
    print(f"[ferry-gateway] 接入地址 http://127.0.0.1:{PORT}/v1")
    print(f"[ferry-gateway] 配置     {CONFIG_PATH}")
    yield
    await app.state.client.aclose()


app = FastAPI(title="Local AI Gateway", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


@app.exception_handler(ConfigError)
async def _config_error_handler(request: Request, exc: ConfigError):
    msg = str(exc)
    return JSONResponse(
        status_code=503,
        content={"detail": msg, "error": {"message": msg, "type": "config_error", "code": "config_invalid"}},
    )


# --------------------------------------------------------------------------- 鉴权与管理接口防护


def require_local(request: Request) -> None:
    host = request.client.host if request.client else ""
    if host not in LOCAL_HOSTS:
        raise HTTPException(status_code=403, detail="管理接口仅限本机访问")
    raw_host = request.headers.get("host", "")
    if raw_host:
        if raw_host.startswith("["):
            name = raw_host[1:].split("]", 1)[0]
        else:
            name = raw_host.split(":", 1)[0]
        if name.lower() not in LOCAL_HOSTNAMES:
            raise HTTPException(status_code=403, detail="管理接口仅接受本机 Host")


def require_admin(request: Request) -> None:
    """管理写接口防护：来源本机 + Host 校验 + 自定义头 X-Gateway-Admin: 1（跨站请求会触发预检，无法伪造）。"""
    require_local(request)
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        if request.headers.get("x-gateway-admin") != "1":
            raise HTTPException(status_code=403, detail="缺少管理请求头 X-Gateway-Admin: 1")


def gateway_auth(request: Request, protocol: str):
    """校验调用方持有的网关 Key；不通过则返回对应协议格式的 401。"""
    cfg = get_config()
    auth = request.headers.get("authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if not token:
        token = request.headers.get("x-api-key", "").strip()
    if not token or not secrets.compare_digest(token, cfg["gateway_key"]):
        if protocol == "anthropic":
            return JSONResponse(
                {"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"}},
                status_code=401,
            )
        return JSONResponse(
            {"error": {"message": "Invalid API key.", "type": "authentication_error", "code": "invalid_api_key"}},
            status_code=401,
        )
    return None


def _error_response(protocol: str, status: int, message: str) -> JSONResponse:
    if protocol == "anthropic":
        return JSONResponse({"type": "error", "error": {"type": "api_error", "message": message}}, status_code=status)
    return JSONResponse({"error": {"message": message, "type": "upstream_error", "code": "gateway_error"}}, status_code=status)


# --------------------------------------------------------------------------- 用量统计提取


def _usage_merge(acc: dict, u: Any) -> None:
    if not isinstance(u, dict):
        return
    if isinstance(u.get("prompt_tokens"), int):
        acc["prompt_tokens"] = u["prompt_tokens"]
    if isinstance(u.get("completion_tokens"), int):
        acc["completion_tokens"] = u["completion_tokens"]
    if isinstance(u.get("input_tokens"), int):
        acc["prompt_tokens"] = u["input_tokens"]
    if isinstance(u.get("output_tokens"), int):
        acc["completion_tokens"] = u["output_tokens"]


def _dig_usage(obj: Any, acc: dict) -> None:
    if not isinstance(obj, dict):
        return
    _usage_merge(acc, obj.get("usage"))
    if isinstance(obj.get("message"), dict):
        _usage_merge(acc, obj["message"].get("usage"))


# --------------------------------------------------------------------------- 转发核心


def _upstream_headers(protocol: str, ch: dict, stream: bool, request: Request) -> dict:
    if protocol == "anthropic":
        h = {
            "x-api-key": ch["api_key"],
            "anthropic-version": request.headers.get("anthropic-version", "2023-06-01"),
            "accept": "text/event-stream" if stream else "application/json",
        }
        beta = request.headers.get("anthropic-beta")
        if beta:
            h["anthropic-beta"] = beta
        return h
    return {
        "authorization": f"Bearer {ch['api_key']}",
        "accept": "text/event-stream" if stream else "application/json",
    }


def _parse_first_sse_event(buf: bytes) -> tuple[bool, bytes]:
    """解析首个 SSE 事件：返回 (是否是错误事件, 用于额度判定的片段)。"""
    text = buf.decode("utf-8", "ignore")
    event = None
    data_parts: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            if event is not None or data_parts:
                break
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data_parts.append(line[5:].strip())
    payload = "\n".join(data_parts).strip()
    if event == "error":
        return True, payload.encode("utf-8")
    if payload and payload != "[DONE]":
        try:
            obj = json.loads(payload)
        except Exception:
            return False, b""
        err = extract_error_payload(obj)
        if err is not None:
            return True, json.dumps({"error": err}, ensure_ascii=False).encode("utf-8")
    return False, b""


async def _peek_first_event(resp: httpx.Response, timeout_s: float):
    """读取到首个完整 SSE 事件（或超时/EOF）为止，返回 (异步迭代器, 已读字节, 是否完成嗅探)。"""
    it = resp.aiter_bytes()
    buf = b""
    deadline = time.perf_counter() + max(0.1, timeout_s)
    while len(buf) < 65536:
        remain = deadline - time.perf_counter()
        if remain <= 0:
            return it, buf, False
        try:
            chunk = await asyncio.wait_for(it.__anext__(), timeout=remain)
        except StopAsyncIteration:
            break
        except asyncio.TimeoutError:
            return it, buf, False
        if chunk:
            buf += chunk
            if b"\n\n" in buf or b"\r\n\r\n" in buf:
                break
    return it, buf, True


def _stream_response(resp: httpx.Response, *, it, prefetch: bytes, media: str, t0: float, logbase: dict,
                     extra_headers: dict | None = None):
    async def gen():
        acc: dict = {}
        buf = ""
        err = None
        try:
            async def all_chunks():
                if prefetch:
                    yield prefetch
                async for c in it:
                    yield c

            async for chunk in all_chunks():
                if not chunk:
                    continue
                yield chunk
                buf += chunk.decode("utf-8", "ignore")
                while "\n" in buf:
                    line, buf = buf.split("\n", 1)
                    if '"usage"' in line and line.startswith("data:"):
                        payload = line[5:].strip()
                        if payload and payload != "[DONE]":
                            try:
                                _dig_usage(json.loads(payload), acc)
                            except Exception:
                                pass
        except (GeneratorExit, asyncio.CancelledError):
            err = "client_closed"
            raise
        except Exception as exc:  # noqa: BLE001
            err = f"流中断：{type(exc).__name__}"
        finally:
            try:
                await resp.aclose()
            except Exception:
                pass
            row = dict(logbase)
            row.update({"stream": True, "status": resp.status_code, "ms": int((time.perf_counter() - t0) * 1000)})
            row.update(acc)
            if err:
                row["error"] = err
            log_usage(row)

    headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    if extra_headers:
        headers.update(extra_headers)
    return StreamingResponse(gen(), media_type=media, headers=headers)


async def _proxy_with_fallback(request: Request, *, protocol: str, endpoint: str, body: dict, suffix: str):
    """转发一次请求；启用自动切换且遇到额度类失败（尚未向客户端输出任何内容）时，按 fallback.order 依次尝试后续候选。"""
    cfg = get_config()
    resolved = resolve_model(cfg, body["model"])
    if isinstance(resolved, str):
        return _error_response(protocol, 400, resolved)
    ch0, um0 = resolved

    requested_model = body["model"]
    stream = bool(body.get("stream"))
    attempts: list[tuple[dict, str]] = [(ch0, um0)]
    fallbacks_loaded = not cfg.get("auto_fallback")

    def ensure_fallbacks() -> int:
        """仅在确实需要切换时才展开候选：成功请求不为 fallback 候选付费。"""
        nonlocal fallbacks_loaded
        if not fallbacks_loaded:
            attempts.extend(fallback_candidates(
                cfg, ch0, um0, same_channel_allowed=(ch0.get("quota_scope") != "channel")
            ))
            fallbacks_loaded = True
        return len(attempts)

    client: httpx.AsyncClient = app.state.client
    started = time.perf_counter()
    last_failure: tuple[int, str, bytes] | None = None
    tried: list[str] = []

    def failure_json(message: str, code: str) -> bytes:
        return json.dumps({"error": {"message": message, "type": "upstream_error", "code": code}}, ensure_ascii=False).encode()

    idx = 0
    while idx < len(attempts):
        ch, um = attempts[idx]
        if idx > 0 and time.perf_counter() - started > FALLBACK_BUDGET:
            break
        switched = idx > 0
        fwd = dict(body)
        fwd["model"] = um
        url = ch["base_url"].rstrip("/") + suffix
        label = label_of(ch, um)
        headers = {"content-type": "application/json", "user-agent": "local-ai-gateway/0.2"}
        headers.update(_upstream_headers(protocol, ch, stream, request))
        t0 = time.perf_counter()
        logbase: dict = {
            "endpoint": endpoint,
            "channel": ch["id"],
            "channel_name": ch.get("name", ""),
            "model": requested_model,
            "upstream_model": um,
        }
        if switched:
            logbase["fallback_used"] = True
            logbase["fallback_to"] = label
            logbase["tried"] = list(tried)

        payload_bytes = json.dumps(fwd, ensure_ascii=False).encode("utf-8")
        kwargs: dict = {"content": payload_bytes, "headers": headers}
        if switched:
            kwargs["timeout"] = httpx.Timeout(connect=CANDIDATE_CONNECT_TIMEOUT, read=900.0, write=60.0, pool=30.0)
        try:
            req = client.build_request("POST", url, **kwargs)
            resp = await client.send(req, stream=True)
        except httpx.TimeoutException as exc:
            log_usage({**logbase, "stream": stream, "status": 504, "ms": int((time.perf_counter() - t0) * 1000),
                       "error": "connect_timeout"})
            tried.append(label)
            msg = f"连接上游「{ch['name']}」超时：{type(exc).__name__}"
            last_failure = (504, "application/json", failure_json(msg, "gateway_timeout"))
            if idx == 0:
                return _error_response(protocol, 504, msg)
            idx += 1
            continue  # 候选连接超时：继续下一个候选
        except httpx.HTTPError as exc:
            log_usage({**logbase, "stream": stream, "status": 502, "ms": int((time.perf_counter() - t0) * 1000),
                       "error": "connect_failed"})
            tried.append(label)
            msg = f"无法连接上游「{ch['name']}」：{type(exc).__name__}"
            last_failure = (502, "application/json", failure_json(msg, "gateway_error"))
            if idx == 0:
                return _error_response(protocol, 502, msg)
            idx += 1
            continue  # 候选连接失败：继续下一个候选

        ct = resp.headers.get("content-type", "")
        media = ct.split(";")[0].strip() or "application/json"

        if resp.status_code == 200:
            extra = {"X-Gateway-Model": label}
            if switched:
                extra["X-Gateway-Fallback"] = "1"
            if stream:
                it, first, sniffed = await _peek_first_event(resp, SNIFF_TIMEOUT)
                if sniffed:
                    is_err, snippet = _parse_first_sse_event(first)
                    if is_err and _body_quota_hit(snippet) and idx < ensure_fallbacks() - 1:
                        await resp.aclose()
                        log_usage({**logbase, "stream": True, "status": 200, "ms": int((time.perf_counter() - t0) * 1000),
                                   "error": "quota_exhausted", "sniffed": True})
                        tried.append(label)
                        last_failure = (402, "application/json",
                                        failure_json("上游以 200 返回额度耗尽错误", "quota_exhausted"))
                        idx += 1
                        continue
                return _stream_response(resp, it=it, prefetch=first, media=media, t0=t0, logbase=logbase,
                                        extra_headers=extra)

            raw = await resp.aread()
            await resp.aclose()
            parsed = None
            if "json" in media:
                try:
                    parsed = json.loads(raw)
                except Exception:
                    parsed = None
            if parsed is not None:
                err_obj = extract_error_payload(parsed)
                if err_obj is not None and _body_quota_hit(
                        json.dumps({"error": err_obj}, ensure_ascii=False).encode("utf-8")):
                    if idx < ensure_fallbacks() - 1:
                        log_usage({**logbase, "stream": False, "status": 200, "ms": int((time.perf_counter() - t0) * 1000),
                                   "error": "quota_exhausted", "sniffed": True})
                        tried.append(label)
                        last_failure = (402, "application/json", raw)
                        idx += 1
                        continue
            acc: dict = {}
            if parsed is not None:
                _dig_usage(parsed, acc)
            row = {**logbase, "stream": False, "status": 200, "ms": int((time.perf_counter() - t0) * 1000)}
            row.update(acc)
            log_usage(row)
            return Response(content=raw, status_code=200, media_type=media, headers=extra)

        raw = await resp.aread()
        await resp.aclose()
        quota = is_quota_failure(resp.status_code, raw)
        log_usage({**logbase, "stream": stream, "status": resp.status_code,
                   "ms": int((time.perf_counter() - t0) * 1000),
                   "error": "quota_exhausted" if quota else "upstream_error"})
        tried.append(label)
        last_failure = (resp.status_code, media, raw)
        if quota and idx < ensure_fallbacks() - 1:
            idx += 1
            continue  # 额度类失败：换下一个候选
        return Response(content=raw, status_code=resp.status_code, media_type=media)

    if last_failure:
        status, media, raw = last_failure
        return Response(content=raw, status_code=status, media_type=media)
    return _error_response(protocol, 502, "没有可用的上游渠道")


# --------------------------------------------------------------------------- 网关接口：OpenAI


@app.get("/v1/models")
def list_models(request: Request):
    err = gateway_auth(request, "openai")
    if err:
        return err
    cfg = get_config()
    data = []
    for ch in cfg["channels"]:
        if not ch.get("enabled"):
            continue
        for m in ch.get("models", []):
            data.append({"id": label_of(ch, m), "object": "model", "created": 0, "owned_by": ch["name"]})
    return {"object": "list", "data": data}


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    err = gateway_auth(request, "openai")
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        return _error_response("openai", 400, "请求体不是合法 JSON")
    if not isinstance(body, dict) or not isinstance(body.get("model"), str):
        return _error_response("openai", 400, "缺少 model 字段")
    return await _proxy_with_fallback(
        request, protocol="openai", endpoint="/v1/chat/completions", body=body, suffix="/chat/completions"
    )


# --------------------------------------------------------------------------- 网关接口：Anthropic


@app.post("/v1/messages")
async def anthropic_messages(request: Request):
    err = gateway_auth(request, "anthropic")
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        return _error_response("anthropic", 400, "请求体不是合法 JSON")
    if not isinstance(body, dict) or not isinstance(body.get("model"), str):
        return _error_response("anthropic", 400, "缺少 model 字段")
    return await _proxy_with_fallback(
        request, protocol="anthropic", endpoint="/v1/messages", body=body, suffix="/messages"
    )


@app.post("/v1/messages/count_tokens")
async def anthropic_count_tokens(request: Request):
    err = gateway_auth(request, "anthropic")
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        return _error_response("anthropic", 400, "请求体不是合法 JSON")
    if not isinstance(body, dict) or not isinstance(body.get("model"), str):
        return _error_response("anthropic", 400, "缺少 model 字段")
    return await _proxy_with_fallback(
        request, protocol="anthropic", endpoint="/v1/messages/count_tokens", body=body, suffix="/messages/count_tokens"
    )


# --------------------------------------------------------------------------- 管理页 / 管理接口（仅本机）


@app.get("/")
def index_page():
    return FileResponse(UI_PATH, media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-cache"})


@app.get("/ui/app.css")
def ui_css():
    return FileResponse(UI_DIR / "app.css", media_type="text/css; charset=utf-8", headers={"Cache-Control": "no-cache"})


@app.get("/ui/app.js")
def ui_js():
    return FileResponse(UI_DIR / "app.js", media_type="text/javascript; charset=utf-8", headers={"Cache-Control": "no-cache"})


@app.get("/favicon.ico")
def favicon():
    return Response(status_code=204)


def _clean_name(value: Any, default: str = "") -> str:
    if isinstance(value, str) and value.strip():
        return value.strip()[:40]
    return default


def _clean_prefix(value: Any) -> str:
    if not isinstance(value, str):
        raise HTTPException(status_code=400, detail="前缀不能为空")
    p = value.strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,15}", p):
        raise HTTPException(status_code=400, detail="前缀只能由小写字母、数字、- 和 _ 组成，最长 16 位")
    return p


def _clean_base_url(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise HTTPException(status_code=400, detail="Base URL 不能为空")
    u = value.strip().rstrip("/")
    if not re.match(r"^https?://", u):
        raise HTTPException(status_code=400, detail="Base URL 必须以 http:// 或 https:// 开头")
    return u


def _clean_models(value: Any) -> list[str]:
    if not isinstance(value, list):
        raise HTTPException(status_code=400, detail="models 必须是数组")
    out: list[str] = []
    seen: set[str] = set()
    for raw in value:
        if not isinstance(raw, str):
            raise HTTPException(status_code=400, detail="模型 id 必须是字符串")
        m = raw.strip()
        if not m:
            continue
        if len(m) > 200:
            raise HTTPException(status_code=400, detail=f"模型 id 过长（上限 200 字符）：{m[:40]}…")
        if re.search(r"[\x00-\x1f\x7f]", m):
            raise HTTPException(status_code=400, detail="模型 id 不能包含控制字符或换行")
        if m not in seen:
            seen.add(m)
            out.append(m)
    if len(out) > MAX_MODELS_PER_CHANNEL:
        raise HTTPException(status_code=400, detail=f"单个渠道启用的模型数量超过上限 {MAX_MODELS_PER_CHANNEL}")
    return out


async def _json_body(request: Request) -> dict:
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="请求体不是合法 JSON")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体格式不正确")
    return body


def _find_channel(cfg: dict, cid: str) -> dict:
    ch = next((c for c in cfg["channels"] if c["id"] == cid), None)
    if ch is None:
        raise HTTPException(status_code=404, detail="渠道不存在")
    return ch


@app.get("/admin/api/state")
def admin_state(request: Request):
    require_local(request)
    cfg = get_config()
    return {
        "listen": f"http://127.0.0.1:{PORT}",
        "gatewayKey": cfg["gateway_key"],
        "autoFallback": bool(cfg.get("auto_fallback")),
        "channels": [public_channel(c) for c in cfg["channels"]],
        "fallback": {"order": list((cfg.get("fallback") or {}).get("order") or [])},
    }


@app.put("/admin/api/settings")
async def update_settings(request: Request):
    require_admin(request)
    body = await _json_body(request)

    def mutate(cfg: dict):
        if "auto_fallback" in body:
            cfg["auto_fallback"] = bool(body["auto_fallback"])
        return bool(cfg.get("auto_fallback"))

    cfg, auto = update_config(mutate)
    return {"autoFallback": auto}


@app.post("/admin/api/channels")
async def create_channel(request: Request):
    require_admin(request)
    body = await _json_body(request)
    prefix = _clean_prefix(body.get("prefix"))
    base_url = _clean_base_url(body.get("base_url"))
    name = _clean_name(body.get("name"), prefix)
    api_key = body.get("api_key").strip() if isinstance(body.get("api_key"), str) else ""
    quota_scope = _clean_quota_scope(body.get("quota_scope"))

    def mutate(cfg: dict) -> str:
        if any(c["prefix"] == prefix for c in cfg["channels"]):
            raise HTTPException(status_code=400, detail="该前缀已被其它渠道占用")
        used = {c["id"] for c in cfg["channels"]}
        cid = "ch_" + secrets.token_hex(3)
        while cid in used:
            cid = "ch_" + secrets.token_hex(3)
        cfg["channels"].append({
            "id": cid, "name": name, "prefix": prefix, "base_url": base_url, "api_key": api_key,
            "quota_scope": quota_scope,
            "enabled": True, "models": [], "available_models": [],
            "available_fetched_at": None, "available_source_url": None,
        })
        return cid

    cfg, cid = update_config(mutate)
    return public_channel(_find_channel(cfg, cid))


@app.put("/admin/api/channels/{cid}")
async def update_channel(cid: str, request: Request):
    require_admin(request)
    body = await _json_body(request)

    def mutate(cfg: dict) -> None:
        ch = _find_channel(cfg, cid)
        if isinstance(body.get("name"), str) and body["name"].strip():
            ch["name"] = body["name"].strip()[:40]
        if isinstance(body.get("prefix"), str):
            p = _clean_prefix(body["prefix"])
            if any(c["id"] != cid and c["prefix"] == p for c in cfg["channels"]):
                raise HTTPException(status_code=400, detail="该前缀已被其它渠道占用")
            ch["prefix"] = p
        if isinstance(body.get("base_url"), str):
            ch["base_url"] = _clean_base_url(body["base_url"])
        if body.get("clear_key") is True:
            ch["api_key"] = ""
        elif isinstance(body.get("api_key"), str) and body["api_key"].strip():
            ch["api_key"] = body["api_key"].strip()
        if "enabled" in body:
            ch["enabled"] = bool(body["enabled"])
        if "quota_scope" in body or "quotaScope" in body:
            ch["quota_scope"] = _clean_quota_scope(body.get("quota_scope", body.get("quotaScope")))
        if isinstance(body.get("models"), list):  # 兼容 v1 页面/脚本：PUT 渠道时顺便保存启用清单
            ch["models"] = _clean_models(body["models"])

    cfg, _ = update_config(mutate)
    return public_channel(_find_channel(cfg, cid))


@app.delete("/admin/api/channels/{cid}")
async def delete_channel(cid: str, request: Request):
    require_admin(request)

    def mutate(cfg: dict) -> None:
        ch = _find_channel(cfg, cid)
        cfg["channels"] = [c for c in cfg["channels"] if c["id"] != cid]
        order = list((cfg.get("fallback") or {}).get("order") or [])
        cfg["fallback"] = {"order": [k for k in order if not str(k).startswith(f"{cid}:")]}
        return ch["name"]

    cfg, _ = update_config(mutate)
    return {"ok": True, "removed": cid, "fallback": {"order": list(cfg["fallback"]["order"])}}


@app.put("/admin/api/channels/{cid}/models")
async def update_channel_models(cid: str, request: Request):
    require_admin(request)
    body = await _json_body(request)
    models = _clean_models(body.get("models", []))

    def mutate(cfg: dict) -> None:
        ch = _find_channel(cfg, cid)
        ch["models"] = models
        order = list((cfg.get("fallback") or {}).get("order") or [])
        cfg["fallback"] = {"order": normalize_order(cfg, order)}

    cfg, _ = update_config(mutate)
    return {"channel": public_channel(_find_channel(cfg, cid)), "fallback": {"order": list(cfg["fallback"]["order"])}}


@app.put("/admin/api/fallback")
async def update_fallback(request: Request):
    require_admin(request)
    body = await _json_body(request)
    raw_order = body.get("order")
    if not isinstance(raw_order, list):
        raise HTTPException(status_code=400, detail="order 必须是数组")
    keys = [k for k in raw_order if isinstance(k, str)]

    def mutate(cfg: dict) -> list[str]:
        cfg["fallback"] = {"order": normalize_order(cfg, keys)}
        return list(cfg["fallback"]["order"])

    cfg, order = update_config(mutate)
    return {"order": order}


@app.get("/admin/api/fallback/preview")
def preview_fallback(request: Request, model: str = ""):
    require_local(request)
    cfg = get_config()
    resolved = resolve_model(cfg, model)
    if isinstance(resolved, str):
        return {"model": model, "resolved": None, "inOrder": False, "candidates": [], "reason": resolved}
    ch, um = resolved
    key0 = order_key(ch["id"], um)
    order = list((cfg.get("fallback") or {}).get("order") or [])
    cands = fallback_candidates(
        cfg, ch, um, same_channel_allowed=(ch.get("quota_scope") != "channel")
    ) if cfg.get("auto_fallback") else []
    reason = ""
    if not cfg.get("auto_fallback"):
        reason = "额度耗尽自动切换已关闭"
    elif classify_model(um) not in FALLBACK_CLASSES:
        reason = "该模型类别不参与自动切换（仅语言模型 / 多模态理解模型参与）"
    elif key0 not in order:
        reason = "该模型不在切换顺序表中（透传模型不参与自动切换）"
    elif not cands:
        reason = "顺序表中它之后没有可用的同类模型"
    return {
        "model": model,
        "resolved": key0,
        "label": label_of(ch, um),
        "inOrder": key0 in order,
        "candidates": [label_of(c, m) for c, m in cands],
        "reason": reason,
    }


@app.get("/admin/api/classify")
def classify_endpoint(request: Request, model: str = ""):
    require_local(request)
    m = model.strip()
    return {"model": m, "category": classify_model(m) if m else "chat"}


def _candidate_model_urls(base_url: str) -> list[str]:
    base = base_url.rstrip("/")
    m = re.match(r"^(https?://[^/]+)(/.*)?$", base)
    origin = m.group(1) if m else base
    path = (m.group(2) or "") if m else ""
    out = []
    if path.endswith("/v1"):
        # 蚂蚁数科：OpenAI 兼容的模型列表在 /compatible-mode/v1/models
        out.append(origin + "/compatible-mode/v1/models")
    out.append(base + "/models")
    if not path.endswith("/v1"):
        out.append(origin + "/v1/models")
    seen: set[str] = set()
    res = []
    for u in out:
        if u not in seen:
            seen.add(u)
            res.append(u)
    return res


def _parse_models(data: Any) -> list[str]:
    items: list = []
    if isinstance(data, dict):
        for key in ("data", "models"):
            if isinstance(data.get(key), list):
                items = data[key]
                break
        else:
            result = data.get("result")
            if isinstance(result, dict) and isinstance(result.get("data"), list):
                items = result["data"]
    elif isinstance(data, list):
        items = data
    ids: list[str] = []
    for it in items:
        mid = it if isinstance(it, str) else None
        if isinstance(it, dict):
            mid = it.get("id") or it.get("model") or it.get("model_id") or it.get("name")
        if isinstance(mid, str) and mid and mid not in ids:
            ids.append(mid)
    return ids


@app.post("/admin/api/channels/{cid}/test")
async def test_channel(cid: str, request: Request):
    """测试连接并拉取上游模型列表；成功后把 available_models 落盘缓存（不覆盖已勾选的 models）。"""
    require_admin(request)
    cfg = get_config()
    ch = _find_channel(cfg, cid)
    if not ch.get("api_key"):
        return {"ok": False, "error": "请先填写并保存 API Key"}

    last_err = "未能拉取模型列表，可手动添加模型 id"
    for url in _candidate_model_urls(ch["base_url"]):
        try:
            r = await app.state.client.get(
                url,
                headers={"authorization": f"Bearer {ch['api_key']}", "accept": "application/json"},
                timeout=15.0,
            )
        except Exception as exc:  # noqa: BLE001
            last_err = f"{url} 连接失败：{type(exc).__name__}"
            continue
        if r.status_code == 200:
            try:
                data = r.json()
            except Exception:
                last_err = f"{url} 返回的不是 JSON"
                continue
            models = _parse_models(data)
            models = [m.strip() for m in models if isinstance(m, str) and m.strip() and len(m.strip()) <= 200
                      and not re.search(r"[\x00-\x1f\x7f]", m)][:2000]
            if models:
                fetched_at = datetime.now().astimezone().isoformat(timespec="seconds")

                def mutate(c: dict) -> None:
                    target = _find_channel(c, cid)
                    target["available_models"] = models
                    target["available_fetched_at"] = fetched_at
                    target["available_source_url"] = url

                try:
                    update_config(mutate)
                except Exception:
                    pass
                return {"ok": True, "url": url, "models": models, "fetchedAt": fetched_at}
            last_err = f"{url} 返回 200，但没有解析到模型列表"
        else:
            text = r.text[:200].replace("\n", " ").strip()
            last_err = f"{url} → HTTP {r.status_code}：{text or '无响应体'}"
    return {"ok": False, "error": last_err}


@app.post("/admin/api/gateway-key/rotate")
async def rotate_gateway_key(request: Request):
    require_admin(request)

    def mutate(cfg: dict) -> str:
        cfg["gateway_key"] = new_gateway_key()
        return cfg["gateway_key"]

    _, key = update_config(mutate)
    return {"gatewayKey": key}


@app.get("/admin/api/usage")
def admin_usage(request: Request, limit: int = 100):
    require_local(request)
    limit = max(1, min(limit, 500))
    return {"items": read_usage_tail(limit)}


if __name__ == "__main__":
    try:
        uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning", access_log=False)
    except KeyboardInterrupt:
        sys.exit(0)