"""管理页 UI 验收测试（Playwright，隔离临时数据目录 + 随机端口，不读写真实 data/、不触碰 18901）。

用法：
    python test_ui.py          # 依次跑 A（接近真实：2 渠道 175 模型）与 B（压力：564 已启用模型）
    python test_ui.py A|B      # 只跑一个数据集

覆盖：对比度 / 热区 / label / 页签 ARIA 与键盘 / 草稿保真 / 焦点 / 防重入 / 预览策略 / hash 路由 /
      脏保护 / 长列表可达 / 移动端 375 / 三态（引导失败重试、用量首开骨架）/ 网关示例 / 性能预算 / 静态扫描。
"""
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

PROJECT = Path(__file__).resolve().parent
SHOTS = Path(os.getenv("FERRY_UI_SHOTS", r"D:\Documents\产出\ferry-gateway\ui-audit\shots-after"))


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def make_available():
    names = []
    names += [f"qwen3.6-plus-{i:02d}" for i in range(1, 41)]
    names += [f"deepseek-v4-flash-{i:02d}" for i in range(1, 31)]
    names += [f"hunyuan-turbos-{i:02d}" for i in range(1, 26)]
    names += [f"kimi-k3-turbo-{i:02d}" for i in range(1, 23)]
    names += [f"qwen3-vl-vision-{i:02d}" for i in range(1, 21)]
    names += [f"text-embed-{i:02d}" for i in range(1, 16)]
    names += [f"asr-audio-{i:02d}" for i in range(1, 11)]
    names += [f"flux-image-{i:02d}" for i in range(1, 11)]
    names.append("glm-5-chat-01")
    assert len(names) == 173, len(names)
    return names


def build_config(ds: str):
    if ds == "A":
        avail = make_available()
        return {
            "gateway_key": "sk-local-uitestkey0000000000000000000000",
            "auto_fallback": True,
            "channels": [
                {"id": "ant", "name": "蚂蚁数科 DT MaaS", "prefix": "ant",
                 "base_url": "http://127.0.0.1:9/v1", "api_key": "", "enabled": True,
                 "models": [], "available_models": [], "available_fetched_at": None, "available_source_url": None},
                {"id": "tx", "name": "腾讯云 TokenHub", "prefix": "tx",
                 "base_url": "http://127.0.0.1:9/v1", "api_key": "sk-uitest-X3c2", "enabled": True,
                 "models": ["hy4-flash", "deepseek-v4.1-flash"],
                 "available_models": avail, "available_fetched_at": "2026-12-26T14:10:00+08:00",
                 "available_source_url": "http://127.0.0.1:9/v1/models"},
            ],
            "fallback": {"order": ["tx:hy4-flash", "tx:deepseek-v4.1-flash"]},
        }
    if ds == "B":
        big_models = [f"model-{i:03d}-chat" for i in range(1, 501)]
        big = {
            "id": "big", "name": "压力测试渠道 Big", "prefix": "big", "base_url": "http://127.0.0.1:9/v1",
            "api_key": "sk-big-1234", "enabled": True, "models": big_models,
            "available_models": big_models + [f"extra-{i:03d}-chat" for i in range(1, 121)],
            "available_fetched_at": "2026-12-26T14:10:00+08:00", "available_source_url": "http://127.0.0.1:9/v1/models",
        }
        sec_models = [f"sec-{i:03d}-chat" for i in range(1, 65)]
        sec = {
            "id": "sec", "name": "次渠道 Sec", "prefix": "sec", "base_url": "http://127.0.0.1:9/v1",
            "api_key": "sk-sec-1234", "enabled": True, "models": sec_models,
            "available_models": [], "available_fetched_at": None, "available_source_url": None,
        }
        order = [f"big:{m}" for m in big_models] + [f"sec:{m}" for m in sec_models]
        return {"gateway_key": "sk-local-uitestkey0000000000000000000000", "auto_fallback": True,
                "channels": [big, sec], "fallback": {"order": order}}
    raise SystemExit("dataset must be A or B")


def write_usage(tmp: str):
    with open(os.path.join(tmp, "usage.jsonl"), "w", encoding="utf-8") as fh:
        for i in range(100):
            row = {"ts": "2026-12-26T14:10:00+08:00", "endpoint": "/v1/chat/completions", "channel": "tx",
                   "channel_name": "腾讯云 TokenHub", "model": f"tx/deepseek-v4.1-flash-{i % 7}",
                   "upstream_model": "deepseek-v4.1-flash", "stream": bool(i % 2), "status": 200 if i % 9 else 402,
                   "ms": 300 + i * 3, "prompt_tokens": 120 + i, "completion_tokens": 40 + i}
            if i % 9 == 0:
                row["error"] = "quota_exhausted"
            if i % 5 == 0:
                row["fallback_used"] = True
                row["fallback_to"] = "tx/deepseek-v4.1-flash"
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


JS_PROBE = r"""
window.__cls = 0;
window.__clsInfo = [];
try { new PerformanceObserver(l => { for (const e of l.getEntries()) if (!e.hadRecentInput) { window.__cls += e.value; window.__clsInfo.push({v: +e.value.toFixed(5), t: Math.round(e.startTime), src: (e.sources || []).map(s => ({node: s.node ? (s.node.nodeName + '.' + ((s.node.className || '') + '').slice(0, 26)) : null, prev: s.previousRect ? [Math.round(s.previousRect.x), Math.round(s.previousRect.y), Math.round(s.previousRect.width)] : null, cur: s.currentRect ? [Math.round(s.currentRect.x), Math.round(s.currentRect.y), Math.round(s.currentRect.width)] : null}))}); } }).observe({type:'layout-shift', buffered:true}); } catch(e) {}
window.__longtasks = [];
try { new PerformanceObserver(l => { for (const e of l.getEntries()) { const ab = document.querySelector('nav.tabs button.active'); window.__longtasks.push({start: Math.round(e.startTime), dur: Math.round(e.duration), tab: ab ? ab.dataset.tab : '', vw: innerWidth}); } }).observe({type:'longtask', buffered:true}); } catch(e) {}
window.__measureClick = async (sel) => {
  const el = document.querySelector(sel);
  if (!el) return null;
  const t0 = performance.now();
  el.click();
  await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
  return +(performance.now() - t0).toFixed(2);
};
// 程序化 el.click() 不带「用户输入」标记，浏览器会把随后的重排记为布局偏移；它是测试探针的产物而非真实用户路径。
// 需要保留同步计时的程序化点击前后用 __clsMark/__clsDrop 丢弃这段窗口内记到的 CLS（真实鼠标点击 page.click 不受影响，不计入）。
window.__clsMark = () => ({ t: Math.round(performance.now()), n: window.__clsInfo.length });
window.__clsDrop = (m) => { if (!m) return; window.__clsInfo = window.__clsInfo.slice(0, m.n); window.__cls = +window.__clsInfo.reduce((a, e) => a + e.v, 0).toFixed(5); };
window.__parseColor = (s) => {
  if (!s) return null;
  const m = s.match(/rgba?\(([^)]+)\)/);
  if (!m) return null;
  const p = m[1].split(',').map(x => parseFloat(x.trim()));
  const a = (m[0].indexOf('rgba') === 0 || p.length === 4) ? (p.length === 4 ? p[3] : 1) : 1;
  return {r: p[0], g: p[1], b: p[2], a: a};
};
window.__lum = (c) => { const f = v => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); }; return 0.2126 * f(c.r) + 0.7152 * f(c.g) + 0.0722 * f(c.b); };
window.__ratio = (a, b) => { const l1 = window.__lum(a), l2 = window.__lum(b); return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05); };
window.__blend = (top, bottom) => { const a = top.a; return {r: top.r * a + bottom.r * (1 - a), g: top.g * a + bottom.g * (1 - a), b: top.b * a + bottom.b * (1 - a), a: 1}; };
window.__bgOf = (el) => {
  const stack = [];
  let n = el;
  while (n && n.nodeType === 1) {
    const c = window.__parseColor(getComputedStyle(n).backgroundColor);
    if (c && c.a > 0) { stack.push(c); if (c.a >= 0.999) break; }
    n = n.parentElement;
  }
  let out = window.__parseColor(getComputedStyle(document.body).backgroundColor) || {r: 14, g: 17, b: 22, a: 1};
  for (let i = stack.length - 1; i >= 0; i--) out = window.__blend(stack[i], out);
  return out;
};
window.__contrastScan = () => {
  const fails = []; let min = 99, count = 0, minText = '';
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  const seen = new Set();
  let node;
  while ((node = walker.nextNode())) {
    const text = node.nodeValue.trim();
    if (!text) continue;
    const el = node.parentElement;
    if (!el || seen.has(el)) continue;
    seen.add(el);
    if (el.closest('.sr-only, .skip-link, dialog, [disabled], [aria-disabled="true"], .is-busy, [hidden]')) continue;
    let n = el, hidden = false;
    while (n && n.nodeType === 1) { const cs = getComputedStyle(n); if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity) < 0.99) { hidden = true; break; } n = n.parentElement; }
    if (hidden) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 1 || r.height < 1 || r.bottom < -500) continue;
    const cs = getComputedStyle(el);
    const fg = window.__parseColor(cs.color); if (!fg) continue;
    const bg = window.__bgOf(el);
    const fgc = fg.a < 1 ? window.__blend(fg, bg) : fg;
    const ratio = window.__ratio(fgc, bg);
    count++;
    if (ratio < min) { min = ratio; minText = text.slice(0, 20) + ' @' + ((el.className || el.tagName) + '').slice(0, 28); }
    if (ratio < 4.5) fails.push({text: text.slice(0, 24), ratio: +ratio.toFixed(2), cls: ((el.className || el.tagName) + '').slice(0, 40), color: cs.color});
  }
  return {count, min: +min.toFixed(2), minText, fails: fails.slice(0, 12), failCount: fails.length};
};
window.__borderScan = () => {
  const sels = 'input:not([type=hidden]):not([type=checkbox]):not([type=radio]), select, textarea, button, .chip, .ch-btn, label.model';
  const fails = []; let min = 99, count = 0, minText = '';
  for (const el of document.querySelectorAll(sels)) {
    if (el.disabled || el.getAttribute('aria-disabled') === 'true' || el.classList.contains('is-busy')) continue;
    if (el.closest('.sr-only, .skip-link, dialog, [hidden]')) continue;
    const cs = getComputedStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden') continue;
    const r = el.getBoundingClientRect(); if (r.width < 1 || r.height < 1) continue;
    let n = el, op = 1, skip = false;
    while (n && n.nodeType === 1) { const c = getComputedStyle(n); if (c.display === 'none' || c.visibility === 'hidden') { skip = true; break; } op *= parseFloat(c.opacity); n = n.parentElement; }
    if (skip || op < 0.99) continue;
    const parentBg = window.__bgOf(el.parentElement || document.body);
    let contrast = null;
    const bc = window.__parseColor(cs.borderTopColor);
    if (bc && bc.a > 0.05 && parseFloat(cs.borderTopWidth) > 0) {
      const bcol = bc.a < 1 ? window.__blend(bc, parentBg) : bc;
      contrast = window.__ratio(bcol, parentBg);
    }
    const own = window.__parseColor(cs.backgroundColor);
    if (own && own.a > 0.5) {
      const oc = own.a < 1 ? window.__blend(own, parentBg) : own;
      const br = window.__ratio(oc, parentBg);
      contrast = contrast === null ? br : Math.max(contrast, br);
    }
    if (contrast === null) continue;
    count++;
    if (contrast < min) { min = contrast; minText = el.tagName + '.' + ((el.className || '') + '').slice(0, 30); }
    if (contrast < 3.0) fails.push({tag: el.tagName, cls: ((el.className || '') + '').slice(0, 40), ratio: +contrast.toFixed(2), border: cs.borderTopColor, bg: cs.backgroundColor});
  }
  return {count, min: +min.toFixed(2), minText, fails: fails.slice(0, 12), failCount: fails.length};
};
window.__hitScan = () => {
  const sels = 'button, a[href], select, textarea, input:not([type=hidden]), summary, [role=tab], [tabindex="0"]';
  const fails = []; let count = 0, minW = 999, minH = 999;
  for (const el of document.querySelectorAll(sels)) {
    if (el.classList.contains('skip-link') || el.classList.contains('tab-panel')) continue;
    if (el.closest('.sr-only, dialog, [hidden]')) continue;
    if (el.disabled) continue;
    let n = el, skip = false, op = 1;
    while (n && n.nodeType === 1) { const c = getComputedStyle(n); if (c.display === 'none' || c.visibility === 'hidden') { skip = true; break; } op *= parseFloat(c.opacity); n = n.parentElement; }
    if (skip || op < 0.5) continue;
    let r = el.getBoundingClientRect();
    if (r.width < 1 || r.height < 1) continue;
    if (el.matches('input[type=checkbox], input[type=radio]')) {
      const lab = el.closest('label');
      if (lab) r = lab.getBoundingClientRect();
    }
    count++;
    minW = Math.min(minW, r.width); minH = Math.min(minH, r.height);
    if (r.width < 31.5 || r.height < 31.5) fails.push({tag: el.tagName, cls: ((el.className || '') + '').slice(0, 44), w: Math.round(r.width), h: Math.round(r.height), text: (el.textContent || el.getAttribute('aria-label') || '').trim().slice(0, 16)});
  }
  return {count, minW: Math.round(minW), minH: Math.round(minH), fails: fails.slice(0, 12), failCount: fails.length};
};
window.__controls = () => {
  const els = [...document.querySelectorAll('input, select, textarea')].filter(e => e.type !== 'hidden');
  const vis = els.filter(e => e.getClientRects().length > 0);
  const bad = vis.filter(e => e.labels.length === 0 && !e.getAttribute('aria-label') && !e.getAttribute('aria-labelledby'));
  return {total: vis.length, unlabeled: bad.length, samples: bad.slice(0, 8).map(e => (e.getAttribute('name') || e.className || e.type || e.tagName).toString().slice(0, 30))};
};
window.__overall = () => ({
  nodes: document.querySelectorAll('*').length,
  styled: document.querySelectorAll('[style]').length,
  docH: document.documentElement.scrollHeight,
  docW: document.documentElement.scrollWidth,
  clientW: document.documentElement.clientWidth,
  scrollY: Math.round(window.scrollY),
});
window.__rectsIntersect = (a, b) => !(a.right <= b.left || a.left >= b.right || a.bottom <= b.top || a.top >= b.bottom);
"""


def run_suite(ds: str) -> int:
    tmp = tempfile.mkdtemp(prefix=f"gw-ui-test-{ds}-")
    with open(os.path.join(tmp, "config.json"), "w", encoding="utf-8") as fh:
        json.dump(build_config(ds), fh, ensure_ascii=False, indent=2)
    write_usage(tmp)
    port = free_port()
    os.environ["GATEWAY_DATA_DIR"] = tmp
    os.environ["GATEWAY_PORT"] = str(port)
    sys.path.insert(0, str(PROJECT))
    import uvicorn
    import app as gateway
    from playwright.sync_api import sync_playwright

    srv = uvicorn.Server(uvicorn.Config(gateway.app, host="127.0.0.1", port=port, log_level="critical", access_log=False))
    threading.Thread(target=srv.run, daemon=True).start()
    deadline = time.time() + 15
    while not srv.started and time.time() < deadline:
        time.sleep(0.05)
    BASE = f"http://127.0.0.1:{port}"

    passed = 0
    failures = []
    t_suite = time.time()

    def check(name, cond, detail=""):
        nonlocal passed
        tag = f"[{time.time() - t_suite:5.1f}s] "
        if cond:
            passed += 1
            print(tag + f"  ok  {name}" + (f"  [{detail}]" if detail else ""))
        else:
            failures.append((name, str(detail)))
            print(tag + f"  FAIL {name}  {detail}")

    def api_get(page, path):
        return page.evaluate("async (p) => { const r = await fetch('/admin/api' + p, {headers: {'X-Gateway-Admin': '1'}}); return r.json(); }", path)

    def tab(page, name, wait=140):
        page.click(f'nav.tabs button[data-tab="{name}"]')
        page.wait_for_timeout(wait)

    def wait_ready(page):
        page.wait_for_selector("nav.tabs button.active")
        page.wait_for_selector("main section.tab-panel:not([hidden]) .card, main section.tab-panel:not([hidden]) .fb-list, main section.tab-panel:not([hidden]) .ch-bar")

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            ctx = browser.new_context(viewport={"width": 1320, "height": 950}, permissions=["clipboard-read", "clipboard-write"])
            page = ctx.new_page()
            page.add_init_script(JS_PROBE)
            reqs = []
            page.on("request", lambda r: reqs.append((r.method, r.url.replace(BASE, ""))))
            errors = []
            page.on("pageerror", lambda e: errors.append("pageerror: " + str(e)))
            page.on("console", lambda m: errors.append("console: " + m.text) if m.type == "error" and "Failed to load resource" not in m.text else None)

            page.goto(BASE + "/", wait_until="networkidle")
            wait_ready(page)
            print(f"\n==== 套件 {ds}（{BASE}，数据目录 {tmp}）====")

            # ---------------------------------------------------------------- 静态扫描
            css_text = (PROJECT / "ui" / "app.css").read_text(encoding="utf-8")
            js_text = (PROJECT / "ui" / "app.js").read_text(encoding="utf-8")
            html_text = (PROJECT / "ui" / "index.html").read_text(encoding="utf-8")
            check("静态扫描：模板无内联 style 属性", ("style=" not in html_text) and (not re.search(r'\bstyle\s*=\s*["\']', js_text)))
            css_no_root = re.sub(r":root\s*\{[^}]*\}", "", css_text, count=1, flags=re.S)
            literals = []
            for i, line in enumerate(css_no_root.splitlines(), 1):
                if re.search(r"#[0-9a-fA-F]{3,8}\b|rgba?\(", line) and "::backdrop" not in line:
                    literals.append(line.strip())
            check("静态扫描：颜色字面量只在 app.css :root 与 backdrop 遮罩", len(literals) == 0, "; ".join(literals[:4]))
            check("静态扫描：app.js 不含颜色字面量", len(re.findall(r"#[0-9a-fA-F]{3,6}\b", js_text)) == 0)

            # ---------------------------------------------------------------- 字体与 token
            f = page.evaluate("""() => { const root = getComputedStyle(document.documentElement); const b = getComputedStyle(document.body).fontFamily;
                const input = document.querySelector('#tab-channels [data-card] [name=name]'); const btn = document.querySelector('#tab-channels [data-act="save"]');
                return {body: b, input: getComputedStyle(input).fontFamily, button: getComputedStyle(btn).fontFamily,
                    sans: root.getPropertyValue('--font-sans').trim(), mono: root.getPropertyValue('--font-mono').trim(),
                    inputFs: getComputedStyle(input).fontSize, num: getComputedStyle(document.querySelector('#listenHint')).fontVariantNumeric}; }""")
            check("字体：正文使用 Segoe UI Variable Text + Noto Sans SC 字体栈", "Segoe UI Variable Text" in f["body"] and "Noto Sans SC" in f["body"], f["body"][:60])
            check("字体：表单控件不再回退 Arial（input/button 继承正文字体）", f["input"] == f["body"] and f["button"] == f["body"], f["input"][:50])
            check("字体：等宽 token 声明 Cascadia Mono / Consolas", "Cascadia Mono" in f["mono"] and "Consolas" in f["mono"], f["mono"][:50])
            check("字体：数字/地址启用 tabular-nums", "tabular-nums" in f["num"], f["num"])

            # ---------------------------------------------------------------- 对比度 / 热区 / label（逐页签）
            scan_order = ["channels", "models", "strategy", "gateway", "usage"]
            for name in scan_order:
                tab(page, name, 200)
                if name == "usage":
                    page.wait_for_selector("#tab-usage table")
                    page.wait_for_timeout(120)
                cs = page.evaluate("window.__contrastScan()")
                bs = page.evaluate("window.__borderScan()")
                hs = page.evaluate("window.__hitScan()")
                lb = page.evaluate("window.__controls()")
                st = page.evaluate("document.querySelectorAll('.tab-panel:not([hidden]) [style], body > [style]').length")
                if ds == "A" or name in ("channels", "strategy"):
                    check(f"对比度·{name}：文本全部 ≥4.5", cs["failCount"] == 0, f"min={cs['min']} ({cs['minText']}) n={cs['count']} fails={cs['fails'][:3]}")
                    check(f"对比度·{name}：控件边界/填充 ≥3.0", bs["failCount"] == 0, f"min={bs['min']} ({bs['minText']}) n={bs['count']} fails={bs['fails'][:3]}")
                check(f"热区·{name}：可交互元素全部 ≥32×32", hs["failCount"] == 0, f"n={hs['count']} min={hs['minW']}×{hs['minH']} fails={hs['fails'][:4]}")
                check(f"label·{name}：控件全部有关联标签", lb["unlabeled"] == 0, f"total={lb['total']} bad={lb['samples']}")
                check(f"内联样式·{name}：无 [style] 节点", st == 0, str(st))

            # ---------------------------------------------------------------- 页签 ARIA 与键盘
            aria = page.evaluate("""() => ({
                tablist: document.querySelector('nav.tabs').getAttribute('role'),
                tabs: [...document.querySelectorAll('nav.tabs button')].map(b => ({tab: b.dataset.tab, role: b.getAttribute('role'), sel: b.getAttribute('aria-selected'), ctl: b.getAttribute('aria-controls'), ti: b.getAttribute('tabindex')})),
                panels: [...document.querySelectorAll('main section.tab-panel')].map(s => ({id: s.id, role: s.getAttribute('role'), lb: s.getAttribute('aria-labelledby')})),
                toast: {role: document.querySelector('#toast').getAttribute('role'), live: document.querySelector('#toast').getAttribute('aria-live')},
            })""")
            check("页签：role=tablist / 5 个 role=tab 且 aria-controls 指向面板",
                  aria["tablist"] == "tablist" and len(aria["tabs"]) == 5 and all(t["role"] == "tab" and t["ctl"] == "tab-" + t["tab"] for t in aria["tabs"]),
                  str([(t["tab"], t["role"], t["ctl"]) for t in aria["tabs"]]))
            check("页签：5 个 role=tabpanel 且 aria-labelledby 指回页签按钮",
                  len(aria["panels"]) == 5 and all(s["role"] == "tabpanel" and s["lb"] == "tabbtn-" + s["id"].replace("tab-", "") for s in aria["panels"]), str(aria["panels"])[:80])
            check("页签：roving tabindex（仅当前页签 tabindex=0）", sum(1 for t in aria["tabs"] if t["ti"] == "0") == 1 and sum(1 for t in aria["tabs"] if t["sel"] == "true") == 1)
            lay = page.evaluate("""() => { const sb = document.querySelector('.sidebar').getBoundingClientRect();
                const m = document.querySelector('main').getBoundingClientRect();
                const bs = [...document.querySelectorAll('nav.tabs button')].map(b => { const r = b.getBoundingClientRect(); return {x: Math.round(r.x), y: Math.round(r.y), r: Math.round(r.right), w: Math.round(r.width)}; });
                return {sbW: Math.round(sb.width), sbLeft: Math.round(sb.left), mLeft: Math.round(m.left),
                    sameX: bs.every(b => b.x === bs[0].x), down: bs.every((b, i) => i === 0 || b.y > bs[i - 1].y),
                    fit: bs.every(b => b.r <= Math.round(sb.right))}; }""")
            check("布局：桌面端菜单在左侧竖排、主内容位于菜单右侧",
                  lay["sbLeft"] == 0 and lay["mLeft"] >= lay["sbW"] and lay["sameX"] and lay["down"] and lay["fit"], str(lay))
            check("toast：role=status aria-live=polite", aria["toast"]["role"] == "status" and aria["toast"]["live"] == "polite", str(aria["toast"]))
            tab(page, "channels")
            page.locator('nav.tabs button[data-tab="channels"]').focus()
            page.keyboard.press("ArrowRight")
            page.wait_for_timeout(120)
            k1 = page.evaluate("({active: document.querySelector('nav.tabs button.active').dataset.tab, hash: location.hash, focus: document.activeElement.dataset.tab || document.activeElement.id})")
            check("键盘：→ 切到下一页签并同步 hash 与焦点", k1["active"] == "models" and k1["hash"].startswith("#/models/") and k1["focus"] == "models", str(k1))
            page.keyboard.press("End")
            page.wait_for_timeout(120)
            k2 = page.evaluate("({active: document.querySelector('nav.tabs button.active').dataset.tab, hash: location.hash})")
            check("键盘：End 跳到最后一个页签（用量）", k2["active"] == "usage" and k2["hash"] == "#/usage", str(k2))
            page.keyboard.press("ArrowRight")
            page.wait_for_timeout(100)
            k3 = page.evaluate("document.querySelector('nav.tabs button.active').dataset.tab")
            check("键盘：→ 在末尾环绕回第一个页签", k3 == "channels", k3)
            page.keyboard.press("ArrowLeft")
            page.wait_for_timeout(100)
            k4 = page.evaluate("document.querySelector('nav.tabs button.active').dataset.tab")
            check("键盘：← 在开头环绕到最后一个页签", k4 == "usage", k4)
            page.keyboard.press("Home")
            page.wait_for_timeout(100)
            check("键盘：Home 回到第一个页签", page.evaluate("document.querySelector('nav.tabs button.active').dataset.tab") == "channels")

            # ---------------------------------------------------------------- 性能（A：轻量数据；B 在下方单独测）
            if ds == "A":
                tab(page, "channels", 200)
                perf = {}
                for name in ["models", "strategy", "gateway", "usage", "channels"]:
                    perf[name] = page.evaluate("window.__measureClick", f'nav.tabs button[data-tab="{name}"]')
                    page.wait_for_timeout(160)
                print("  ..  A 页签切换点击→2×rAF(ms):", perf)
                check("性能·A：页签切换 ≤50ms（models/strategy/gateway/usage/channels）", all(v is not None and v <= 50 for v in perf.values()), str(perf))
                tab(page, "channels", 100)
            else:
                # B：前面的探针扫描（对比度/热区遍历数千节点）本身会占用主线程，先清零观测器，只计应用交互阶段
                page.evaluate("() => { window.__longtasks = []; window.__cls = 0; window.__clsInfo = []; }")

            if ds == "A":
                # ============================================================ 网关页（A）
                tab(page, "gateway", 200)
                page.wait_for_selector("#gwKey")
                st_api = api_get(page, "/state")
                gk = st_api["gatewayKey"]
                gw = page.evaluate("""() => ({kvs: document.querySelectorAll('#tab-gateway .kv').length, pres: [...document.querySelectorAll('#tab-gateway pre')].map(e => e.textContent),
                    key: document.querySelector('#gwKey').textContent, copies: document.querySelectorAll('#tab-gateway [data-copy]').length,
                    styleCount: document.querySelectorAll('#tab-gateway [style]').length})""")
                check("网关：3 行接入信息 + 3 段示例代码 + 无内联样式", gw["kvs"] == 3 and len(gw["pres"]) == 3 and gw["styleCount"] == 0, str((gw["kvs"], len(gw["pres"]))))
                check("网关：示例使用当前可用模型 tx/hy4-flash（不再硬编码 ant/<模型id>）",
                      all('tx/hy4-flash' in t for t in gw["pres"]) and all('ant/' not in t for t in gw["pres"]), gw["pres"][0][:60].replace("\n", " "))
                check("网关：示例与 Key 行包含真实网关 Key", all(gk in t for t in gw["pres"]) and gw["key"].strip() == gk)
                page.click('#tab-gateway [data-act="toggle-key"]')
                page.wait_for_timeout(80)
                masked = page.evaluate("document.querySelector('#gwKey').textContent")
                check("网关：隐藏 Key 显示掩码+末四位，不出现完整明文", masked != gk and "••" in masked and masked.strip().endswith(gk[-4:]), masked[:20])
                check("网关：切换显隐后焦点留在切换按钮", page.evaluate("document.activeElement.dataset.act") == "toggle-key")
                page.click('#tab-gateway [data-act="toggle-key"]')
                page.wait_for_timeout(80)
                check("网关：再次点击恢复明文显示", page.evaluate("document.querySelector('#gwKey').textContent").strip() == gk)
                page.click('#tab-gateway [data-copy]')
                page.wait_for_timeout(200)
                tinfo = page.evaluate("""() => { const t = document.querySelector('#toast .toast'); if (!t) return null; const r = t.getBoundingClientRect();
                    return {text: t.textContent, kind: t.dataset.kind, close: t.querySelector('.toast-x') ? Math.round(t.querySelector('.toast-x').getBoundingClientRect().width) : 0, w: Math.round(r.width), h: Math.round(r.height)}; }""")
                check("复制：提示 toast 出现且带关闭按钮（≥32）", bool(tinfo) and "已复制" in tinfo["text"] and tinfo["close"] >= 32, str(tinfo))
                page.click('#toast .toast-x')
                page.wait_for_timeout(80)
                check("toast：点关闭按钮后移除", page.evaluate("document.querySelectorAll('#toast .toast').length") == 0)

                # ============================================================ 用量页（A）
                tab(page, "usage", 60)
                page.wait_for_selector("#tab-usage table")
                page.wait_for_timeout(120)
                u = page.evaluate("""() => { const tw = document.querySelector('#tab-usage .table-wrap');
                    return {rows: document.querySelectorAll('#tab-usage tbody tr').length, overflow: tw.scrollWidth > tw.clientWidth + 1,
                        sw: tw.scrollWidth, cw: tw.clientWidth, updated: document.querySelector('[data-usage-updated]').textContent,
                        styled: document.querySelectorAll('#tab-usage [style]').length,
                        cols: [...document.querySelectorAll('#tab-usage thead th')].map(t => t.textContent)}; }""")
                check("用量：渲染最近 100 条且桌面端无横向溢出", u["rows"] == 100 and not u["overflow"] and u["styled"] == 0, f"rows={u['rows']} sw={u['sw']} cw={u['cw']}")
                check("用量：8 列结构 + 更新时间", len(u["cols"]) == 8 and "更新于" in u["updated"], str(u["cols"]))
                usage_rows = api_get(page, "/usage?limit=100")["items"]
                exp_err = sum(1 for it in usage_rows if (isinstance(it.get("status"), int) and it["status"] >= 400) or it.get("error"))
                exp_fb = sum(1 for it in usage_rows if it.get("fallback_used"))
                exp_ok = sum(1 for it in usage_rows if isinstance(it.get("status"), int) and 0 < it["status"] < 400 and not it.get("error"))
                for val, exp, label in (("err", exp_err, "失败"), ("fb", exp_fb, "含切换"), ("ok", exp_ok, "成功")):
                    page.click(f'[data-uf="status"][data-val="{val}"]')
                    page.wait_for_timeout(100)
                    n = page.evaluate("document.querySelectorAll('#tab-usage tbody tr').length")
                    pressed = page.evaluate(f"document.querySelector('[data-uf=\"status\"][data-val=\"{val}\"]').getAttribute('aria-pressed')")
                    check(f"用量筛选·{label}：行数 {exp} 且按钮 aria-pressed=true", n == exp and pressed == "true", f"rows={n} exp={exp}")
                page.click('[data-uf="status"][data-val="all"]')
                page.wait_for_timeout(100)
                page.select_option('[data-uf="channel"]', label="蚂蚁数科 DT MaaS")
                page.wait_for_timeout(100)
                check("用量筛选·渠道：无记录渠道显示空态文案", "没有符合筛选条件的记录" in page.locator("#tab-usage .table-wrap").inner_text())
                page.select_option('[data-uf="channel"]', label="腾讯云 TokenHub")
                page.wait_for_timeout(100)
                check("用量筛选·渠道：腾讯云 100 行", page.evaluate("document.querySelectorAll('#tab-usage tbody tr').length") == 100)
                page.select_option('[data-uf="channel"]', label="全部渠道")
                page.wait_for_timeout(100)
                reqs.clear()
                page.click("#refreshUsage")
                page.wait_for_timeout(450)
                new_usage = len([r for r in reqs if "/admin/api/usage" in r[1]])
                check("用量刷新：只发 1 次请求、成功不弹 toast（更新时间即反馈）", new_usage == 1 and page.evaluate("document.querySelectorAll('#toast .toast').length") == 0, f"reqs={new_usage}")
                reqs.clear()
                page.evaluate("() => { const b = document.querySelector('#refreshUsage'); b.click(); const busy = b.getAttribute('aria-busy'); b.click(); return busy; }")
                page.wait_for_timeout(400)
                check("用量防重入：双击刷新只发 1 次请求且期间 aria-busy=true", len([r for r in reqs if "/admin/api/usage" in r[1]]) == 1)
                page.check("#usageAuto")
                page.wait_for_timeout(80)
                reqs.clear()
                page.wait_for_timeout(300)
                check("用量自动刷新：勾选后不立即额外请求（30s 定时）", len([r for r in reqs if "/admin/api/usage" in r[1]]) == 0)
                page.uncheck("#usageAuto")

                # ============================================================ 渠道页交互（A）
                tab(page, "channels", 150)
                orig_ant = "蚂蚁数科 DT MaaS"
                page.fill('[data-card="ant"] [name=name]', "ANT-UNSAVED-EDIT")
                page.wait_for_timeout(80)
                d0 = page.evaluate("""() => ({dirtyCls: document.querySelector('[data-card="ant"]').classList.contains('is-dirty'),
                    badge: !document.querySelector('[data-card="ant"] [data-dirty]').hidden,
                    tabDot: document.querySelector('nav.tabs button[data-tab="channels"]').classList.contains('has-dirty')})""")
                check("渠道草稿：编辑后卡片标脏 + 徽标 + 页签圆点", all(d0.values()), str(d0))
                reqs.clear()
                page.click('[data-card="tx"] [data-act="save"]')
                page.wait_for_function("() => /已保存/.test((document.querySelector('[data-card=\"tx\"] [data-msg]') || {}).textContent || '')")
                page.wait_for_timeout(150)
                d1 = page.evaluate("""() => ({antVal: document.querySelector('[data-card="ant"] [name=name]').value,
                    antDirty: document.querySelector('[data-card="ant"]').classList.contains('is-dirty'),
                    focusAct: document.activeElement.dataset ? document.activeElement.dataset.act : null,
                    focusCid: document.activeElement.closest ? (document.activeElement.closest('[data-card]') || {}).dataset?.card : null,
                    txMsg: document.querySelector('[data-card="tx"] [data-msg]').textContent,
                    txDirty: document.querySelector('[data-card="tx"]').classList.contains('is-dirty'),
                    toastN: document.querySelectorAll('#toast .toast').length})""")
                check("渠道草稿：保存 tx 不再吞掉 ant 的未保存编辑", d1["antVal"] == "ANT-UNSAVED-EDIT" and d1["antDirty"], str(d1))
                check("渠道焦点：保存后焦点落在新卡的保存按钮（不丢到 BODY）", d1["focusAct"] == "save" and d1["focusCid"] == "tx", str(d1))
                check("渠道保存：成功的反馈是卡片内消息而不是 toast", d1["txMsg"] == "已保存" and d1["toastN"] == 0, f"msg={d1['txMsg']} toast={d1['toastN']}")
                reqs.clear()
                busy = page.evaluate("() => { const b = document.querySelector('[data-card=\"tx\"] [data-act=\"save\"]'); b.click(); const busy = b.getAttribute('aria-busy'); b.click(); return busy; }")
                page.wait_for_timeout(450)
                put_n = len([r for r in reqs if r[0] == "PUT" and r[1] == "/admin/api/channels/tx"])
                after_busy = page.evaluate("() => { const b = document.querySelector('[data-card=\"tx\"] [data-act=\"save\"]'); return {busy: b.getAttribute('aria-busy'), cls: b.classList.contains('is-busy'), dis: b.disabled}; }")
                check("渠道防重入：双击保存只发 1 个 PUT、忙时 aria-busy=true、不用 disabled", put_n == 1 and busy == "true" and after_busy["busy"] is None and after_busy["cls"] is False and after_busy["dis"] is False, f"put={put_n} busy={busy} after={after_busy}")
                tab(page, "models", 150)
                tab(page, "channels", 150)
                check("渠道草稿：切走再切回草稿与脏标仍在", page.input_value('[data-card="ant"] [name=name]') == "ANT-UNSAVED-EDIT" and page.evaluate("document.querySelector('[data-card=\"ant\"]').classList.contains('is-dirty')"))
                # 测试连接（上游 127.0.0.1:9 拒绝连接，快速失败）
                reqs.clear()
                page.evaluate("() => { const b = document.querySelector('[data-card=\"tx\"] [data-act=\"test\"]'); b.focus(); b.click(); const busy = b.getAttribute('aria-busy'); b.click(); return busy; }")
                page.wait_for_function("() => { const m = document.querySelector('[data-card=\"tx\"] [data-msg]'); return m && m.textContent.indexOf('失败') === 0; }", timeout=20000)
                page.wait_for_timeout(150)
                tpost = len([r for r in reqs if r[0] == "POST" and r[1] == "/admin/api/channels/tx/test"])
                tput = len([r for r in reqs if r[0] == "PUT" and r[1] == "/admin/api/channels/tx"])
                tstate = page.evaluate("""() => ({msg: document.querySelector('[data-card="tx"] [data-msg]').textContent, cls: document.querySelector('[data-card="tx"] [data-msg]').className,
                    focusAct: document.activeElement.dataset ? document.activeElement.dataset.act : null, antVal: document.querySelector('[data-card="ant"] [name=name]').value})""")
                check("渠道测试连接：先保存再测，双击只发 1 PUT + 1 POST，忙标志出现", tpost == 1 and tput == 1, f"post={tpost} put={tput}")
                check("渠道测试连接：失败写回卡片内错误消息且不吞 ant 草稿、焦点留在测试按钮", tstate["msg"].startswith("失败") and "err" in tstate["cls"] and tstate["focusAct"] == "test" and tstate["antVal"] == "ANT-UNSAVED-EDIT", str(tstate)[:120])
                # 清除 Key 确认框：Esc 取消
                reqs.clear()
                page.click('[data-card="tx"] [data-act="clear"]')
                page.wait_for_timeout(120)
                dlg1 = page.evaluate("() => { const d = document.querySelector('#dlg'); return {open: d.open, title: document.querySelector('#dlgTitle').textContent, focus: document.activeElement.id}; }")
                check("确认框：清除 Key 使用原生 <dialog> 且初始焦点在取消按钮", dlg1["open"] and "清除 API Key" in dlg1["title"] and dlg1["focus"] == "dlgCancel", str(dlg1))
                page.keyboard.press("Escape")
                page.wait_for_timeout(150)
                dlg2 = page.evaluate("() => ({open: document.querySelector('#dlg').open, focusAct: document.activeElement.dataset ? document.activeElement.dataset.act : null})")
                check("确认框：Esc 取消后关闭且不发请求、焦点回到触发按钮", (not dlg2["open"]) and len([r for r in reqs if r[0] == "PUT"]) == 0 and dlg2["focusAct"] == "clear", str(dlg2))
                check("渠道草稿：清除 Key 取消后 ant 草稿仍在", page.input_value('[data-card="ant"] [name=name]') == "ANT-UNSAVED-EDIT")
                # 还原 ant 草稿 → 脏标消失
                page.fill('[data-card="ant"] [name=name]', orig_ant)
                page.wait_for_timeout(100)
                d3 = page.evaluate("""() => ({dirty: document.querySelector('[data-card="ant"]').classList.contains('is-dirty'), tabDot: document.querySelector('nav.tabs button[data-tab="channels"]').classList.contains('has-dirty')})""")
                check("渠道草稿：改回原值后脏标与页签圆点自动消失", not d3["dirty"] and not d3["tabDot"], str(d3))

            # ============================================================ 模型页
            tab(page, "models", 200)
            page.wait_for_selector("[data-models-card]")
            if ds == "A":
                check("模型：hash 为 #/models/tx（默认选中有 Key 的渠道）", page.evaluate("location.hash") == "#/models/tx", page.evaluate("location.hash"))
                m0 = page.evaluate("""() => ({count: document.querySelector('[data-count]').textContent, chip: (document.querySelector('.ch-btn[data-ch="tx"] [data-ch-count]') || {}).textContent,
                    selected: document.querySelectorAll('[data-mlist] input[data-model]:checked').length, total: document.querySelectorAll('[data-mlist] input[data-model]').length,
                    clearHidden: document.querySelector('.search-clear').hidden, bulk: document.querySelector('[data-act="all"]').textContent, styled: document.querySelectorAll('#tab-models [style]').length})""")
                check("模型：初始计数与勾选正确（175 个模型，已选 2）", m0["count"] == "共 175 个 · 已选 2 个" and m0["chip"] == "2/175" and m0["selected"] == 2 and m0["total"] == 175 and m0["styled"] == 0, str(m0))
                check("模型：批量按钮文案带筛选结果计数（175）", m0["bulk"] == "全选筛选结果（175）", m0["bulk"])
                # 单个勾选：计数/脏标/页签圆点
                page.locator('input[data-model][value="qwen3.6-plus-01"]').check()
                page.locator('input[data-model][value="qwen3.6-plus-01"]').dispatch_event("change")
                page.wait_for_timeout(80)
                m1 = page.evaluate("""() => ({count: document.querySelector('[data-count]').textContent, chip: document.querySelector('.ch-btn[data-ch="tx"] [data-ch-count]').textContent,
                    badge: !document.querySelector('[data-models-card] [data-dirty]').hidden, cardDirty: document.querySelector('[data-models-card]').classList.contains('is-dirty'),
                    tabDot: document.querySelector('nav.tabs button[data-tab="models"]').classList.contains('has-dirty'),
                    rowChecked: document.querySelector('input[data-model][value="qwen3.6-plus-01"]').closest('.model').classList.contains('is-checked'),
                    scrollTop: document.querySelector('[data-mlist]').scrollTop})""")
                check("模型：勾选一行只更新计数/脏标/页签圆点，不重绘列表", m1["count"] == "共 175 个 · 已选 3 个" and m1["chip"] == "3/175" and m1["badge"] and m1["cardDirty"] and m1["tabDot"] and m1["rowChecked"] and m1["scrollTop"] == 0, str(m1))
                page.locator('input[data-model][value="qwen3.6-plus-01"]').uncheck()
                page.locator('input[data-model][value="qwen3.6-plus-01"]').dispatch_event("change")
                page.wait_for_timeout(80)
                m2 = page.evaluate("""() => ({count: document.querySelector('[data-count]').textContent, dirty: document.querySelector('[data-models-card]').classList.contains('is-dirty'), tabDot: document.querySelector('nav.tabs button[data-tab="models"]').classList.contains('has-dirty')})""")
                check("模型：取消勾选回到原集合后脏标清除", m2["count"] == "共 175 个 · 已选 2 个" and not m2["dirty"] and not m2["tabDot"], str(m2))
                # 搜索（逐键耗时 + 过滤 + 清除按钮）
                search_times = page.evaluate("""async (text) => {
                    const input = document.querySelector('.model-bar .search'); input.focus();
                    const times = [];
                    for (const ch of text) { input.value += ch; const t0 = performance.now(); input.dispatchEvent(new Event('input', {bubbles: true})); times.push(+(performance.now() - t0).toFixed(2)); }
                    await new Promise(r => requestAnimationFrame(r));
                    return times;
                }""", "deepseek")
                page.wait_for_timeout(80)
                ms = page.evaluate("""() => ({n: document.querySelectorAll('[data-mlist] input[data-model]').length, allMatch: [...document.querySelectorAll('[data-mlist] .model span')].every(s => s.textContent.includes('deepseek')),
                    clearHidden: document.querySelector('.search-clear').hidden, bulk: document.querySelector('[data-act="all"]').textContent})""")
                check("模型搜索：逐键同步渲染 ≤50ms 且只保留匹配项", max(search_times) <= 50 and ms["n"] > 0 and ms["allMatch"] and not ms["clearHidden"] and ms["bulk"] == f"全选筛选结果（{ms['n']}）", f"max={max(search_times)}ms n={ms['n']} bulk={ms['bulk']}")
                page.click(".search-clear")
                page.wait_for_timeout(100)
                ms2 = page.evaluate("""() => ({rows: document.querySelectorAll('[data-mlist] input[data-model]').length, val: document.querySelector('.model-bar .search').value, clearHidden: document.querySelector('.search-clear').hidden, focus: document.activeElement.className})""")
                check("模型搜索：清除按钮清空并聚焦搜索框、恢复 175 行", ms2["rows"] == 175 and ms2["val"] == "" and ms2["clearHidden"] and "search" in ms2["focus"], str(ms2))
                # 排序与分类
                page.select_option("select.sortby", "name")
                page.wait_for_timeout(100)
                names_sorted = page.evaluate("[...document.querySelectorAll('[data-mlist] .model span')].map(s => s.textContent)")
                check("模型排序：名称 A→Z 生效", names_sorted == sorted(names_sorted, key=lambda s: s.lower()), names_sorted[:3])
                page.select_option("select.sortby", "cat")
                page.wait_for_timeout(100)
                first_cat = page.evaluate("document.querySelector('[data-mlist] .model span').textContent")
                check("模型排序：按分类时 chat 类排最前", first_cat.startswith("deepseek") or first_cat.startswith("hunyuan") or first_cat.startswith("kimi") or first_cat.startswith("qwen3.6"), first_cat)
                page.select_option("select.sortby", "default")
                page.wait_for_timeout(100)
                page.click('[data-cats] .chip[data-cat="vision"]')
                page.wait_for_timeout(120)
                vis = page.evaluate("[...document.querySelectorAll('[data-mlist] .model span')].map(s => s.textContent)")
                check("模型分类：多模态理解筛选到 20 个 vision 模型且 chip 焦点保留", len(vis) == 20 and all("vision" in v for v in vis) and page.evaluate("document.activeElement.dataset.cat") == "vision", f"n={len(vis)}")
                page.click('[data-cats] .chip[data-cat="all"]')
                page.wait_for_timeout(120)
                page.check(".onlySel")
                page.wait_for_timeout(120)
                only = page.evaluate("[...document.querySelectorAll('[data-mlist] .model span')].map(s => s.textContent)")
                check("模型筛选：仅看已选显示 2 个已启用模型", only == ["hy4-flash", "deepseek-v4.1-flash"], str(only))
                page.uncheck(".onlySel")
                page.wait_for_timeout(120)
                # 保存（未改动）→ 焦点留在保存按钮、无 toast
                reqs.clear()
                page.focus('[data-act="save-models"]')
                page.keyboard.press("Enter")
                page.wait_for_function("() => /已保存/.test((document.querySelector('[data-models-card] [data-msg]') || {}).textContent || '')")
                page.wait_for_timeout(120)
                sm = page.evaluate("""() => ({msg: document.querySelector('[data-models-card] [data-msg]').textContent, cls: document.querySelector('[data-models-card] [data-msg]').className,
                    focus: document.activeElement.dataset ? document.activeElement.dataset.act : null, dirty: document.querySelector('[data-models-card]').classList.contains('is-dirty'),
                    badgeHidden: document.querySelector('[data-models-card] [data-dirty]').hidden, toastN: document.querySelectorAll('#toast .toast').length,
                    count: document.querySelector('[data-count]').textContent})""")
                check("模型保存：PUT 1 次、焦点留在保存按钮、脏标清除、不弹 toast", len([r for r in reqs if r[0] == "PUT" and "/models" in r[1]]) == 1 and sm["msg"] == "已保存 2 个启用模型，切换顺序已同步" and sm["focus"] == "save-models" and not sm["dirty"] and sm["badgeHidden"] and sm["toastN"] == 0 and sm["count"] == "共 175 个 · 已选 2 个", str(sm))
                # 双击保存
                reqs.clear()
                busy = page.evaluate("() => { const b = document.querySelector('[data-act=\"save-models\"]'); b.click(); const busy = b.getAttribute('aria-busy'); b.click(); return busy; }")
                page.wait_for_timeout(450)
                check("模型防重入：双击保存只发 1 个 PUT", len([r for r in reqs if r[0] == "PUT" and "/models" in r[1]]) == 1 and busy == "true", f"n={len(reqs)} busy={busy}")
                # 刷新模型列表（上游拒绝连接 → 失败消息），双击只发 1 POST
                reqs.clear()
                page.focus('[data-act="refresh-models"]')
                busy = page.evaluate("() => { const b = document.querySelector('[data-act=\"refresh-models\"]'); b.click(); const busy = b.getAttribute('aria-busy'); b.click(); return busy; }")
                page.wait_for_function("() => /刷新失败/.test((document.querySelector('[data-models-card] [data-msg]') || {}).textContent || '')", timeout=20000)
                page.wait_for_timeout(120)
                rf = page.evaluate("() => ({msg: document.querySelector('[data-models-card] [data-msg]').textContent, cls: document.querySelector('[data-models-card] [data-msg]').className, focus: document.activeElement.dataset ? document.activeElement.dataset.act : null, busy: document.querySelector('[data-act=\"refresh-models\"]').getAttribute('aria-busy')})")
                check("模型刷新：失败写回卡片错误消息、双击只发 1 POST、焦点与按钮状态恢复", len([r for r in reqs if r[0] == "POST" and "/test" in r[1]]) == 1 and rf["msg"].startswith("刷新失败") and "err" in rf["cls"] and rf["focus"] == "refresh-models" and rf["busy"] is None and busy == "true", str(rf)[:110])
                # 手动添加校验
                page.fill("#manualModel", "x" * 201)
                page.click('[data-act="add"]')
                page.wait_for_timeout(100)
                bad = page.evaluate("() => ({msg: document.querySelector('[data-models-card] [data-msg]').textContent, cls: document.querySelector('[data-models-card] [data-msg]').className, n: document.querySelectorAll('[data-mlist] input[data-model]').length})")
                check("模型手动添加：非法 id（>200 或控制字符）被拒绝并提示", "模型 id 不合法" in bad["msg"] and "err" in bad["cls"] and bad["n"] == 175, str(bad))
                page.fill("#manualModel", "")
                # 切换渠道
                page.click('.ch-btn[data-ch="ant"]')
                page.wait_for_timeout(150)
                sw = page.evaluate("""() => ({hash: location.hash, cid: document.querySelector('[data-models-card]').dataset.modelsCard, empty: (document.querySelector('[data-mlist] .empty') || {}).textContent || '',
                    active: document.querySelector('.ch-btn.active').dataset.ch})""")
                check("模型切换渠道：hash 同步 #/models/ant、空渠道给空态", sw["hash"] == "#/models/ant" and sw["cid"] == "ant" and "暂无模型" in sw["empty"] and sw["active"] == "ant", str(sw))
                page.click('.ch-btn[data-ch="tx"]')
                page.wait_for_timeout(150)
                check("模型切回 tx：hash 恢复且勾选状态保留", page.evaluate("location.hash") == "#/models/tx" and page.evaluate("document.querySelectorAll('[data-mlist] input[data-model]:checked').length") == 2)

            if ds == "B":
                # 页签切换性能（B：175→620 池 / 564 项顺序）
                tab(page, "channels", 200)
                bperf = {}
                for name in ["models", "strategy", "gateway", "usage", "channels"]:
                    bperf[name] = page.evaluate("window.__measureClick", f'nav.tabs button[data-tab="{name}"]')
                    page.wait_for_timeout(220)
                print("  ..  B 页签切换点击→2×rAF(ms):", bperf)
                check("性能·B：页签切换 ≤100ms（models/strategy）且其余 ≤50ms",
                      all(v is not None for v in bperf.values()) and bperf["models"] <= 100 and bperf["strategy"] <= 100
                      and bperf["gateway"] <= 50 and bperf["usage"] <= 50 and bperf["channels"] <= 50, str(bperf))
                tab(page, "models", 250)
                page.wait_for_selector("[data-models-card]")
                # 搜索逐键同步耗时（620 池）
                stimes = page.evaluate("""async (text) => {
                    const input = document.querySelector('.model-bar .search'); input.focus();
                    const times = [];
                    for (const ch of text) { input.value += ch; const t0 = performance.now(); input.dispatchEvent(new Event('input', {bubbles: true})); times.push(+(performance.now() - t0).toFixed(2)); }
                    await new Promise(r => requestAnimationFrame(r));
                    return times;
                }""", "extra-0")
                page.wait_for_timeout(120)
                bm = page.evaluate("""() => ({count: document.querySelector('[data-count]').textContent, n: document.querySelectorAll('[data-mlist] input[data-model]').length,
                    bulk: document.querySelector('[data-act="all"]').textContent, listH: Math.round(document.querySelector('[data-mlist]').getBoundingClientRect().height)})""")
                print("  ..  B 搜索逐键同步耗时(ms):", stimes, "筛选后:", bm["bulk"])
                check("性能·B：搜索逐键同步渲染 ≤50ms/键（620 池）", max(stimes) <= 50, f"max={max(stimes)}ms")
                page.click('[data-act="all"]')
                page.wait_for_timeout(120)
                after_all = page.evaluate("() => ({count: document.querySelector('[data-count]').textContent, dirty: document.querySelector('[data-models-card]').classList.contains('is-dirty')})")
                page.click('[data-act="none"]')
                page.wait_for_timeout(120)
                after_none = page.evaluate("() => ({count: document.querySelector('[data-count]').textContent, dirty: document.querySelector('[data-models-card]').classList.contains('is-dirty'), tabDot: document.querySelector('nav.tabs button[data-tab=\"models\"]').classList.contains('has-dirty')})")
                check("模型批量：全选筛选结果→取消筛选结果可逆回到原集合且脏标自动清除",
                      bm["bulk"] == "全选筛选结果（99）" and after_all["count"] == "共 620 个 · 已选 599 个" and after_all["dirty"]
                      and after_none["count"] == "共 620 个 · 已选 500 个" and not after_none["dirty"] and not after_none["tabDot"], f"bm={bm} all={after_all} none={after_none}")
                check("模型列表：内部滚动容器高度受限（不超过 52vh/480）", bm["listH"] <= 500, str(bm["listH"]))
                page.click(".search-clear")
                page.wait_for_timeout(120)

            # ============================================================ 切换策略页（A 详细；B 长列表/交错）
            if ds == "A":
                tab(page, "strategy", 200)
                page.wait_for_selector("#tab-strategy [data-fb-list]")
                s0 = page.evaluate("""() => ({hash: location.hash, autoBadge: document.querySelector('[data-auto-badge]').textContent, autoOn: document.querySelector('#autoFallback').checked,
                    detailsOpen: document.querySelector('.rule-details').open, count: document.querySelector('[data-order-count]').textContent,
                    groups: document.querySelectorAll('#tab-strategy .fb-group').length, subs: document.querySelectorAll('#tab-strategy .fb-sub').length,
                    dirtyHidden: document.querySelector('#tab-strategy [data-dirty]').hidden, resetHidden: document.querySelector('[data-act="reset-order"]').hidden,
                    opts: [...document.querySelectorAll('#fbPreviewModel option')].map(o => o.value), previewText: document.querySelector('#fbPreviewOut').innerText,
                    styled: document.querySelectorAll('#tab-strategy [style]').length, viewActive: document.querySelector('[data-act="view-channel"]').classList.contains('active')})""")
                check("策略：hash 补全 ?view=channel、自动切换徽章与规则折叠", s0["hash"] == "#/strategy?view=channel" and s0["autoBadge"] == "已开启" and s0["autoOn"] and not s0["detailsOpen"] and s0["viewActive"] and s0["styled"] == 0, str(s0)[:140])
                check("策略：2 个模型 1 个渠道组，初始无脏标/无重置按钮/预览未发请求", s0["groups"] == 1 and s0["subs"] == 2 and s0["count"] == "2 个已启用模型" and s0["dirtyHidden"] and s0["resetHidden"] and s0["opts"] == ["tx/hy4-flash", "tx/deepseek-v4.1-flash"] and "选择已启用模型" in s0["previewText"], str(s0["opts"]))
                # 预览：选择第一个模型（hy4-flash，后面还有 1 个候选）触发一次请求
                exp = api_get(page, "/fallback/preview?model=tx/hy4-flash").get("candidates") or []
                reqs.clear()
                page.select_option("#fbPreviewModel", "tx/hy4-flash")
                page.wait_for_timeout(400)
                pv = page.evaluate("() => ({n: document.querySelectorAll('#fbPreviewOut .pv-chip').length, text: document.querySelector('#fbPreviewOut').innerText})")
                check("策略预览：选择模型后发 1 次请求并渲染候选 chips", len([r for r in reqs if "/fallback/preview" in r[1]]) == 1 and pv["n"] == len(exp) and exp == ["tx/deepseek-v4.1-flash"] and "hy4-flash" in pv["text"], f"reqs={len(reqs)} chips={pv['n']} exp={exp}")
                # 键盘 Enter 连按 5 次移动行
                reqs.clear()
                page.focus('[data-act="m-down"][data-gi="0"][data-ki="0"]')
                seq = []
                for i in range(5):
                    page.keyboard.press("Enter")
                    page.wait_for_timeout(90)
                    seq.append(page.evaluate("""() => { const a = document.activeElement; return {tag: a.tagName, act: a.dataset ? a.dataset.act : null,
                        inSub: !!(a.closest && a.closest('.fb-sub')), key: (a.closest && a.closest('.fb-row') ? a.closest('.fb-row').dataset.key : null)}; }"""))
                order_now = page.evaluate("([...document.querySelectorAll('#tab-strategy .fb-sub')].map(r => r.dataset.key))")
                st = page.evaluate("""() => ({dirty: !document.querySelector('#tab-strategy [data-dirty]').hidden, reset: !document.querySelector('[data-act="reset-order"]').hidden,
                    stale: !!document.querySelector('#tab-strategy .pv-stale'), firstRow: document.querySelector('#tab-strategy .fb-sub .fb-idx').textContent})""")
                check("策略键盘：Enter 连按 5 次焦点始终留在同行按钮且不丢到 BODY",
                      all(x["tag"] == "BUTTON" and x["act"] in ("m-up", "m-down") and x["inSub"] for x in seq), str([(x["tag"], x["act"]) for x in seq]))
                check("策略移动：只交换顺序、标脏、出现「未保存修改」与重置按钮、不触发预览请求",
                      order_now == ["tx:deepseek-v4.1-flash", "tx:hy4-flash"] and st["dirty"] and st["reset"] and len([r for r in reqs if "/fallback/preview" in r[1]]) == 0, f"order={order_now} st={st}")
                check("策略预览：顺序修改后显示 stale 提示", st["stale"], str(st))
                # 保存：PUT 1 次 + 预览刷新 1 次
                reqs.clear()
                page.click('[data-act="save-order"]')
                page.wait_for_function("() => /已保存/.test((document.querySelector('#tab-strategy [data-order-msg]') || {}).textContent || '')")
                page.wait_for_timeout(450)
                sv = page.evaluate("""() => ({msg: document.querySelector('#tab-strategy [data-order-msg]').textContent, cls: document.querySelector('#tab-strategy [data-order-msg]').className,
                    dirtyHidden: document.querySelector('#tab-strategy [data-dirty]').hidden, resetHidden: document.querySelector('[data-act="reset-order"]').hidden,
                    stale: !!document.querySelector('#tab-strategy .pv-stale'), focus: document.activeElement.dataset ? document.activeElement.dataset.act : null,
                    order: [...document.querySelectorAll('#tab-strategy .fb-sub')].map(r => r.dataset.key)})""")
                check("策略保存：PUT 1 次、保存后自动刷新预览 1 次、stale 消失、焦点留在保存",
                      len([r for r in reqs if r[0] == "PUT" and r[1] == "/admin/api/fallback"]) == 1 and len([r for r in reqs if "/fallback/preview" in r[1]]) == 1
                      and sv["msg"] == "已保存 2 项切换顺序" and sv["dirtyHidden"] and sv["resetHidden"] and (not sv["stale"]) and sv["focus"] == "save-order" and sv["order"] == ["tx:deepseek-v4.1-flash", "tx:hy4-flash"], str(sv)[:120])
                # 重置按钮：先移动再重置
                page.click('[data-act="m-down"][data-gi="0"][data-ki="0"]')
                page.wait_for_timeout(120)
                check("策略：移动后出现重置按钮", page.evaluate("!document.querySelector('[data-act=\"reset-order\"]').hidden"))
                page.click('[data-act="reset-order"]')
                page.wait_for_timeout(200)
                rs = page.evaluate("() => ({order: [...document.querySelectorAll('#tab-strategy .fb-sub')].map(r => r.dataset.key), msg: document.querySelector('#tab-strategy [data-order-msg]').textContent, dirtyHidden: document.querySelector('#tab-strategy [data-dirty]').hidden, focus: document.activeElement.dataset ? document.activeElement.dataset.act : null})")
                check("策略重置：回到已保存顺序并清除脏标", rs["order"] == ["tx:deepseek-v4.1-flash", "tx:hy4-flash"] and rs["msg"] == "已重置为已保存顺序" and rs["dirtyHidden"] and rs["focus"] == "save-order", str(rs))
                # 视图切换 + reload 保持
                page.click('[data-act="view-model"]')
                page.wait_for_timeout(200)
                vm = page.evaluate("""() => ({hash: location.hash, rows: document.querySelectorAll('#tab-strategy .fb-list > .fb-row').length, active: document.querySelector('[data-act="view-model"]').classList.contains('active'),
                    pressed: document.querySelector('[data-act="view-model"]').getAttribute('aria-pressed'), focus: document.activeElement.dataset ? document.activeElement.dataset.act : null})""")
                check("策略视图：按模型视图平铺 2 行、hash 用 replaceState 更新、焦点留在切换按钮", vm["hash"] == "#/strategy?view=model" and vm["rows"] == 2 and vm["active"] and vm["pressed"] == "true" and vm["focus"] == "view-model", str(vm))
                page.reload(wait_until="networkidle")
                wait_ready(page)
                rl = page.evaluate("""() => ({hash: location.hash, activeTab: document.querySelector('nav.tabs button.active').dataset.tab, viewModel: document.querySelector('[data-act="view-model"]').classList.contains('active'),
                    rows: document.querySelectorAll('#tab-strategy .fb-list > .fb-row').length, hidden: document.querySelector('#tab-models').hidden})""")
                check("路由：刷新后停留在原页签与策略视图（按模型）", rl["hash"] == "#/strategy?view=model" and rl["activeTab"] == "strategy" and rl["viewModel"] and rl["rows"] == 2 and rl["hidden"], str(rl))
                # 浏览器后退/前进
                tab(page, "channels", 150)
                tab(page, "gateway", 150)
                page.go_back()
                page.wait_for_timeout(250)
                gb = page.evaluate("({hash: location.hash, active: document.querySelector('nav.tabs button.active').dataset.tab})")
                page.go_forward()
                page.wait_for_timeout(250)
                gf = page.evaluate("({hash: location.hash, active: document.querySelector('nav.tabs button.active').dataset.tab})")
                check("路由：浏览器后退/前进在页签间正确切换", gb == {"hash": "#/channels", "active": "channels"} and gf == {"hash": "#/gateway", "active": "gateway"}, f"back={gb} fwd={gf}")

                # ============================================================ 脏保护 beforeunload
                tab(page, "channels", 150)
                page.fill('[data-card="ant"] [name=name]', "ANT-DIRTY-RELOAD")
                page.wait_for_timeout(100)
                seen = {}
                def on_dialog(d):
                    seen["type"] = d.type
                    d.accept()
                page.once("dialog", on_dialog)
                try:
                    page.reload(wait_until="networkidle", timeout=8000)
                except Exception as e:
                    seen["err"] = str(e)[:80]
                page.wait_for_timeout(400)
                wait_ready(page)
                after_rl = page.evaluate("({ant: document.querySelector('[data-card=\"ant\"] [name=name]').value, dirty: document.querySelector('[data-card=\"ant\"]').classList.contains('is-dirty')})")
                check("脏保护：有未保存渠道草稿时刷新触发 beforeunload 对话框，确认后重载为已保存值", seen.get("type") == "beforeunload" and after_rl["ant"] == "蚂蚁数科 DT MaaS" and not after_rl["dirty"], f"{seen} {after_rl}")

                # ============================================================ 三态 / 路由边界（新页面）
                p2 = ctx.new_page()
                p2.add_init_script(JS_PROBE)
                calls = {"n": 0}
                def state_handler(route):
                    calls["n"] += 1
                    if calls["n"] == 1:
                        route.abort()
                    else:
                        route.continue_()
                p2.route("**/admin/api/state", state_handler)
                p2.goto(BASE + "/#/channels", wait_until="domcontentloaded")
                p2.wait_for_selector('#tab-channels .state-block[role="alert"]')
                b1 = p2.evaluate("""() => ({title: document.querySelector('#tab-channels .state-title').textContent, text: document.querySelector('#tab-channels .state-text').textContent,
                    retry: !!document.querySelector('[data-act="retry-boot"]'), hint: document.querySelector('#listenHint').textContent})""")
                check("三态·引导失败：显示错误卡（标题+原因+重试）且顶栏提示连接失败", "加载失败" in b1["title"] and b1["retry"] and b1["hint"] == "连接失败", str(b1)[:100])
                p2.click('[data-act="retry-boot"]')
                p2.wait_for_selector('#tab-channels [data-card="ant"]')
                p2.wait_for_timeout(150)
                b2 = p2.evaluate("() => ({hint: document.querySelector('#listenHint').textContent, cards: document.querySelectorAll('#tab-channels [data-card]').length})")
                check("三态·引导重试：加载成功后恢复渠道卡片与地址提示", b2["cards"] == 2 and b2["hint"].startswith("管理页 http://127.0.0.1"), str(b2))
                p2.unroute("**/admin/api/state")
                # 用量首开：点击后同步有骨架（无空白帧）
                sk = p2.evaluate("""() => { const b = document.querySelector('nav.tabs button[data-tab="usage"]'); const sec = document.querySelector('#tab-usage'); b.click(); return {sk: sec.querySelectorAll('.sk').length, txt: sec.innerText.trim().length}; }""")
                p2.wait_for_selector("#tab-usage table")
                check("三态·用量首开：点击后同一帧即出现骨架/文案（无空白帧）", sk["sk"] > 0 or sk["txt"] > 0, str(sk))
                # 路由边界
                p2.goto(BASE + "/#/models/nope", wait_until="networkidle")
                wait_ready(p2)
                h1 = p2.evaluate("({hash: location.hash, active: document.querySelector('nav.tabs button.active').dataset.tab, cid: (document.querySelector('[data-models-card]') || {dataset: {}}).dataset.modelsCard})")
                check("路由：非法模型渠道 #/models/nope 被 replaceState 修正为 #/models/tx", h1 == {"hash": "#/models/tx", "active": "models", "cid": "tx"}, str(h1))
                p2.goto(BASE + "/#/garbage", wait_until="networkidle")
                wait_ready(p2)
                h2 = p2.evaluate("({hash: location.hash, active: document.querySelector('nav.tabs button.active').dataset.tab})")
                check("路由：未知 hash 回退到 #/channels", h2 == {"hash": "#/channels", "active": "channels"}, str(h2))
                p2.goto(BASE + "/#/models/ant", wait_until="networkidle")
                wait_ready(p2)
                h3 = p2.evaluate("({hash: location.hash, cid: document.querySelector('[data-models-card]').dataset.modelsCard, empty: !!document.querySelector('#tab-models .empty')})")
                check("路由：直接打开 #/models/ant 进入该渠道（空态）", h3 == {"hash": "#/models/ant", "cid": "ant", "empty": True}, str(h3))
                p2.goto(BASE + "/#/strategy", wait_until="networkidle")
                wait_ready(p2)
                h4 = p2.evaluate("({hash: location.hash, active: document.querySelector('nav.tabs button.active').dataset.tab})")
                check("路由：直接打开 #/strategy 自动补全 ?view=channel", h4 == {"hash": "#/strategy?view=channel", "active": "strategy"}, str(h4))
                p2.close()

                # ============================================================ 移动端 375×812
                page.set_viewport_size({"width": 375, "height": 812})
                page.wait_for_timeout(180)
                mres = {}
                for name in scan_order:
                    tab(page, name, 220)
                    if name == "usage":
                        page.wait_for_selector("#tab-usage table")
                        page.wait_for_timeout(120)
                    mres[name] = page.evaluate("window.__overall()")
                check("移动端 375：五个页签均无页面横向滚动（docW == clientW）", all(mres[n]["docW"] == mres[n]["clientW"] for n in scan_order), str({n: (mres[n]["docW"], mres[n]["clientW"]) for n in scan_order}))
                # 模型页工具条
                tab(page, "models", 250)
                tb = page.evaluate("""() => { const bar = document.querySelector('.model-bar');
                    const kids = [...bar.querySelectorAll('.search-wrap, select, label, button')].filter(k => k.getClientRects().length > 0 && getComputedStyle(k).display !== 'none');
                    return {overflowRight: kids.filter(k => { const r = k.getBoundingClientRect(); return r.right > innerWidth + 0.5 || r.left < -0.5; }).map(k => k.className || k.tagName),
                        shortBtns: kids.filter(k => k.tagName === 'BUTTON' || k.tagName === 'SELECT').filter(k => k.getBoundingClientRect().height < 31.5).map(k => k.textContent.trim()),
                        singleLine: kids.filter(k => k.tagName === 'BUTTON').every(k => k.getBoundingClientRect().height <= 40),
                        n: kids.length, barH: Math.round(bar.getBoundingClientRect().height)}; }""")
                # 空搜索词时工具条固定 6 个可见控件：搜索框、排序、仅看已选、全选、取消、刷新（清除按钮在输入后才出现）
                check("移动端 375·模型工具条：不溢出、按钮不拆词（单行 ≤40 高）、控件热区 ≥32", len(tb["overflowRight"]) == 0 and len(tb["shortBtns"]) == 0 and tb["singleLine"] and tb["n"] >= 6, str(tb))
                # toast 不遮输入框/按钮：在网关触发 toast 后立刻切到模型页
                tab(page, "gateway", 200)
                page.wait_for_selector("#gwKey")
                page.evaluate("document.querySelector('#tab-gateway [data-copy]').click()")
                page.wait_for_timeout(120)
                tab(page, "models", 120)
                ov = page.evaluate("""() => { const ts = [...document.querySelectorAll('#toast .toast')];
                    if (!ts.length) return {toasts: 0};
                    const tr = ts[0].getBoundingClientRect();
                    const hit = [...document.querySelectorAll('.tab-panel:not([hidden]) input, .tab-panel:not([hidden]) select, .tab-panel:not([hidden]) textarea, .tab-panel:not([hidden]) button')].filter(e => { const r = e.getBoundingClientRect(); if (r.width < 1 || r.height < 1) return false; return window.__rectsIntersect(tr, r); }).map(e => e.tagName + '.' + (e.className || '').toString().slice(0, 20));
                    return {toasts: ts.length, top: Math.round(tr.top), bottom: Math.round(tr.bottom), left: Math.round(tr.left), right: Math.round(tr.right), vw: innerWidth, vh: innerHeight, hits: hit}; }""")
                check("移动端 375·toast：出现在顶部且不遮挡任何输入框/按钮、不超出视口", ov.get("toasts", 0) >= 1 and len(ov.get("hits", ["x"])) == 0 and ov["left"] >= 0 and ov["right"] <= ov["vw"] and ov["top"] >= 0 and ov["bottom"] <= ov["vh"], str(ov))
                tab(page, "usage", 250)
                page.wait_for_selector("#tab-usage table")
                uc = page.evaluate("""() => { const tr = document.querySelector('#tab-usage tbody tr'); const td = document.querySelector('#tab-usage tbody tr td');
                    return {trDisplay: getComputedStyle(tr).display, tdDisplay: getComputedStyle(td).display, before: getComputedStyle(td, '::before').content,
                        label: td.getAttribute('data-label')}; }""")
                check("移动端 375·用量：表格转为卡片行（tr block / td flex + data-label 前缀）", uc["trDisplay"] == "block" and uc["tdDisplay"] == "flex" and uc["label"] == "时间" and uc["before"] not in ("none", ""), str(uc))
                page.set_viewport_size({"width": 1320, "height": 950})
                page.wait_for_timeout(200)

                # ============================================================ 新增/取消/删除（含确认框与焦点）
                tab(page, "channels", 200)
                page.fill('[data-card="ant"] [name=name]', "ANT-KEEP-ACROSS")
                page.click('[data-act="show-create"]')
                page.wait_for_timeout(120)
                page.fill("#nc_name", "TmpMock")
                page.fill("#nc_prefix", "tm")
                page.fill("#nc_base_url", "http://127.0.0.1:9/v1")
                page.click('[data-act="cancel-create"]')
                page.wait_for_timeout(120)
                cdlg = page.evaluate("() => ({open: document.querySelector('#dlg').open, title: document.querySelector('#dlgTitle').textContent})")
                page.keyboard.press("Escape")
                page.wait_for_timeout(120)
                still = page.evaluate("() => ({form: !!document.querySelector('#newChannelCard'), name: (document.querySelector('#nc_name') || {}).value, expanded: document.querySelector('[data-act=\"show-create\"]').getAttribute('aria-expanded')})")
                check("新增渠道：有草稿点取消弹出确认框，Esc 后保留草稿与展开态", cdlg["open"] and "放弃新增渠道草稿" in cdlg["title"] and still["form"] and still["name"] == "TmpMock" and still["expanded"] == "true", f"{cdlg} {still}")
                reqs.clear()
                page.click('[data-act="create-channel"]')
                page.wait_for_function("() => [...document.querySelectorAll('#toast .toast')].some(t => t.textContent.indexOf('已新增渠道') >= 0)", timeout=8000)
                page.wait_for_timeout(300)
                cr = page.evaluate("""() => { const cards = [...document.querySelectorAll('#tab-channels [data-card]')]; const nc = cards.find(c => c.textContent.includes('TmpMock'));
                    return {n: cards.length, newId: nc ? nc.dataset.card : null, formClosed: !document.querySelector('#newChannelCard'),
                        expanded: document.querySelector('[data-act="show-create"]').getAttribute('aria-expanded'),
                        focusInNew: !!(nc && nc.contains(document.activeElement)), focusName: document.activeElement.name || document.activeElement.id,
                        ant: document.querySelector('[data-card="ant"] [name=name]').value, antDirty: document.querySelector('[data-card="ant"]').classList.contains('is-dirty'),
                        toast: [...document.querySelectorAll('#toast .toast')].map(t => t.textContent)}; }""")
                check("新增渠道：创建成功→toast、表单收起、新卡出现且焦点在其名称输入框、ant 草稿保留", cr["n"] == 3 and cr["newId"] and cr["formClosed"] and cr["expanded"] == "false" and cr["focusInNew"] and cr["focusName"] == "name" and cr["ant"] == "ANT-KEEP-ACROSS" and cr["antDirty"], str(cr)[:160])
                nid = cr["newId"]
                reqs.clear()
                page.click(f'[data-card="{nid}"] [data-act="delete"]')
                page.wait_for_timeout(120)
                ddlg = page.evaluate("() => ({open: document.querySelector('#dlg').open, title: document.querySelector('#dlgTitle').textContent, text: document.querySelector('#dlgText').textContent, focus: document.activeElement.id})")
                page.keyboard.press("Escape")
                page.wait_for_timeout(120)
                check("删除渠道：确认框列出将删除的 Key/模型并默认聚焦取消；Esc 不发请求", ddlg["open"] and "删除渠道「TmpMock」" in ddlg["title"] and "不可撤销" in ddlg["text"] and ddlg["focus"] == "dlgCancel" and len([r for r in reqs if r[0] == "DELETE"]) == 0, str(ddlg)[:120])
                page.click(f'[data-card="{nid}"] [data-act="delete"]')
                page.wait_for_timeout(100)
                page.click("#dlgOk")
                page.wait_for_function("() => !document.querySelector('#newChannelCard') && ![...document.querySelectorAll('#tab-channels [data-card]')].some(c => c.textContent.includes('TmpMock'))", timeout=8000)
                page.wait_for_timeout(250)
                dl = page.evaluate("""() => ({n: document.querySelectorAll('#tab-channels [data-card]').length, focusAct: document.activeElement.dataset ? document.activeElement.dataset.act : null,
                    ant: document.querySelector('[data-card="ant"] [name=name]').value, antDirty: document.querySelector('[data-card="ant"]').classList.contains('is-dirty'),
                    toast: [...document.querySelectorAll('#toast .toast')].map(t => t.textContent)})""")
                check("删除渠道：确认后删除成功、toast 提示、焦点给「+ 新增渠道」、ant 草稿不受影响", dl["n"] == 2 and dl["focusAct"] == "show-create" and dl["ant"] == "ANT-KEEP-ACROSS" and dl["antDirty"] and any("渠道已删除" in t for t in dl["toast"]), str(dl))
                # 还原 ant
                page.fill('[data-card="ant"] [name=name]', orig_ant)
                page.wait_for_timeout(100)
                check("收尾：还原 ant 名称后无脏标", not page.evaluate("document.querySelector('[data-card=\"ant\"]').classList.contains('is-dirty')"))

            if ds == "B":
                tab(page, "strategy", 300)
                page.wait_for_selector("#tab-strategy [data-fb-list]")
                b0 = page.evaluate("""() => ({groups: document.querySelectorAll('#tab-strategy .fb-group').length, collapsed: document.querySelectorAll('#tab-strategy .fb-group.is-collapsed').length,
                    subs: document.querySelectorAll('#tab-strategy .fb-sub').length, rows: document.querySelectorAll('#tab-strategy .fb-row').length, docH: document.documentElement.scrollHeight,
                    count: document.querySelector('[data-order-count]').textContent, styled: document.querySelectorAll('#tab-strategy [style]').length,
                    toggle0: document.querySelector('[data-act="toggle-group"][data-gi="0"]').getAttribute('aria-expanded'),
                    toggle1: document.querySelector('[data-act="toggle-group"][data-gi="1"]').getAttribute('aria-expanded')})""")
                check("B 策略：564 项默认只展开第一组（第二组折叠、aria-expanded 同步）", b0["groups"] == 2 and b0["collapsed"] == 1 and b0["subs"] == 500 and b0["count"] == "564 个已启用模型" and b0["styled"] == 0 and b0["toggle0"] == "true" and b0["toggle1"] == "false", str(b0)[:150])
                # 折叠第一组 → 行数/文档高度大幅下降
                page.click('[data-act="toggle-group"][data-gi="0"]')
                page.wait_for_timeout(150)
                b1 = page.evaluate("""() => ({rows: document.querySelectorAll('#tab-strategy .fb-row').length, docH: document.documentElement.scrollHeight,
                    aria: document.querySelector('[data-act="toggle-group"][data-gi="0"]').getAttribute('aria-expanded'),
                    focus: document.activeElement.dataset ? document.activeElement.dataset.act : null, focusGi: document.activeElement.dataset ? document.activeElement.dataset.gi : null})""")
                check("B 策略折叠：两组全折叠后仅剩 2 行表头、docH 大幅下降、焦点留在折叠按钮", b1["rows"] == 2 and b1["docH"] < 3000 and b1["aria"] == "false" and b1["focus"] == "toggle-group" and b1["focusGi"] == "0", str(b1))
                # 展开第一组 → 长列表 sticky 可达性
                page.click('[data-act="toggle-group"][data-gi="0"]')
                page.wait_for_timeout(200)
                page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
                page.wait_for_timeout(250)
                reach = page.evaluate("""() => { const nav = document.querySelector('nav.tabs').getBoundingClientRect(); const bar = document.querySelector('[data-act="save-order"]').getBoundingClientRect();
                    const ab = document.querySelector('#tab-strategy .action-bar').getBoundingClientRect(); const tb = document.querySelector('#topbar').getBoundingClientRect();
                    return {vh: innerHeight, navTop: Math.round(nav.top), navBottom: Math.round(nav.bottom), saveTop: Math.round(bar.top), saveBottom: Math.round(bar.bottom),
                        barTop: Math.round(ab.top), topbarH: Math.round(tb.height), scrollY: Math.round(scrollY), docH: document.documentElement.scrollHeight}; }""")
                check("B 长列表：滚动到底部时顶栏页签与粘性「保存切换顺序」仍在视口内",
                      reach["navTop"] >= 0 and reach["navBottom"] <= reach["vh"] and reach["saveTop"] >= 0 and reach["saveBottom"] <= reach["vh"] and reach["barTop"] >= 0 and reach["scrollY"] > 1000, str(reach))
                # 回到顶部测移动行耗时 + 焦点 + 不触发预览
                page.evaluate("window.scrollTo(0, 0)")
                page.wait_for_timeout(150)
                reqs.clear()
                cm_mv = page.evaluate("window.__clsMark()")
                mv = page.evaluate("""async () => { const btn = document.querySelector('[data-act="m-down"][data-gi="0"][data-ki="0"]'); btn.focus();
                    const t0 = performance.now(); btn.click();
                    await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
                    return +(performance.now() - t0).toFixed(2); }""")
                page.wait_for_timeout(200)
                page.evaluate("(m) => window.__clsDrop(m)", cm_mv)  # 程序化点击的同步计时探针，丢弃该窗口内的探针 CLS
                after_mv = page.evaluate("""() => ({act: document.activeElement.dataset ? document.activeElement.dataset.act : null, inSub: !!(document.activeElement.closest && document.activeElement.closest('.fb-sub')),
                    keys: [...document.querySelectorAll('#tab-strategy .fb-group[data-gi="0"] .fb-sub')].slice(0, 2).map(r => r.dataset.key),
                    dirty: !document.querySelector('#tab-strategy [data-dirty]').hidden})""")
                check("性能·B：移动行点击→2×rAF ≤67ms，焦点留在该行按钮、不发预览请求",
                      mv <= 67 and after_mv["act"] in ("m-up", "m-down") and after_mv["inSub"] and after_mv["keys"] == ["big:model-002-chat", "big:model-001-chat"] and after_mv["dirty"]
                      and len([r for r in reqs if "/fallback/preview" in r[1]]) == 0, f"ms={mv} {after_mv}")
                # 按模型视图 + 交错（__measureClick 为程序化点击的同步计时探针，丢弃该窗口内的探针 CLS）
                cm_vm = page.evaluate("window.__clsMark()")
                vm = page.evaluate("window.__measureClick", '[data-act="view-model"]')
                page.wait_for_timeout(250)
                page.evaluate("(m) => window.__clsDrop(m)", cm_vm)
                b2 = page.evaluate("""() => ({hash: location.hash, rows: document.querySelectorAll('#tab-strategy .fb-list > .fb-row').length, docH: document.documentElement.scrollHeight,
                    active: document.querySelector('[data-act="view-model"]').classList.contains('active')})""")
                print("  ..  B 视图切换 按渠道→按模型 点击→2×rAF(ms):", vm)
                check("B 策略·按模型视图：平铺 564 行且切换 ≤100ms", b2["rows"] == 564 and b2["hash"] == "#/strategy?view=model" and b2["active"] and vm is not None and vm <= 100, f"ms={vm} rows={b2['rows']}")
                # 交错：把 sec:sec-001-chat 上移一位（越过 big 的最后一行）——用真实鼠标点击，使该次行移动被计为「用户输入引起的布局变化」而不计入 CLS
                page.evaluate("""() => { const row = [...document.querySelectorAll('#tab-strategy .fb-flat')].find(r => r.dataset.key === 'sec:sec-001-chat'); row.scrollIntoView({block: 'center'}); }""")
                page.wait_for_timeout(150)
                page.locator('#tab-strategy .fb-flat[data-key="sec:sec-001-chat"] [data-act="m-up"]').click()
                page.wait_for_timeout(200)
                il0 = page.evaluate("""() => { const rows = [...document.querySelectorAll('#tab-strategy .fb-list > .fb-row')]; const idx = rows.findIndex(r => r.dataset.key === 'sec:sec-001-chat');
                    return {idx: idx, prev: rows[idx - 1] ? rows[idx - 1].dataset.key : null, focus: document.activeElement.dataset ? document.activeElement.dataset.act : null, focusKey: (document.activeElement.closest && document.activeElement.closest('.fb-row') ? document.activeElement.closest('.fb-row').dataset.key : null), dirty: !document.querySelector('#tab-strategy [data-dirty]').hidden}; }""")
                check("B 策略·按模型移动：DOM 交换两行，位置/焦点/脏标正确", il0["idx"] == 499 and il0["prev"] == "big:model-499-chat" and il0["focus"] in ("m-up", "m-down") and il0["focusKey"] == "sec:sec-001-chat" and il0["dirty"], str(il0))
                page.click('[data-act="view-channel"]')
                page.wait_for_timeout(250)
                il1 = page.evaluate("""() => ({notice: !!document.querySelector('#tab-strategy [data-interleaved]'), warn: !!document.querySelector('#tab-strategy .notice.warn[data-interleaved]'),
                    groups: document.querySelectorAll('#tab-strategy .fb-group').length, text: (document.querySelector('#tab-strategy [data-interleaved]') || {}).textContent || ''})""")
                check("B 策略：交错顺序切回按渠道视图时出现交错警告并展示分组", il1["notice"] and il1["warn"] and il1["groups"] == 2 and "跨渠道交错" in il1["text"], str(il1)[:120])
                # 重置 → 回已保存顺序
                page.click('[data-act="reset-order"]')
                page.wait_for_timeout(250)
                rs = page.evaluate("() => ({interleaved: !!document.querySelector('#tab-strategy [data-interleaved]'), groups: document.querySelectorAll('#tab-strategy .fb-group').length, dirty: !document.querySelector('#tab-strategy [data-dirty]').hidden})")
                check("B 策略重置：回到 2 组已保存顺序、交错提示消失", (not rs["interleaved"]) and rs["groups"] == 2 and (not rs["dirty"]), str(rs))
                # 滚动记忆
                page.evaluate("window.scrollTo(0, 520)")
                page.wait_for_timeout(200)
                y0 = page.evaluate("Math.round(window.scrollY)")
                tab(page, "channels", 200)
                tab(page, "strategy", 350)
                y1 = page.evaluate("Math.round(window.scrollY)")
                check("B 路由：切走再切回策略页恢复滚动位置", abs(y1 - y0) <= 30, f"{y0} -> {y1}")
                # B 移动端快速横向溢出检查
                page.set_viewport_size({"width": 375, "height": 812})
                page.wait_for_timeout(200)
                mb = {}
                for name in scan_order:
                    tab(page, name, 180)
                    if name == "usage":
                        page.wait_for_selector("#tab-usage table")
                        page.wait_for_timeout(100)
                    mb[name] = page.evaluate("window.__overall()")
                check("B 移动端 375：五个页签无页面横向滚动", all(mb[n]["docW"] == mb[n]["clientW"] for n in scan_order), str({n: (mb[n]["docW"], mb[n]["clientW"]) for n in scan_order}))
                page.set_viewport_size({"width": 1320, "height": 950})
                page.wait_for_timeout(150)

            # ---------------------------------------------------------------- 全局：CLS / 长任务 / 控制台
            perf_end = page.evaluate("""() => ({cls: +window.__cls.toFixed(4), longtasks: window.__longtasks.length,
                longtaskMax: window.__longtasks.length ? Math.max(...window.__longtasks.map(x => x.dur)) : 0,
                longtaskTotal: window.__longtasks.reduce((a, x) => a + x.dur, 0)})""")
            print("  ..  全局性能观测:", perf_end)
            if perf_end["longtasks"]:
                print("  ..  长任务明细:", page.evaluate("window.__longtasks"))
            if perf_end["cls"]:
                print("  ..  CLS 明细:", page.evaluate("window.__clsInfo"))
            check("性能：整轮操作 CLS = 0", perf_end["cls"] == 0, str(perf_end))
            check("性能：整轮操作无长任务（longtask = 0）", perf_end["longtasks"] == 0, str(perf_end))
            check("控制台：全程无 pageerror / console.error", len(errors) == 0, str(errors[:3]))

            if SHOTS and ds in ("A", "B"):
                try:
                    SHOTS.mkdir(parents=True, exist_ok=True)
                    page.set_viewport_size({"width": 1320, "height": 950})
                    for name in scan_order:
                        tab(page, name, 220)
                        page.screenshot(path=str(SHOTS / f"after-{ds}-{name}.png"))
                except Exception as e:
                    print("  ..  截图保存失败（不影响结果）:", e)

            browser.close()
    except Exception:
        tb = traceback.format_exc()
        failures.append(("EXCEPTION", tb))
        print(tb)
    finally:
        srv.should_exit = True
        time.sleep(0.3)
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n==== UI 套件 {ds}：通过 {passed} 项，失败 {len(failures)} 项 ====")
    for n, d in failures:
        print(f"  FAILED: {n}  {d[:300]}")
    return 0 if not failures else 1


def main():
    if len(sys.argv) > 1 and sys.argv[1] in ("A", "B"):
        sys.exit(run_suite(sys.argv[1]))
    rc = 0
    for ds in ("A", "B"):
        r = subprocess.run([sys.executable, str(Path(__file__).resolve()), ds])
        rc = rc or r.returncode
    print("\n==== 全部 UI 验收套件通过 ====" if rc == 0 else "\n==== 存在失败项 ====")
    sys.exit(rc)


if __name__ == "__main__":
    main()