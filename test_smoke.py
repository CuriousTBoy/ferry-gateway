"""端到端冒烟测试（v2）：用本地 mock 上游验证网关全链路，不访问外网、不需要真实 Key。

运行： .venv\\Scripts\\python.exe test_smoke.py
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

BASE_DIR = Path(__file__).resolve().parent
MOCK_KEY = "mock-key-1234"
ADMIN = {"X-Gateway-Admin": "1"}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# --------------------------------------------------------------------------- mock 上游

mock_app = FastAPI()
mock_last_headers: dict = {}


def _check_bearer(request: Request):
    return request.headers.get("authorization") == f"Bearer {MOCK_KEY}"


@mock_app.get("/v1/models")
@mock_app.get("/compatible-mode/v1/models")
async def mock_models(request: Request):
    if not _check_bearer(request):
        return JSONResponse({"error": {"message": "bad key"}}, status_code=401)
    return {"object": "list", "data": [{"id": "qwen3.6-plus"}, {"id": "deepseek-v4-flash"}, {"id": "m1"}]}


@mock_app.post("/v1/chat/completions")
async def mock_chat(request: Request):
    if not _check_bearer(request):
        return JSONResponse({"error": {"message": "bad key"}}, status_code=401)
    body = await request.json()
    model = body.get("model")
    if model == "quota-1" or model == "quota-2" or model == "quota-tx":
        return JSONResponse(
            {"error": {"type": "permission_error", "code": "401008",
                       "message_zh": "服务免费体验额度已耗尽，且未开启后付费，无法正常访问"}},
            status_code=402,
        )
    if model == "err400-4020":
        return JSONResponse({"error": {"type": "invalid_request_error",
                                       "message": "max_tokens 4020 exceeds the limit of 4096"}}, status_code=400)
    if model == "err200-quota":
        async def gen():
            yield b'data: {"error":{"code":"401008","message":"quota exhausted"}}\n\n'
            yield b"data: [DONE]\n\n"
        return StreamingResponse(gen(), media_type="text/event-stream")
    if body.get("stream"):
        async def gen():
            yield b'data: {"id":"c1","choices":[{"delta":{"role":"assistant"}}]}\n\n'
            yield b'data: {"id":"c1","choices":[{"delta":{"content":"\\u4f60"}}]}\n\n'
            yield ('data: ' + json.dumps({"id": "c1", "choices": [{"delta": {"content": "好"}, "finish_reason": "stop"}],
                                          "usage": {"prompt_tokens": 9, "completion_tokens": 2}}) + "\n\n").encode()
            yield b'data: [DONE]\n\n'
        return StreamingResponse(gen(), media_type="text/event-stream")
    return {
        "id": "c1",
        "object": "chat.completion",
        "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": f"你好！我是 {model}"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 9, "completion_tokens": 12, "total_tokens": 21},
    }


@mock_app.post("/v1/messages")
async def mock_messages(request: Request):
    if request.headers.get("x-api-key") != MOCK_KEY:
        return JSONResponse({"type": "error", "error": {"type": "authentication_error", "message": "bad x-api-key"}}, status_code=401)
    body = await request.json()
    model = body.get("model")
    if model == "quota-anth":
        return JSONResponse({"type": "error", "error": {"type": "rate_limit_error", "message": "rate limit: quota exhausted"}},
                            status_code=429)
    if model == "err200-anth":
        async def gen():
            yield ('event: error\ndata: ' + json.dumps({"type": "error", "error": {"type": "overloaded_error", "message": "额度已用完"}},
                                                       ensure_ascii=False) + "\n\n").encode("utf-8")
            yield b"event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n"
        return StreamingResponse(gen(), media_type="text/event-stream")
    if body.get("stream"):
        async def gen():
            yield ('event: message_start\ndata: ' + json.dumps({"type": "message_start", "message": {"id": "m1", "model": model, "usage": {"input_tokens": 12, "output_tokens": 1}}}) + "\n\n").encode()
            yield ('event: content_block_delta\ndata: ' + json.dumps({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "你好"}}) + "\n\n").encode()
            yield ('event: message_delta\ndata: ' + json.dumps({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 2}}) + "\n\n").encode()
            yield b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
        return StreamingResponse(gen(), media_type="text/event-stream")
    return {
        "id": "m1",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": f"来自 Anthropic 协议的 {model}"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 12, "output_tokens": 5},
    }


# --------------------------------------------------------------------------- 测试驱动


def run_server(app, port: int) -> uvicorn.Server:
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="critical", access_log=False))
    threading.Thread(target=server.run, daemon=True).start()
    deadline = time.time() + 15
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    if not server.started:
        raise RuntimeError(f"服务未能在端口 {port} 启动")
    return server


def main() -> int:
    tmp_dir = tempfile.mkdtemp(prefix="gw-smoke-")
    os.environ["GATEWAY_DATA_DIR"] = tmp_dir
    sys.path.insert(0, str(BASE_DIR))
    import app as gateway  # noqa: E402  (必须在设置环境变量之后导入)

    gw_port = free_port()
    mock_port = free_port()
    dead_port = free_port()  # 不监听，用于测试「候选渠道连不上」
    mock_server = run_server(mock_app, mock_port)
    gw_server = run_server(gateway.app, gw_port)

    gw = f"http://127.0.0.1:{gw_port}"
    mock = f"http://127.0.0.1:{mock_port}"
    passed = 0

    def check(name: str, cond: bool, detail: str = ""):
        nonlocal passed
        if not cond:
            raise AssertionError(f"FAIL {name} {detail}")
        passed += 1
        print(f"  ok  {name}")

    # 渠道级额度：quota_scope=channel 时排除同渠道/同源 base_url 的候选，跨渠道仍可切换
    qcfg = {
        "channels": [
            {"id": "fc", "prefix": "freecode", "base_url": "http://127.0.0.1:18600/freecode/v1",
             "api_key": "k", "enabled": True, "models": ["m1", "m2"], "quota_scope": "channel"},
            {"id": "dup", "prefix": "dup", "base_url": "http://127.0.0.1:18600/freecode/v1/",
             "api_key": "k", "enabled": True, "models": ["m3"]},
            {"id": "other", "prefix": "other", "base_url": "http://127.0.0.1:18600/loomy/v1",
             "api_key": "k", "enabled": True, "models": ["m4"]},
        ],
        "fallback": {"order": ["fc:m1", "fc:m2", "dup:m3", "other:m4"]},
    }
    fc_ch = qcfg["channels"][0]
    check("quota_scope=channel 仅跨渠道回退，不串联同渠道模型",
          [m for _, m in gateway.fallback_candidates(
              qcfg, fc_ch, "m1", same_channel_allowed=(fc_ch.get("quota_scope") != "channel"))] == ["m4"])
    check("默认 model 级额度保留同渠道向后候选",
          [m for _, m in gateway.fallback_candidates(qcfg, fc_ch, "m1")] == ["m2", "m3", "m4"])

    try:
        with httpx.Client(timeout=30) as c:
            def adm(method: str, path: str, **kw):
                h = dict(ADMIN)
                h.update(kw.pop("headers", {}))
                return c.request(method, f"{gw}/admin/api{path}", headers=h, **kw)

            # ---------- 1. 初始状态 / 页面 / 安全头
            r = c.get(f"{gw}/")
            check("管理页可访问", r.status_code == 200 and "text/html" in r.headers.get("content-type", ""))
            check("管理页引用拆分后的 ui/app.css 与 ui/app.js",
                  'href="ui/app.css"' in r.text and 'src="ui/app.js"' in r.text)
            rc = c.get(f"{gw}/ui/app.css")
            check("样式表 ui/app.css 可访问且含设计 token",
                  rc.status_code == 200 and "text/css" in rc.headers.get("content-type", "")
                  and ":root" in rc.text and "--font-sans" in rc.text)
            rj = c.get(f"{gw}/ui/app.js")
            check("脚本 ui/app.js 可访问且含 hash 路由",
                  rj.status_code == 200 and "javascript" in rj.headers.get("content-type", "")
                  and "applyRoute" in rj.text and "beforeunload" in rj.text)
            state = c.get(f"{gw}/admin/api/state").json()
            key = state["gatewayKey"]
            check("首次启动自动生成网关 Key", key.startswith("sk-local-") and len(key) > 20)
            check("初始渠道含预置 ant/tx 且无 Key、无可用模型缓存",
                  [ch["id"] for ch in state["channels"]] == ["ant", "tx"]
                  and all(ch["hasKey"] is False and ch["availableModels"] == [] for ch in state["channels"]))
            check("初始 fallback.order 为空", state["fallback"] == {"order": []})

            r = c.post(f"{gw}/admin/api/gateway-key/rotate", content="x=1",
                       headers={"content-type": "text/plain", "origin": "https://evil.example"})
            check("无管理头的跨站 POST 被拒绝(403)且 Key 不变",
                  r.status_code == 403 and c.get(f"{gw}/admin/api/state").json()["gatewayKey"] == key)
            r = c.post(f"{gw}/admin/api/gateway-key/rotate", headers={**ADMIN, "host": "evil.example"})
            check("非本机 Host 被拒绝(403)", r.status_code == 403)
            H = {"Authorization": f"Bearer {key}"}

            # ---------- 2. 配置渠道（旧 PUT 接口兼容 models 字段）
            r = adm("PUT", "/channels/ant", json={
                "name": "蚂蚁数科 DT MaaS", "base_url": f"{mock}/v1", "api_key": MOCK_KEY, "enabled": True,
                "models": ["quota-1", "quota-2", "m1", "err400-4020", "err200-quota", "err200-anth"],
            })
            ch = r.json()
            check("保存渠道只回显 hasKey 与末四位指纹",
                  r.status_code == 200 and ch["hasKey"] is True and ch["keyHint"] == "…1234" and "api_key" not in ch)
            cfg_text = (Path(tmp_dir) / "config.json").read_text(encoding="utf-8")
            check("Key 写入本地配置文件", MOCK_KEY in cfg_text)
            check("管理页状态接口不泄露渠道 Key 明文", MOCK_KEY not in c.get(f"{gw}/admin/api/state").text)
            r = adm("PUT", "/channels/tx", json={
                "name": "腾讯云 TokenHub", "base_url": f"{mock}/v1", "api_key": MOCK_KEY, "enabled": True,
                "models": ["quota-tx", "tx-m1"],
            })
            order = adm("GET", "/state").json()["fallback"]["order"]
            check("保存模型后 fallback.order 按渠道顺序自动生成",
                  order == ["ant:quota-1", "ant:quota-2", "ant:m1", "ant:err400-4020", "ant:err200-quota", "ant:err200-anth",
                            "tx:quota-tx", "tx:tx-m1"], str(order))

            # ---------- 3. 测试连接：持久化 available_models / 分类
            t = adm("POST", "/channels/ant/test").json()
            check("测试连接拉取到模型列表", t.get("ok") is True and "qwen3.6-plus" in t.get("models", []), str(t))
            st = adm("GET", "/state").json()
            ant = next(x for x in st["channels"] if x["id"] == "ant")
            check("available_models 与 fetchedAt 落盘，且不清空已启用 models",
                  ant["availableModels"] == ["qwen3.6-plus", "deepseek-v4-flash", "m1"] and bool(ant["availableFetchedAt"])
                  and len(ant["models"]) == 6, str(ant.get("availableModels")))
            check("state 下发后端分类结果", ant["modelCategories"].get("qwen3.6-plus") == "chat")
            check("分类接口可用", c.get(f"{gw}/admin/api/classify?model=hy-vision-1").json()["category"] == "vision")

            # ---------- 4. 网关鉴权与 /v1/models
            check("无 Key 调 /v1/models 返回 401", c.get(f"{gw}/v1/models").status_code == 401)
            r = c.get(f"{gw}/v1/models", headers=H)
            ids = [m["id"] for m in r.json()["data"]]
            check("/v1/models 广播 前缀/模型id", ids[0] == "ant/quota-1" and "tx/tx-m1" in ids and len(ids) == 8, str(ids))

            # ---------- 5. 非流式 / 流式透传（OpenAI + Anthropic）
            r = c.post(f"{gw}/v1/chat/completions", headers=H,
                       json={"model": "ant/m1", "messages": [{"role": "user", "content": "hi"}]})
            data = r.json()
            check("chat 非流式透传并把上游 model 改成裸 id",
                  r.status_code == 200 and data["model"] == "m1" and "m1" in data["choices"][0]["message"]["content"], data)
            chunks = []
            with c.stream("POST", f"{gw}/v1/chat/completions", headers=H,
                          json={"model": "ant/m1", "stream": True, "messages": [{"role": "user", "content": "hi"}]}) as r:
                check("chat 流式返回 200", r.status_code == 200)
                for chunk in r.iter_bytes():
                    chunks.append(chunk)
            body = b"".join(chunks).decode("utf-8")
            check("chat 流式原样包含 SSE 数据与 [DONE]", "\\u4f60" in body and "[DONE]" in body, body[:200])

            r = c.post(f"{gw}/v1/messages", headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
                       json={"model": "ant/m1", "max_tokens": 64, "messages": [{"role": "user", "content": "hi"}]})
            data = r.json()
            check("messages 非流式透传", r.status_code == 200 and data["type"] == "message" and data["model"] == "m1", data)
            text = ""
            with c.stream("POST", f"{gw}/v1/messages", headers={"x-api-key": key},
                          json={"model": "ant/m1", "max_tokens": 64, "stream": True, "messages": [{"role": "user", "content": "hi"}]}) as r:
                for chunk in r.iter_bytes():
                    text += chunk.decode("utf-8", "ignore")
            check("messages 流式透传", "event: message_start" in text and "message_stop" in text, text[:200])

            # ---------- 6. 错误分支
            r = c.post(f"{gw}/v1/chat/completions", headers=H, json={"model": "ant/未勾选的模型", "messages": []})
            check("未启用模型被 400 拦下", r.status_code == 400 and "清单" in r.text)
            r = c.post(f"{gw}/v1/messages", headers={"x-api-key": "wrong"})
            check("Anthropic 错误格式 401", r.status_code == 401 and r.json()["type"] == "error")

            # ---------- 7. 自动切换：按 order 顺序 + preview 一致性
            pv = c.get(f"{gw}/admin/api/fallback/preview?model=ant/quota-1").json()
            check("preview 给出按 order 的候选（同渠道向后）",
                  pv["candidates"][:3] == ["ant/quota-2", "ant/m1", "ant/err400-4020"] or pv["candidates"][:3] == ["ant/quota-2", "ant/m1", "ant/err200-quota"], str(pv))
            r = c.post(f"{gw}/v1/chat/completions", headers=H,
                       json={"model": "ant/quota-1", "messages": [{"role": "user", "content": "hi"}]})
            data = r.json()
            check("额度耗尽(402)沿顺序表跳过同样耗尽的候选，落到下一个可用模型返回 200",
                  r.status_code == 200 and data["choices"][0]["message"]["role"] == "assistant"
                  and data["model"] == "m1" and r.headers.get("x-gateway-model") == "ant/m1"
                  and r.headers.get("x-gateway-fallback") == "1", f"{r.status_code} {data}")

            # ---------- 8. 非额度 4xx 不误判（max_tokens 4020 含 "402"）
            r = c.post(f"{gw}/v1/chat/completions", headers=H, json={"model": "ant/err400-4020", "messages": []})
            check("max_tokens 4020 不被误判为额度错误（原样 400 透传、不切换）",
                  r.status_code == 400 and "4020" in r.text and r.headers.get("x-gateway-model") is None, r.text[:120])

            # ---------- 9. 调整顺序后候选随顺序变化（PUT /fallback）
            r = adm("PUT", "/fallback", json={"order": ["tx:tx-m1", "ant:quota-1", "tx:quota-tx", "ant:m1", "bogus:xx"]})
            order = r.json()["order"]
            check("保存切换顺序：悬空引用剔除、缺失启用模型追加到末尾",
                  order[:5] == ["tx:tx-m1", "ant:quota-1", "tx:quota-tx", "ant:m1", "ant:quota-2"]
                  and "bogus:xx" not in order and len(order) == 8, str(order))
            pv = c.get(f"{gw}/admin/api/fallback/preview?model=ant/quota-1").json()
            check("preview 与保存后的顺序一致（跨渠道按顺序）", pv["candidates"][:2] == ["tx/quota-tx", "ant/m1"], str(pv))
            r = c.post(f"{gw}/v1/chat/completions", headers=H, json={"model": "ant/quota-1", "messages": []})
            check("切换按新顺序跨渠道进行（quota-1 → tx/quota-tx → ant/m1）",
                  r.status_code == 200 and r.headers.get("x-gateway-model") == "ant/m1"
                  and r.headers.get("x-gateway-fallback") == "1", f"{r.status_code} {r.text[:120]}")

            # ---------- 10. 200 流内首帧额度错误 → 嗅探并切换
            adm("PUT", "/fallback", json={"order": ["ant:err200-quota", "ant:m1", "ant:err200-anth", "tx:tx-m1"]})
            with c.stream("POST", f"{gw}/v1/chat/completions", headers=H,
                          json={"model": "ant/err200-quota", "stream": True, "messages": []}) as r:
                body = r.read().decode("utf-8")
                hdr_model = r.headers.get("x-gateway-model")
                hdr_fb = r.headers.get("x-gateway-fallback")
            check("上游 200 但首帧报额度错误时切换并只让客户端收到成功流",
                  '"quota exhausted"' not in body and "\\u4f60" in body and "[DONE]" in body
                  and hdr_model == "ant/m1" and hdr_fb == "1", f"{hdr_model} {hdr_fb} {body[:120]}")
            with c.stream("POST", f"{gw}/v1/messages", headers={"x-api-key": key},
                          json={"model": "ant/err200-anth", "max_tokens": 32, "stream": True, "messages": []}) as r:
                body = r.read().decode("utf-8")
                hdr_model = r.headers.get("x-gateway-model")
                hdr_fb = r.headers.get("x-gateway-fallback")
            check("Anthropic event: error 首帧同样嗅探切换",
                  "event: message_start" in body and hdr_model == "tx/tx-m1" and hdr_fb == "1",
                  f"{hdr_model} {hdr_fb} {body[:120]}")

            # ---------- 11. 新增自定义渠道 + 坏候选连接失败继续下一个
            r = adm("POST", "/channels", json={"name": "Dead", "prefix": "dead", "base_url": f"http://127.0.0.1:{dead_port}/v1",
                                              "api_key": "sk-dead-1234"})
            created = r.json()
            dead_id = created.get("id", "")
            check("新增自定义渠道生成 ch_ 前缀 id", r.status_code == 200 and dead_id.startswith("ch_") and created["prefix"] == "dead", str(created))
            check("新增渠道前缀冲突返回 400", adm("POST", "/channels", json={"name": "X", "prefix": "dead", "base_url": f"{mock}/v1"}).status_code == 400)
            check("新增渠道非法前缀返回 400", adm("POST", "/channels", json={"name": "X", "prefix": "Bad Prefix!", "base_url": f"{mock}/v1"}).status_code == 400)
            check("新增渠道非法 URL 返回 400", adm("POST", "/channels", json={"name": "X", "prefix": "xx", "base_url": "ftp://x"}).status_code == 400)
            r = adm("PUT", f"/channels/{dead_id}/models", json={"models": ["dead-m"]})
            check("渠道模型接口保存启用清单并同步顺序", r.status_code == 200 and f"{dead_id}:dead-m" in r.json()["fallback"]["order"])
            adm("PUT", "/fallback", json={"order": ["ant:quota-1", f"{dead_id}:dead-m", "ant:m1"]})
            t0 = time.perf_counter()
            r = c.post(f"{gw}/v1/chat/completions", headers=H, json={"model": "ant/quota-1", "messages": []})
            dt = time.perf_counter() - t0
            check("候选渠道连接失败时继续尝试下一个候选并返回 200",
                  r.status_code == 200 and r.headers.get("x-gateway-model") == "ant/m1"
                  and r.headers.get("x-gateway-fallback") == "1" and dt < 15, f"{r.status_code} {r.text[:120]} {dt:.2f}s")
            r = adm("DELETE", f"/channels/{dead_id}")
            st = adm("GET", "/state").json()
            check("删除渠道并级联清理 fallback.order",
                  r.status_code == 200 and all(x["id"] != dead_id for x in st["channels"])
                  and all(not k.startswith(dead_id + ":") for k in st["fallback"]["order"]))
            check("删除不存在的渠道返回 404", adm("DELETE", "/channels/no-such").status_code == 404)

            # ---------- 12. 预览边界：透传模型 / 关闭开关 / 非 chat 类
            adm("PUT", "/channels/tx", json={"models": ["quota-tx", "tx-m1", "hy-vision-1"]})
            pv = c.get(f"{gw}/admin/api/fallback/preview?model=tx/hy-vision-1").json()
            check("vision 模型只在同类中找候选（不会选 chat 模型）", pv["candidates"] == [], str(pv))
            pv = c.get(f"{gw}/admin/api/fallback/preview?model=tx/not-enabled-xyz").json()
            check("未启用模型预览返回原因", pv["candidates"] == [] and "不" in pv.get("reason", ""), str(pv))
            adm("PUT", "/settings", json={"auto_fallback": False})
            check("关闭自动切换后 preview 无候选", c.get(f"{gw}/admin/api/fallback/preview?model=ant/quota-1").json()["candidates"] == [])
            r = c.post(f"{gw}/v1/chat/completions", headers=H, json={"model": "ant/quota-1", "messages": []})
            check("关闭开关后 402 原样透传", r.status_code == 402 and "401008" in r.text)
            adm("PUT", "/settings", json={"auto_fallback": True})

            # ---------- 13. 并发写不丢更新（HTTP 级 + 直接锁压测）
            lost = 0
            for i in range(10):
                async def dual(i=i):
                    async with httpx.AsyncClient(timeout=30) as ac:
                        await asyncio.gather(
                            ac.put(f"{gw}/admin/api/channels/ant", json={"name": f"ant-{i}"}, headers=ADMIN),
                            ac.put(f"{gw}/admin/api/channels/tx", json={"name": f"tx-{i}"}, headers=ADMIN),
                        )
                asyncio.run(dual())
                st = {x["id"]: x["name"] for x in adm("GET", "/state").json()["channels"]}
                if st.get("ant") != f"ant-{i}" or st.get("tx") != f"tx-{i}":
                    lost += 1
            check("并发保存两个渠道不丢更新（10 轮）", lost == 0, f"lost={lost}")

            def bump(n):
                for _ in range(n):
                    gateway.update_config(lambda cfg: cfg.__setitem__("_counter", cfg.get("_counter", 0) + 1))
            with ThreadPoolExecutor(max_workers=8) as ex:
                list(ex.map(bump, [25] * 8))
            cfg_now = gateway.get_config()
            check("多线程并发 update_config 200 次增量无丢失", cfg_now.get("_counter") == 200, str(cfg_now.get("_counter")))

            snap_before = gateway.get_config()
            snap_same = gateway.get_config()
            old_auto = snap_before.get("auto_fallback")
            check("get_config 返回缓存只读快照（重复读取不复制）", snap_same is snap_before)
            gateway.update_config(lambda cfg: cfg.__setitem__("auto_fallback", not cfg["auto_fallback"]))
            snap_after = gateway.get_config()
            check("配置更新后旧快照保持不变（并发请求读到一致配置）",
                  snap_before.get("auto_fallback") == old_auto
                  and snap_after is not snap_before
                  and snap_after.get("auto_fallback") == (not old_auto))
            gateway.update_config(lambda cfg: cfg.__setitem__("auto_fallback", old_auto))

            # ---------- 13b. 成功请求不预计算 fallback 候选
            orig_fc = gateway.fallback_candidates
            fc_calls = {"n": 0}

            def counting_fc(*args, **kwargs):
                fc_calls["n"] += 1
                return orig_fc(*args, **kwargs)

            gateway.fallback_candidates = counting_fc
            try:
                adm("PUT", "/fallback", json={"order": ["ant:quota-1", "ant:m1"]})
                r_ok = c.post(f"{gw}/v1/chat/completions", headers=H, json={"model": "ant/m1", "messages": []})
                calls_after_ok = fc_calls["n"]
                r_fb = c.post(f"{gw}/v1/chat/completions", headers=H, json={"model": "ant/quota-1", "messages": []})
                calls_after_fb = fc_calls["n"]
            finally:
                gateway.fallback_candidates = orig_fc
            check("成功请求不计算 fallback 候选，额度失败时才按需展开",
                  r_ok.status_code == 200 and calls_after_ok == 0
                  and r_fb.status_code == 200 and calls_after_fb == 1
                  and r_fb.headers.get("x-gateway-fallback") == "1",
                  f"ok={calls_after_ok} fb={calls_after_fb} status={r_fb.status_code}")
            adm("PUT", "/fallback", json={"order": ["ant:quota-1", "ant:quota-2", "ant:m1"]})

            # ---------- 14. 配置热更新（外部改文件）与损坏自救
            cfg_disk = json.loads((Path(tmp_dir) / "config.json").read_text(encoding="utf-8"))
            cfg_disk["auto_fallback"] = False
            (Path(tmp_dir) / "config.json").write_text(json.dumps(cfg_disk, ensure_ascii=False, indent=2), encoding="utf-8")
            check("外部改 config.json 后下一次读取生效（缓存按 inode/mtime/size 失效）",
                  adm("GET", "/state").json()["autoFallback"] is False)
            cfg_disk["auto_fallback"] = True
            (Path(tmp_dir) / "config.json").write_text(json.dumps(cfg_disk, ensure_ascii=False, indent=2), encoding="utf-8")
            (Path(tmp_dir) / "config.json").write_text("{bad json", encoding="utf-8")
            r1 = c.get(f"{gw}/admin/api/state")
            r2 = c.get(f"{gw}/v1/models", headers=H)
            check("配置损坏时管理接口与网关返回 503 且带修复提示",
                  r1.status_code == 503 and "bak" in r1.text and r2.status_code == 503, f"{r1.status_code} {r2.status_code}")
            shutil.copyfile(Path(tmp_dir) / "config.json.bak", Path(tmp_dir) / "config.json")
            check("用 config.json.bak 恢复后服务恢复", adm("GET", "/state").status_code == 200)

            # ---------- 15. 保存配置耗时（目录 ACL 一次收紧后不再逐次 icacls）
            def write_once():
                with gateway._CONFIG_LOCK:
                    gateway._write_config_locked(gateway.get_config())
            for _ in range(3):
                write_once()
            times = []
            for _ in range(30):
                t0 = time.perf_counter()
                write_once()
                times.append((time.perf_counter() - t0) * 1000)
            times.sort()
            med = times[len(times) // 2]
            check("save_config 中位耗时 < 20ms（不再逐次跑 icacls）", med < 20, f"median={med:.1f}ms max={times[-1]:.1f}ms")
            acl = subprocess.run(["icacls", str(Path(tmp_dir) / "config.json")],
                                 capture_output=True, text=True, encoding="mbcs", errors="ignore").stdout
            check("config.json ACL 仅当前用户（不继承 SYSTEM/Administrators）",
                  "SYSTEM" not in acl and "Administrators" not in acl and os.environ.get("USERNAME", "") in acl, acl)
            usg = Path(tmp_dir) / "usage.jsonl"
            if usg.exists():
                acl_u = subprocess.run(["icacls", str(usg)],
                                       capture_output=True, text=True, encoding="mbcs", errors="ignore").stdout
                check("usage.jsonl 同样继承收紧后的 ACL", "SYSTEM" not in acl_u and "Administrators" not in acl_u, acl_u)

            # ---------- 16. 用量日志：尾部读取、轮转、客户端断开
            r = c.post(f"{gw}/v1/chat/completions", headers=H, json={"model": "ant/m1", "messages": []})
            time.sleep(0.2)
            items = c.get(f"{gw}/admin/api/usage?limit=500").json()["items"]
            check("用量日志记录切换尝试与成功行（含 quota_exhausted / fallback_used）",
                  any(i.get("error") == "quota_exhausted" and i.get("sniffed") for i in items)
                  and any(i.get("fallback_used") for i in items)
                  and any(i.get("prompt_tokens") == 9 and i.get("completion_tokens") == 12 for i in items))
            check("用量日志记录候选连接失败", any(i.get("error") == "connect_failed" for i in items))
            # 直接写 5000 行，验证尾部读取仍返回最近 100 条
            with usg.open("a", encoding="utf-8") as fh:
                for i in range(5000):
                    fh.write(json.dumps({"ts": "2026-12-26T12:00:00+08:00", "model": f"bulk-{i}", "status": 200}) + "\n")
            got = c.get(f"{gw}/admin/api/usage?limit=100").json()["items"]
            check("用量尾部读取返回最后 100 条", len(got) == 100 and got[0]["model"] == "bulk-4999", f"{len(got)} {got[0] if got else None}")
            gateway.USAGE_MAX_BYTES = 1024
            for i in range(3):
                gateway.log_usage({"model": f"rot-{i}", "status": 200})
            gateway.USAGE_MAX_BYTES = 5 * 1024 * 1024
            check("用量日志超过阈值后轮转到 usage.jsonl.1 且新日志继续可写",
                  (Path(tmp_dir) / "usage.jsonl.1").exists() and '"rot-2"' in (Path(tmp_dir) / "usage.jsonl").read_text(encoding="utf-8")
                  and '"bulk-4999"' in (Path(tmp_dir) / "usage.jsonl.1").read_text(encoding="utf-8"))

            # ---------- 17. 旧配置迁移（独立进程 + 独立数据目录）
            legacy_dir = tempfile.mkdtemp(prefix="gw-legacy-")
            legacy = {
                "gateway_key": "sk-local-legacykey00000000000000000000",
                "auto_fallback": True,
                "channels": [
                    {"id": "ant", "name": "蚂蚁", "prefix": "ant", "base_url": "https://a.example/v1", "api_key": "k-a", "enabled": True,
                     "models": ["a1", "a2"]},
                    {"id": "tx", "name": "腾讯", "prefix": "tx", "base_url": "https://b.example/v1", "api_key": "", "enabled": True,
                     "models": ["b1"]},
                ],
            }
            (Path(legacy_dir) / "config.json").write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
            code = ("import json, app; c=app.get_config(); print(json.dumps({'order': c['fallback']['order'], "
                    "'avail': [ch.get('available_models') for ch in c['channels']], 'key': c['gateway_key']}))")
            env = dict(os.environ, GATEWAY_DATA_DIR=legacy_dir)
            out = subprocess.run([sys.executable, "-c", code], cwd=str(BASE_DIR), env=env, capture_output=True, text=True, timeout=60)
            try:
                mig = json.loads(out.stdout.strip().splitlines()[-1])
            except Exception:
                mig = {"raw": out.stdout + out.stderr}
            check("旧配置自动迁移：order 按渠道+模型顺序生成、补 available_models、保留原 Key",
                  mig.get("order") == ["ant:a1", "ant:a2", "tx:b1"] and mig.get("avail") == [[], []]
                  and mig.get("key") == legacy["gateway_key"], str(mig))
            check("迁移时保留迁移前备份 config.json.bak",
                  (Path(legacy_dir) / "config.json.bak").exists()
                  and json.loads((Path(legacy_dir) / "config.json.bak").read_text(encoding="utf-8")) == legacy)
            shutil.rmtree(legacy_dir, ignore_errors=True)

            # ---------- 18. 网关 Key 轮换（带管理头）
            r = adm("POST", "/gateway-key/rotate")
            new_key = r.json()["gatewayKey"]
            check("轮换网关 Key 后旧 Key 401、新 Key 可用",
                  r.status_code == 200 and new_key != key
                  and c.get(f"{gw}/v1/models", headers=H).status_code == 401
                  and c.get(f"{gw}/v1/models", headers={"Authorization": f"Bearer {new_key}"}).status_code == 200)

        print(f"\n全部通过：{passed} 项")
        return 0
    finally:
        gw_server.should_exit = True
        mock_server.should_exit = True
        time.sleep(0.3)
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())