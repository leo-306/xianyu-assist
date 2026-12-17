# TODO & 优化路线图（闲鱼超级管家二次开发）

本文档记录当前系统的**已知优化点**与**全部二开待办事项（TODO）**，供后续任何 AI Agent 或开发者按模块接力推进。
配套接口与流水线设计规范请见：[docs/OPENAPI_AND_PIPELINE_SPEC.md](./docs/OPENAPI_AND_PIPELINE_SPEC.md)。

---

## 0. 已完成基线（Completed Baseline）

- [x] **本机容器化构建与环境打通**：完成 Apple Silicon 原生 OrbStack Docker 环境搭建，源码落位 `/Users/leo/Documents/xianyu-super-butler`，基于 `docker-compose-cn.yml` 构建并健康运行。
- [x] **安全加固与防白嫖默认配置修复**：关闭开放注册与默认密码提示、更新管理员强密码、将 `global_config.yml` 与 `app/config.py` 中原版高危“不满意直接申请退款”兜底话术替换为电子学习资料合规口径。
- [x] **闲鱼账号接入与全生命周期协议实测**：账号保活（16h+ WebSocket 心跳与 Token 自动续期）、安全商品生图上传、`mtop.idle.pc.idleitem.publish` 发布上架、商品同步、`polish` 擦亮、`downshelf` 下架、`editDetail + edit(itemStatus="0")` 重新上架全部真机验证通过。
- [x] **AI 模型网关配通**：解析 `~/.dsh` 并配通 `https://api.squarefaceicon.org/v1`（`deepseek-v4.1-flash`），完成售前自动回复与上架前文案生成实测，开启定时自动擦亮。

---

## 1. 系统已知优化点（Optimizations & Fixes）— 优先级 P0

- [x] **[OPT-1] 修复推理模型思维链挤占 `max_tokens` 导致的 10s 重试延迟**
  - **问题定位**：`app/ai_reply_engine.py`（约 L340-365）和 `docker-compose*.yml` 中 `AI_MAX_TOKENS` 默认仅 `100~200`。使用 `deepseek-v4.1-flash` 等带思维链模型时，首次调用必抛 `ReasoningBudgetExhausted` 并触发 `200 -> 600` 重试，白白增加约 10 秒响应延迟。
  - **改造方案**：将 `AIReplyEngine` 初次调用的默认 `max_tokens` 提升至 `800`（Prompt 层继续用字数指令约束最终回复 `≤40字`），同步更新 `docker-compose.yml` / `docker-compose-cn.yml` 默认环境变量 `AI_MAX_TOKENS=800`。
- [x] **[OPT-2] 容器镜像补齐中文字体包（支持容器内原生渲染中文封面卡片）**
  - **问题定位**：`Dockerfile` 与 `Dockerfile-cn` 的 `runtime` 阶段仅安装了 `fonts-dejavu-core` 与 `fonts-liberation`，缺少中文字体，导致容器内使用 Pillow 或 Chromium 渲染中文封面卡片时出现方框乱码。
  - **改造方案**：在 `Dockerfile` 与 `Dockerfile-cn` 的 `apt-get install` 列表中加入 `fonts-noto-cjk`（或轻量级 `fonts-wqy-zenhei`），确保容器内生图中文排版清晰美观。
- [x] **[OPT-3] 清理或收敛遗留第三方外部详情抓取配置**
  - **问题定位**：`global_config.yml` 中 `ITEM_DETAIL.auto_fetch.api_url` 默认指向原仓库作者的外部接口 `https://selfapi.zhinianboke.com/api/getItemDetail`。
  - **改造方案**：优先使用项目自带的 Mtop 直连详情接口 `mtop.taobao.idle.pc.detail`（无需经过第三方服务器，既快又保护账号隐私），将外部 `selfapi` 默认关闭或降为可选兜底。
- [x] **[OPT-4] 拆分 `app/reply_server.py` 巨型路由文件**
  - **问题定位**：`app/reply_server.py` 已超过 10,200 行，新功能直接往里堆叠极易引发合并冲突与维护困难。
  - **改造方案**：所有新增二开能力一律采用独立 FastAPI `APIRouter` 模块化挂载（如 `app/routers/open_api.py`、`app/services/item_lifecycle.py`、`app/services/pre_publish_pipeline.py`）。

---

## 2. 对外标准 OpenAPI 能力建设（核心需求）— 优先级 P0

> **设计目标**：让外部 Agent（如 Claude / Codex / `dsh` / MCP）、CLI 脚本或自动化工作流（n8n）无需模拟网页登录，即可通过标准 RESTful OpenAPI 完成**创建商品、上架、下架、重新上架、编辑、擦亮与自动发货绑定**。详细契约见 `docs/OPENAPI_AND_PIPELINE_SPEC.md`。

- [x] **[API-1] 实现 OpenAPI 静态密钥（`X-API-Key` / Bearer `xyb_sk_...`）鉴权中间件**
  - **目标文件**：`app/services/open_api_auth.py` + `app/db_manager.py`（新增 `open_api_keys` 表或在 `system_settings` 管理多把命名 API Key）。
  - **要求**：支持 `X-API-Key: xyb_sk_xxx` 或 `Authorization: Bearer xyb_sk_xxx` 鉴权，并兼容现有 Web 端管理员 JWT；在「系统设置」提供生成、查看前缀、吊销 API Key 的能力。
- [x] **[API-2] 封装纯 Mtop 闲鱼商品生命周期底层服务 `XianyuItemLifecycleService`**
  - **目标文件**：`app/services/item_lifecycle.py`
  - **核心方法**：
    1. `upload_item_image(cookie_id, source)`：支持传入本地路径、Base64、HTTP 图片 URL 或字节流，自动压缩为合规 JPEG 上传至 `stream-upload.goofish.com/api/upload.api` 并提取 `url`、`widthSize`、`heightSize`。
    2. `publish_item(cookie_id, publish_spec)`：基于已验证的 `mtop.idle.pc.idleitem.publish` (v1.0) 结构创建新商品（默认支持 `电子资料` `catId=50023914` 及自定义类目/地址/包邮配置），成功后自动同步写入本地 `item_info` 表。
    3. `downshelf_item(cookie_id, item_id)`：调用 `mtop.taobao.idle.item.downshelf` (v2.0) 下架商品，同步更新本地 `listing_status = 'off_shelf'`。
    4. `reshelf_item(cookie_id, item_id, overrides=None)`：调用 `mtop.idle.pc.idleitem.editDetail` (v1.0) 读取详情，**强制置 `itemStatus = "0"`**（可选覆盖新标题/新描述/新价格/新主图），调用 `mtop.idle.pc.idleitem.edit` (v1.0) 重新上架并更新 `listing_status = 'on_sale'`。
    5. `edit_item(cookie_id, item_id, updates)`：在售或下架商品的信息修改。
  - **风控要求**：全部接入 `utils.risk_control` 账号级限流与滑块熔断器，自动合并每次响应下发的新 `_m_h5_tk` 回写数据库。
- [x] **[API-3] 暴露标准 OpenAPI 路由组 `/api/v1/open/*`（含完整 Pydantic 模型与 `/docs` 注释）**
  - **目标文件**：`app/routers/open_api.py`（挂载到 `app/reply_server.py`）
  - **必含端点**：
    - `GET /api/v1/open/accounts`：列出闲鱼账号、保活在线态与风控状态
    - `GET /api/v1/open/items` & `GET /api/v1/open/items/{item_id}`：查询线上/本地商品列表与详情
    - `POST /api/v1/open/media/upload`：独立上传商品图片或渲染封面卡片
    - `POST /api/v1/open/items/prepare`：上架前流水线预览（仅运行违禁词检查与可选 AI 生成标题/正文/封面，不发往闲鱼）
    - `POST /api/v1/open/items`：**创建商品**（支持直通创建发布、仅存本地草稿、或通过 `pipeline` 参数按需启用 AI 生成标题/正文/封面；支持传入 `delivery_content` 一站式创建并绑定自动发货卡密规则）
    - `PUT /api/v1/open/items/{item_id}`：编辑更新商品
    - `POST /api/v1/open/items/{item_id}/downshelf`：**商品下架**
    - `POST /api/v1/open/items/{item_id}/reshelf`：**商品重新上架**
    - `POST /api/v1/open/items/{item_id}/polish`：**商品擦亮**
    - `POST /api/v1/open/items/batch-shelf` & `GET /api/v1/open/tasks/{task_id}`：**批量上下架/批量发布异步队列接口**（带随机间隔 `8~20s` 串行执行）

---

## 3. 配置化「上架前处理流水线」（非强制 AI，按需开关）— 优先级 P1

> **核心设计原则**：「上架前 AI 生成标题 / 内容 / 封面图」**必须是可插拔的配置化能力，而不是写死的必经流程**。对于已有现成标题、文案和实拍图的商品，必须支持 `raw / provided` 原样直通上架；对于仅有粗糙标题的货盘（如 89 款虚拟资料清单），可按字段独立开启规则模板或 AI 生成。

- [x] **[PIPE-1] 红黄绿三级违禁词合规检测器（`ComplianceChecker`）**
  - **目标文件**：`app/services/compliance_checker.py`
  - **可配模式**：`compliance_mode: "strict" | "warn" | "off"`（默认 `"strict"`）。
  - **词库分级**：
    - `RED`（涉币/ICO/矿机、外挂/修改器/代挂、私服/盗版影视、站外导流微信号）：`strict` 模式下直接拦截拒绝上架，保护实名闲鱼号。
    - `YELLOW`（网赚、日入、月入、暴利、无脑、揭秘、免授权、破解等夸大/敏感词）：提示告警，若开启了 `template` 或 `ai` 模式则自动脱敏改写后再二次复检。
    - `GREEN`：直接放行。
  - 支持通过配置文件或后台界面自定义增删红线词、黄线词及同义安全替换词典。
- [x] **[PIPE-2] 可配置的标题与正文处理器（`TitleProcessor` & `DescriptionProcessor`）**
  - **目标文件**：`app/services/pre_publish_pipeline.py`
  - **标题模式（`title_mode`）**：
    - `"raw"`：**不调用 AI**，原样使用传入标题（仅做长度截断校验）。
    - `"template"`：**不调用 AI**，基于本地替换词典去除敏感词并套用预设前后缀模板（如 `"{clean_name} 学习参考资料"`）。
    - `"ai"`：调用账号/全局配置的 OpenAI 兼容模型（如 `deepseek-v4.1-flash`），按可配置的 `title_prompt_template` 生成高搜索权重、去敏感化的闲鱼标题。
  - **正文模式（`description_mode`）**：
    - `"raw"`：**不调用 AI**，原样使用传入正文。
    - `"template"`：**不调用 AI**，将传入简介拼接可配置的固定头尾模板（如自动追加“拍下秒发网盘链接，电子学习参考资料一经发出不支持无理由退换”）。
    - `"ai"`：调用大模型按可配置的 `description_prompt_template` 生成自然口吻的商品详情介绍 + 防白嫖声明。
- [x] **[PIPE-3] 可配置的商品封面图处理器（`CoverGenerator`）**
  - **目标文件**：`app/services/cover_generator.py`
  - **封面模式（`cover_mode`）**：
    - `"provided"`：**不自动生成图片**，直接使用调用方传入的图片 URL / 本地文件 / Base64。
    - `"template_card"`：**不调用 AI**，使用 Pillow + `Noto Sans CJK` 字体将标题与固定要点渲染为清爽的知识卡片图（内置米白书卷、极简浅灰、深色极客等 3~4 套配色模板可选）。
    - `"ai_card"`：先由大模型提炼副标题与 3 条核心亮点文案，再调用本地卡片渲染器生成高转化首图（或可选对接外部文生图 API）。
- [x] **[PIPE-4] 预设流水线配置模板（Pipeline Profiles）持久化**
  - 在数据库新增 `publish_profiles` 表，支持保存多套命名预设（例如：`「预设 A：原样直通上架（关闭全部 AI）」`、`「预设 B：虚拟资料 AI 全自动脱敏生图上架」`、`「预设 C：仅固定模板补全声明 + 自动文字封面（免 Token）」`），OpenAPI 调用或前端发品时只需传一个 `profile_id` 即可复用整套开关。

---

## 4. Web 管理后台界面改造 — 优先级 P1

- [x] **[UI-1] 「商品管理」页补齐真实上下架按钮**
  - **目标文件**：`frontend/components/ItemList.tsx`、`frontend/services/api.ts`
  - 在售商品行增加 **「下架」** 按钮；切换显示已下架商品时增加 **「重新上架」** 按钮；顶部支持勾选批量串行上下架。
- [x] **[UI-2] 「商品自动化」页升级为「智能货盘库与配置化发布中心」**
  - **目标文件**：`frontend/components/ProductAutomation.tsx`
  - 新增 **「批量导入货盘」** 弹窗（支持多行文本/CSV 导入：`原始标题 | 售价 | 网盘发货内容 | 可选图片URL`），导入时实时展示红/黄/绿合规标签。
  - 新增 **「上架前流水线开关面板」**：可视化切换 `标题处理（原样 / 模板 / AI）`、`正文处理（原样 / 模板 / AI）`、`封面图（使用原图 / 自动知识卡片 / AI 提炼卡片）`，支持单条点击「预览生成效果」与「立即发布上架并绑定自动发货」。
  - 将原「删除预演计划」支持切换为真实的「低曝光商品自动下架/重发计划」（保留 `dry_run` 作为默认安全模式）。
- [x] **[UI-3] 「系统设置」页增加 OpenAPI Key 管理分区**
  - **目标文件**：`frontend/components/Settings.tsx`
  - 支持一键生成/复制/吊销 `xyb_sk_...` OpenAPI 密钥，并展示 `/docs` 接口文档快捷入口与 `curl` 调用示例。

---

## 5. 养号级定时定量自动上下架调度器 — 优先级 P2

- [x] **[SCHED-1] 每日定量错峰自动铺货调度器**
  - **业务痛点**：个人卖家有 80+ 款货盘时，单日集中发布会被闲鱼判定为职业店群铺货导致限流或强制亮照。
  - **目标能力**：配置账号每日自动上架配额（如每日 `3~5` 件）、允许发布时间窗（如 `10:00-22:00`），后台调度器每日自动从本地 `ready` 状态的绿线货盘池中按随机间隔逐件发布，并自动绑定对应网盘发货规则。
- [x] **[SCHED-2] 滞销品自动下架与重发保鲜闭环**
  - 自动检测上架满 `N` 天（如 14/30 天）且无订单、无近期咨询的商品 $\rightarrow$ 串行执行下架（或按配置可选触发标题微调后重新上架）。

---

## 6. 测试与交付验收要求（Phase 1 — 已全部达成）

- [x] 新增单元测试覆盖：`tests/test_compliance_checker.py`、`tests/test_pre_publish_pipeline.py`、`tests/test_open_api_items.py`、`tests/test_item_lifecycle_mock.py`、`tests/test_gemini_cover_buffer.py`（共 45 项单测全部通过）。
- [x] 前端构建零 TypeScript 报错（`cd frontend && npm run build`）。
- [x] 容器重构建并健康启动（`docker compose -f docker-compose-cn.yml up -d --build`），访问 `http://localhost:8080/openapi.json` 能完整看到所有 `/api/v1/open/*` Schema。
- [x] 修复 `mtop.taobao.idle.item.polish` **v1.0 真机校验擦亮**、黄金时段（`09:15,12:30,19:30`）定点擦亮、低价引流款优先排期（`prioritize_low_price`）及海外大模型词（`OpenAI`/`ChatGPT`/`Claude`）触发 `itemStatus=-9` 静默限流的自动脱敏与识别。

---

## 7. 二期能力建设待办清单（Phase 2 Roadmap）

> 每一项的详细数据库表设计、Mtop 协议细节、防风控边界与单测要求已沉淀至：**[docs/PHASE2_ROADMAP_SPEC.md](./docs/PHASE2_ROADMAP_SPEC.md)**。完成某项后请在此同步勾选 `[x]`。

### P1：流量监控、死链防差评与擦亮精细化（优先推进 · Batch A）

- [x] **[POL-1] 新发布未满 24h 商品的「免擦亮状态」精准识别**
  - **目标文件**：`utils/item_polish.py`、`app/services/shelf_scheduler.py`、`frontend/components/PublishCenter.tsx`
  - **验收标准**：识别刚发布未满 24h 商品的平台免擦亮响应（或创建时长兜底），返回 `skipped_new` 计数而不再误计入 `failed`，UI 清晰展示「新发免擦 X 件」。
- [x] **[MON-1] 全店商品「浏览量 / 想要数 / `-9` 暗中限流」定时采集看板与自动止损**
  - **目标文件**：`app/services/item_metrics_monitor.py`、`app/db_manager.py`、`app/routers/open_api.py`、`frontend/components/ItemList.tsx`、`frontend/components/PublishCenter.tsx`
  - **验收标准**：定时及手动拉取 `mtop.taobao.idle.pc.detail` 的 `browseCnt`、`wantCnt`、`itemStatus` 并落库日快照计算今日增量；新发满 90 分钟商品自动巡检，若命中 `itemStatus == -9` 自动标记 `audit_blocked` 并按开关自动下架止损。
- [x] **[MON-2] 自动发货网盘链接「死链 / 提取码失效」预检与定时巡检**
  - **目标文件**：`app/services/delivery_link_checker.py`、`app/routers/open_api.py`、`frontend/components/PublishCenter.tsx`
  - **验收标准**：免登录探测百度网盘、夸克网盘等分享链接是否失效取消（遇验证码标 `unknown` 绝不误杀），入池预检告警 + 在售死链可选自动下架防差评。

### P2：询单转化率、多规格客单价与云端无人值守生图（Batch B & C）

- [x] **[CONV-1] 询单未拍买家的「单次温和自动跟进（防骚扰版）」**
  - **目标文件**：`app/services/buyer_followup.py`、`app/services/shelf_scheduler.py`、`app/routers/open_api.py`、`frontend/components/PublishCenter.tsx`
  - **验收标准**：仅在白天免打扰窗口（`09:00~22:30`）、买家咨询后 `20~90 分钟` 未下单且无拒绝词时触发，同一 `chat_id` 7 天内严格最多发送 1 次，落表防重。
- [x] **[RADAR-1] 闲鱼爆款雷达与一键做同款入池**
  - **目标文件**：`app/services/xianyu_radar.py`、`app/routers/open_api.py`、`frontend/components/XianyuRadarPanel.tsx`、`frontend/components/PublishCenter.tsx`
  - **验收标准**：基于轻量 Mtop `mtop.taobao.idlemtopsearch.pc.search` (v1.0) 按分类/关键词实时扫描高「想要数」商品并附带红黄绿合规预检，支持「一键做同款入池」走原创改写与封面流水线自动入待发池。
- [ ] **[IMG-1] 纯云端生图 API 可选通道（脱离宿主机 Chrome 插件依赖）**
  - **目标文件**：`app/services/cloud_image_client.py`、`app/services/cover_generator.py`、`frontend/components/PublishCenter.tsx`
  - **验收标准**：新增 `cover_mode = "cloud_image"`，支持 OpenAI Images 兼容接口（Flux / Kolors / GPT-Image）与 Gemini REST 接口直连生图，失败无缝降级本地卡片。
- [x] **[SKU-1] 多规格 SKU 发布支持（「¥0.99 引流档 + ¥4.99+ 完整档」同链接双档）**
  - **目标文件**：`app/services/item_lifecycle.py`、`app/services/item_publisher.py`、`app/routers/open_api.py`
  - **验收标准**：已对齐闲鱼 PC 端 `p_publish-index.js` 真值多规格载荷（`itemSkuList` / `propertyImageList` / `simpleItem="false"`），支持发布与编辑多规格并自动按规格创建 `cards` + `product_variants` 独立发货绑定；真机实测普通账号会返回 `FAIL_BIZ_ITEM_ERROR_MULTI_INVENTORY_ITEM_CAN_NOT_PUBLISH`（需先在闲鱼 App 免费开通「鱼小铺」获取多库存权限，已做 403 清晰错误提示）。

### P3：主动运维告警与滞销重发闭环（Batch A / B）

- [x] **[ALERT-1] 核心异常主动手机推送告警（复用 `notification_channels`）**
  - **目标文件**：`app/services/ops_notifier.py`、`app/services/shelf_scheduler.py`
  - **验收标准**：当发生 Cookie 掉线、滑块风控熔断、`itemStatus=-9` 限流下架或网盘死链时，自动通过已配置的飞书/企微/Bark 渠道推送告警（带 4 小时同类防刷屏冷却）。
- [ ] **[REL-1] 滞销品「彻底下架旧 ID + 换新标题/新封面重发全新商品 ID」**
  - **目标文件**：`app/services/shelf_scheduler.py`、`frontend/components/PublishCenter.tsx`
  - **验收标准**：`stale_action` 新增 `"republish_fresh"`，满 N 天无单无咨询商品下架旧链接后，自动切换封面风格与微调标题发布全新 `item_id`、迁移绑定原网盘发货规则，并计入当日 `daily_quota` 配额。
