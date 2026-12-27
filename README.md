# 渡口 Ferry — 本地 AI 网关（v2）

渡口（Ferry）是一个跑在本机的轻量 AI 路由网关：把多个外部模型平台（预置蚂蚁数科 DT MaaS、腾讯云 TokenHub，也可自行新增任意 OpenAI 兼容渠道）接成同一份接入地址，对外提供 **OpenAI Chat Completions** 与 **Anthropic Messages** 接口，供 Claude Code、Codex、Cursor、OpenAI/Anthropic SDK 等客户端使用。

API Key 全部在本地管理页填写并保存在本机，**代码里不含任何 Key**。

## 启动

```powershell
# 首次：创建虚拟环境并安装依赖
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt

# 启动（或直接双击 start.bat）
.venv\Scripts\python.exe app.py
```

启动后打开：<http://127.0.0.1:18901/>

- 默认端口 `18901`，可用环境变量 `GATEWAY_PORT` 覆盖；只监听 `127.0.0.1`
- 首次启动会在 `data/config.json` 生成一个网关 Key（客户端调用网关时用），管理页「网关」页可查看与轮换
- 管理页不能用 `file://` 直接打开，必须访问上面的服务地址
- 可选环境变量：`GATEWAY_DATA_DIR`（数据目录，默认 `./data`）、`GATEWAY_USAGE_MAX_BYTES`（用量日志轮转阈值，默认 5MB）、`GATEWAY_USAGE_KEEP`（保留旧日志份数，默认 2）、`GATEWAY_CANDIDATE_CONNECT_TIMEOUT`（候选渠道连接超时秒，默认 5）、`GATEWAY_FALLBACK_BUDGET`（一条请求用于切换候选的总预算秒，默认 30）、`GATEWAY_SNIFF_TIMEOUT`（等待流式首帧秒，默认 5）

## 管理页五个页签

1. **渠道**：只管对接。可「+ 新增渠道」（名称 / 前缀 / Base URL / API Key）、修改、停用、清除 Key、删除渠道，以及 **测试连接并拉取模型**（自动尝试 `/compatible-mode/v1/models`、`/v1/models` 等地址，成功后把可用模型缓存到该渠道）。
2. **模型**：只管勾选。顶部切换渠道，在拉取到的模型池里搜索、按分类筛选、排序、全选/取消当前、手动添加模型 id，勾选后点 **保存已启用模型**。
3. **切换策略**：额度耗尽自动切换开关 + 一张有序的切换顺序表，提供「按渠道」「按模型」两种编辑视图（同一份数据），以及「生效顺序预览」（与运行时同一套算法）。
4. **网关**：接入地址、网关 Key、客户端示例、轮换网关 Key。
5. **用量**：最近请求记录（从日志尾部读取，不整文件加载）。

> 如果平台不提供模型列表接口，可在「模型」页手动添加模型 id 再保存。

### 管理页前端（`ui/`，零构建零依赖）

| 文件 | 作用 |
|---|---|
| `ui/index.html` | 页面骨架：顶栏（品牌 + 页签 `role=tablist`）、5 个 `role=tabpanel` 面板、toast 容器、统一 `<dialog>` |
| `ui/app.css` | 全部样式：先设计 token（颜色 / 字体 / 间距 / 圆角），组件样式只引用变量；响应式断点 760 / 680 / 480px；`prefers-reduced-motion` |
| `ui/app.js` | 全部交互（单文件 IIFE，无第三方库）：状态与渲染、hash 路由、键盘导航、草稿保真、防重入、批量操作与分帧上屏 |

- `app.py` 提供只读静态路由：`GET /`（`ui/index.html`）、`GET /ui/app.css`、`GET /ui/app.js`，均带 `Cache-Control: no-cache`，升级后刷新即生效，不需要清缓存。
- **hash 路由**：`#/channels`、`#/models/<渠道id>`、`#/strategy?view=channel|model`、`#/gateway`、`#/usage`。刷新、后退、把地址发给别人都会停在同一页签；非法/缺省路由替换为 `#/channels`；有未保存草稿时关闭页面会触发浏览器的离开确认。
- 字体：正文栈 `Segoe UI Variable Text → Segoe UI → system-ui → … → PingFang SC → Noto Sans SC → Microsoft YaHei UI`，代码/模型 id 栈 `Cascadia Mono → Cascadia Code → Consolas → …`；表单控件 `font: inherit`（不再回退到 Arial），计数/耗时/tokens 用 `tabular-nums` 对齐。
- 旧版单文件页面归档在 `D:\Documents\项目文档\ferry-gateway\`（不纳入版本库，不再被服务加载）；`test_ui.py` 的截图输出默认写到 `D:\Documents\产出\ferry-gateway\ui-audit\shots-after`，可用环境变量 `FERRY_UI_SHOTS` 覆盖。

## 额度耗尽自动切换

在「切换策略」页开启（默认开启），并在同一页调整顺序表。

- 触发条件：模型返回 **HTTP 402 / 429**，或 **4xx** 错误体的错误码/文案命中额度特征（如腾讯云 `401008`、`quota`、`额度`、`余额` 等）；**5xx 不按额度处理，原样透传**。仅对「尚未向客户端输出任何内容」的请求生效；流式请求会先嗅探上游第一个完整 SSE 事件，若首帧是额度类错误（含 `event: error` 或顶层 `error`）则切换，否则立即按正常流提交、不再反悔。非流式 200 但返回错误对象且属额度类，同样触发切换。
- 候选选取：在顺序表 `fallback.order` 中取失败模型**之后**的项（**仅后继、不环绕**），并跳过：渠道停用/无 Key、模型未启用、分类不同（仅「语言模型」「多模态理解」参与互备，生图/视频/3D/语音/向量不参与）、以及同一尝试里重复的项。
- 候选渠道**连不上 / 连接超时（默认 5 秒）不中止切换链**，记录后继续下一个候选；整条切换链共享默认 30 秒总预算，超预算即返回最后一次失败。主模型（第一个尝试）连接失败仍直接返回 502/504，不切换。
- 切换成功后响应头带 `X-Gateway-Model: 前缀/模型id`（实际出结果的模型）与 `X-Gateway-Fallback: 1`。
- 「用量」页会记录每次失败尝试（`quota_exhausted`、`connect_failed`、`connect_timeout`），成功行带 `→` 标出切换到的模型；200 内嗅探到的额度错误记为 `quota_exhausted` 并带 `sniffed: true`。
- 关闭开关后，上游错误原样透传。

### 与 v1 的行为差异（升级须知）

- **切换顺序只有一张表**：`fallback.order` 是一个 `渠道id:模型id` 的有序列表。v1 的「先同渠道下一个 → 再其它渠道」两段式、`model_chains` 逐模型链、同名优先、失败后环绕重试全部收敛为「按这一张表从头往后、仅后继不环绕」。
- 保存「已启用模型」时自动同步顺序表：取消勾选的模型从表中移除，新勾选的模型按「渠道顺序 + 勾选列表顺序」追加到末尾；删除渠道会级联移除它的所有项；保存切换顺序时悬空项自动剔除、未列入的已启用模型自动追加到末尾。
- **空模型清单 = 透传模式**：某渠道未勾选任何模型时，带该前缀的任意模型 id 仍可直接调用（v1 行为），但这些模型**不参与**自动切换；一旦勾选了模型，就只有已勾选的模型可调用。
- 网关 Key 仅在本机管理页 / `GET /admin/api/state` 与轮换接口返回（本机页面要展示它），**渠道 API Key 从不回显明文**，只返回 `hasKey` 与末四位指纹。

## 接口

所有网关请求需带网关 Key：

- OpenAI 路径：`Authorization: Bearer <网关Key>`
- Anthropic 路径：`x-api-key: <网关Key>`

| 接口 | 说明 |
|---|---|
| `GET /v1/models` | 合并所有已启用渠道的已启用模型，id 形如 `tx/qwen3.6-plus`、`tx/deepseek-v4.1-flash` |
| `POST /v1/chat/completions` | OpenAI 兼容，流式/非流式透传；`model` 写 `前缀/上游模型id` |
| `POST /v1/messages` | Anthropic Messages 兼容（给 Claude Code 等），流式/非流式透传 |
| `POST /v1/messages/count_tokens` | 透传到上游同名接口 |

管理接口（仅本机回环地址 + 本机 Host 可访问；**所有写接口（非 GET/HEAD/OPTIONS）还必须带请求头 `X-Gateway-Admin: 1`**，防跨站请求伪造）：

| 接口 | 说明 |
|---|---|
| `GET /admin/api/state` | 网关 Key、开关、渠道列表（含 `availableModels`/`modelCategories`）、`fallback.order` |
| `PUT /admin/api/settings` | `{auto_fallback: bool}` |
| `POST /admin/api/channels` | 新增渠道 `{name, prefix, base_url, api_key}`，生成 `ch_xxxxxx` id |
| `PUT /admin/api/channels/{id}` | 修改名称/前缀/Base URL/Key/`enabled`/`clear_key`；兼容 v1 传入 `models` |
| `DELETE /admin/api/channels/{id}` | 删除渠道并级联清理顺序表 |
| `PUT /admin/api/channels/{id}/models` | `{models: [...]}` 保存该渠道启用模型并同步顺序表 |
| `PUT /admin/api/fallback` | `{order: ["ch:model", ...]}` 保存切换顺序（服务端规范化） |
| `GET /admin/api/fallback/preview?model=前缀/模型` | 按运行时同一套算法预览候选与原因 |
| `GET /admin/api/classify?model=` | 模型分类（页面唯一分类来源） |
| `POST /admin/api/channels/{id}/test` | 测试连接并拉取模型列表，缓存到 `available_models`，不改 `models` |
| `POST /admin/api/gateway-key/rotate` | 轮换网关 Key |
| `GET /admin/api/usage?limit=100` | 最近用量（尾部读取） |

## 安全边界

- 渠道 Key 与网关 Key 只写入 `data/config.json`。首次启动/首次保存时把 `data/` 目录 ACL 一次性收紧为仅当前用户（Windows `icacls /inheritance:r`，POSIX `0700`），并收紧目录内已有文件；之后写入的临时文件、配置文件、用量日志都继承该目录权限，新文件原子替换后不会回退为可被其他用户读取。
- 配置写入流程：线程锁内「读最新盘上配置 → 变更 → 规范化 → 写 tmp → 备份 `config.json.bak` → 原子替换 → 更新缓存」，并发保存不丢更新；`get_config()` 每次按 `(inode, mtime_ns, size)` 校验缓存并返回只读快照（调用方不得修改，写入统一走 `update_config`），手动改 `config.json` 后下一次请求即生效。
- 配置损坏（无法解析 JSON）时管理接口与网关接口都返回 503，并提示用同目录 `config.json.bak` 恢复。
- 渠道 Key 只以 `hasKey` 与末四位指纹（如 `…1234`）返回；日志与错误消息不含 Key。网关 Key 按上文本机页面需要返回明文。
- 管理接口只接受本机回环地址与本机 Host 名（`127.0.0.1`、`localhost`、`::1`）；写接口要求自定义头 `X-Gateway-Admin: 1`（浏览器跨站请求会触发预检而被拦下）。
- `data/` 已被 `.gitignore` 忽略，请不要把 `data/config.json` 发给别人。

## 测试

```powershell
.venv\Scripts\python.exe test_smoke.py   # 后端全链路冒烟：64 项断言
.venv\Scripts\python.exe test_ui.py      # 管理页 UI 验收（Playwright）：依次跑 A、B 两套数据集
.venv\Scripts\python.exe test_ui.py A    # 只跑 A（接近真实：2 渠道 175 模型）；B 为压力集（564 个已启用模型）
```

`test_smoke.py` 用本地 mock 上游跑全链路（不访问外网、不需要真实 Key、使用临时数据目录，不动真实 `data/`）。共 64 项断言，覆盖：首次启动生成网关 Key、`fallback.order` 自动生成、管理头与 Host 校验（CSRF）、渠道保存与 Key 不回显、测试连接缓存 `available_models` 与分类、`/v1/models`、chat/messages 的流式与非流式透传、错误分支、402 额度沿顺序表切换、`max_tokens 4020` 不误判、顺序表保存规范化（悬空项剔除/缺失追加）、preview 与真实切换一致、200 流内首帧（OpenAI 与 Anthropic `event: error`）嗅探切换、新增/校验/删除自定义渠道与级联、坏候选连接失败继续下一个、透传模型与 vision/开关边界、HTTP 与线程级并发写不丢更新、配置只读快照隔离（更新配置不修改在途请求持有的旧快照）、成功请求不预计算 fallback 候选（仅额度失败时按需展开）、外部改配置热生效、配置损坏 503 与 `.bak` 恢复、保存耗时中位数、文件 ACL 仅当前用户、用量日志尾读与轮转、旧配置迁移（子进程 + 迁移前备份）、网关 Key 轮换，以及管理页静态路由（`/` 引用 `ui/app.css`、`ui/app.js`，CSS/JS 内容类型与关键符号）。

`test_ui.py` 需要 Playwright（Chromium）与 `app.py` 同环境的依赖；同样使用隔离的临时数据目录和随机端口，不读写真实 `data/`、不触碰 18901 服务。覆盖两套数据集（A 121 项、B 52 项断言）：对比度与热区（≥32px）、表单 label 关联、页签 `role=tablist/tab/tabpanel` 与方向键/Home/End、渠道草稿保真与局部更新、保存/移动后焦点归还、防重入（双击只发一次请求）、预览策略（只在保存后刷新，不随移动发请求）、切换策略两种视图与「按渠道」分组折叠/移动、hash 路由与刷新保位、脏保护、长列表分帧上屏与滚动恢复、移动端 375 无横向溢出、三态（首屏失败重试、用量骨架）、网关示例动态生成、性能预算（页签切换、移动行、视图切换、搜索逐键）与整轮 `CLS=0`、`longtask=0`、无控制台错误；结束时把改后截图写入本地 `docs/ui-audit/shots-after/`（仅本机，不入库）。审计过程材料（探针脚本、基线/复测 JSON、改前改后截图）只保留在本机 `docs/`，已由 `.gitignore` 整体排除。

## 已知边界（demo 范围）

- 只做透传，不做协议互转（OpenAI ↔ Anthropic 互转、Responses 协议暂不支持）
- 自动切换只在「尚未向客户端输出任何内容」时生效：流式响应一旦首帧提交给客户端，中途失败不再切换
- 无多 Key 轮询、无普通 5xx 重试、无并发请求去重
- 「可调用但不参与自动切换」的逐模型开关暂未提供（当前通过不列入 `fallback.order` 的透传模式实现部分等价效果）
- 用量日志按大小轮转（默认 5MB × 3 份），不按天切分