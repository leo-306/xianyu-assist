# 二期能力建设技术规范（Phase 2 Roadmap & Engineering Spec）

本文档承接已全部交付上线的 Phase 1（标准 OpenAPI、配置化上架前流水线、Gemini 水位线生图缓冲、黄金时段 `v1.0` 真机擦亮、低价引流优先排期），定义**二期 8 项高价值增量能力（P1 ~ P3）**的技术方案、数据库变更、接口契约与验收标准，供任何 AI Coding Agent（Claude Code、Codex、`dsh`、Cursor、Antigravity 等）按模块独立或批量接力落地。

---

## 0. 全局工程约束（必读）

1. **先读红线**：动手前必须阅读 [AGENTS.md](../AGENTS.md) §2（构建环境）、§4（已实测闲鱼 Mtop 协议铁律）与 §5（账号合规安全红线，**严禁用违禁词测试线上接口，所有 Mtop 写/高频读操作必须串行带随机抖动并接入 `utils.risk_control.guarded_call`**）。
2. **模块化原则**：严禁继续向超过 10,000 行的 `app/reply_server.py` 堆砌大段业务逻辑；新增服务统一放入 `app/services/`，新增路由挂载到 `app/routers/`（或扩展 `app/routers/open_api.py`）。
3. **配置化原则**：所有自动化巡检、二次跟进、通知推送、云端生图均必须做成**后台可开关、参数可配置**的能力，默认提供安全保守值，绝不硬编码写死。
4. **密钥红线**：严禁在代码、测试或文档中写入明文 API Key、管理员密码、Cookie 或真实网盘提取码。

---

## 1. P1 刚需闭环：流量监控、死链防差评与擦亮状态精细化

### [MON-1] 全店商品「浏览量 / 想要数 / `-9` 暗中限流」定时采集看板与自动止损

* **业务痛点**：
  * 目前卖家无法在后台直观看到每件在售商品的实时浏览量（`browseCnt`）、想要数（`wantCnt`）及日增趋势，难以判断哪套封面/标题点击率高。
  * 闲鱼虚拟类目对敏感词会静默置为 `itemStatus = -9`（前端列表看似在售，实则无公开搜索曝光）。新商品发布后 1~2 小时亟需自动回查。
* **数据库扩展（`app/db_manager.py` / `app/services/open_api_store.py`）**：
  * 为 `item_info` 表幂等补齐列（`ALTER TABLE ... ADD COLUMN` 容错）：
    * `browse_count INTEGER DEFAULT 0`
    * `want_count INTEGER DEFAULT 0`
    * `remote_item_status INTEGER DEFAULT 0`
    * `metrics_updated_at TIMESTAMP`
  * 新增快照表 `item_metrics_snapshots(id, cookie_id, item_id, browse_count, want_count, item_status, recorded_date, created_at)`，同商品同自然日 `UNIQUE(cookie_id, item_id, recorded_date)` Upsert，用于计算「今日新增浏览 / 今日新增想要」。
* **后端服务（新增 `app/services/item_metrics_monitor.py`）**：
  * 复用 `XianyuItemLifecycleService.get_remote_item_detail(cookie_id, item_id)`（内部调用 `mtop.taobao.idle.pc.detail` v1.0），每次商品间随机间隔 `4~9 秒`。
  * **新发商品快速体检**：商品发布满 `90 分钟` 后自动拉取一次详情；若发现 `itemStatus == -9`：
    1. 将本地 `listing_status` 标记为 `'audit_blocked'`；
    2. 若配置开启 `auto_downshelf_audit_blocked: true`（默认 `true`），间隔 `8~15 秒` 自动调用 `downshelf_item` 下架止损，并在 `product_catalog`（若关联）记录原因，防止死链拉低店铺权重。
  * **每日定时巡检**：在 `ShelfScheduler` 增加可配巡检时点（如 `13:00,21:30`），更新全店在售商品指标与日快照。
* **API 与前端改造**：
  * `GET /api/open-api/metrics/overview?cookie_id=...`：返回总浏览、今日新增浏览、总想要、今日新增想要、在售数、限流屏蔽数及单品排行。
  * `POST /api/open-api/metrics/refresh`：手动触发异步采集全店在售商品最新指标。
  * 在 `frontend/components/ItemList.tsx` 与 `PublishCenter.tsx` 展示每件商品的 `浏览 X（+今日增量） / 想要 Y` 徽章。

---

### [MON-2] 自动发货网盘链接「死链 / 提取码失效」预检与定时巡检

* **业务痛点**：
  * 虚拟资料发货依赖 `delivery_rules` 与 `product_catalog.delivery_content` 中的百度网盘（`pan.baidu.com`）、夸克网盘（`pan.quark.cn`）、阿里云盘（`alipan.com` / `aliyundrive.com`）分享链接。一旦链接被和谐取消，买家自动收到死链会引发秒退或差评。
* **后端服务（新增 `app/services/delivery_link_checker.py`）**：
  * **URL 提取器**：正则从发货文本中提取网盘 URL 及对应平台类型（无网盘 URL 的纯文本卡密标记为 `not_applicable`）。
  * **免登录存活探测规则（纯 HTTP GET + 轻量页面特征识别，超时 `10s`，单次间隔 `2~4s`）**：
    * **百度网盘**（`pan.baidu.com/s/...`）：请求响应最终 URL 含 `/error` 或正文命中 `"啊哦，你来晚了"`、`"分享的文件已经被取消"`、`"该分享文件已过期"`、`"此链接分享内容可能因为涉及侵权"` $\rightarrow$ 判定 `dead`；命中 `"请输入提取码"`、`"init"` 或文件名标题 $\rightarrow$ 判定 `alive`。
    * **夸克网盘**（`pan.quark.cn/s/...`）：调用夸克公开分享信息页或检查页面/接口返回是否含 `"分享已取消"`、`"文件不存在"`、`"已过期"`（注意若遇反爬 403/验证码，标记为 `unknown` **绝不误判下架**，遵循安全保守原则）。
  * **联动动作**：
    1. `POST /api/open-api/catalog/import` 入池时可选对 `delivery_content` 预检，死链直接标告警；
    2. 支持每周/每日低频巡检在售商品绑定的 `delivery_rules`；仅当明确命中 `dead` 且开启 `auto_downshelf_dead_link` 时自动下架对应商品并触发通知告警。
* **API 与前端改造**：
  * `POST /api/open-api/delivery-links/check`：批量检测当前货盘池与发货规则中的网盘链接存活状态并在 UI 显示绿/红/灰徽章。

---

### [POL-1] 新发布未满 24h 商品的「免擦亮状态」精准识别

* **业务痛点**：
  * 闲鱼平台规则不允许对刚发布未满 24 小时的商品执行擦亮（新品本身已在最新列表前列）。当前 `utils/item_polish.py` 对此类返回码计入了 `failed`，导致午/晚高峰擦亮统计出现误报（如 `already_polished: 3, failed: 2`）。
* **改造方案（`utils/item_polish.py`、`app/services/shelf_scheduler.py`、`frontend/components/PublishCenter.tsx`）**：
  * 在 `polish_item()` 中捕获闲鱼新品免擦亮业务码/文案（如 `FAIL_BIZ_IDLEITEM_POLISH` 家族中包含 `"新发布"`、`"24小时"`、`"暂时无法擦亮"`、`"无需擦亮"` 等特征串，同时记录真实返回码日志以便精确匹配），以及本地 `item_info.created_at` 距今不足一定时长时的兜底识别。
  * 返回新增布尔字段 `"skipped_new": bool`，将其视为正常跳过（不计入 `failed`），并在汇总结构中返回 `{"total", "newly_polished", "already_polished", "skipped_new", "failed"}`，前端状态条同步展示「新发免擦 X 件」。

---

## 2. P2 转化与客单价跃升：询单跟进、双档 SKU 与云端生图

### [CONV-1] 询单未拍买家的「单次温和自动跟进（防骚扰版）」

* **业务痛点**：
  * 新号好不容易来一个咨询买家，问完“在吗/是全套吗”后切出去比价就忘了下单，纯被动 AI 客服白白流失意向客户。
* **安全防骚扰红线（硬约束）**：
  * **同一 `chat_id` 在 7 天内最多只允许触发 1 次主动跟进**（持久化落表 `followup_send_logs(cookie_id, chat_id, item_id, sent_at)`，`UNIQUE(cookie_id, chat_id)`）。
  * 触发条件必须同时满足：
    1. 账号开启 `followup_enabled: true`（默认 `false`，由卖家主动开启）；
    2. 当前时间在允许免打扰窗口内（默认 `09:00 ~ 22:30`，深夜绝不发消息吵醒买家）；
    3. 该会话最后一条买家消息距今已满 `delay_minutes`（默认 `20 分钟`，且不超过 `90 分钟`）；
    4. 该买家针对该商品（或全店）**尚未产生任何订单记录**（查 `orders` 表匹配买家 ID / `chat_id`）；
    5. 买家最后一条消息未包含明确拒绝词（如 `"不要了"`、`"算了"`、`"太贵"`、`"已买"`、`"骗子"`）。
* **话术支持**：支持固定温和模板（带 `{item_title}` 占位符）或轻量 AI 结合上文生成 `≤35字` 补充说明（如强调附带配置笔记、拍下 24h 自动发网盘），通过现有 `XianyuAutoAsync` WebSocket 发送通道发出。

---

### [SKU-1] 多规格 SKU 发布支持（「引流低价档 + 完整全套档」同链接双档）

* **业务痛点**：
  * 单一口价 `¥0.99` 引流虽强但利润薄；标 `¥6.80` 又损失搜索比价点击率。闲鱼成熟虚拟卖家普遍采用双 SKU：外显最低价 `¥0.99`（如「演示预览/目录参考」），默认推荐规格 `¥4.90~6.80`（如「完整源码+部署文档」）。
* **改造方案**：
  * **协议抓包对齐**：在 `app/services/item_lifecycle.py` 的 `build_publish_payload` 扩展可选 `skus: Optional[List[Dict]]` 参数。开发前先用浏览器或现有测试商品抓包确认 PC 端 `mtop.idle.pc.idleitem.publish` (v1.0) 多规格字段结构（`skuList` / `itemSkuDOList` / `propertyList` 及外显 `priceInCent` 取最低 SKU 价的校验规则），若 PC 接口对 `电子资料` 类目限制多 SKU，则回退走 H5/卖家端 SKU 接口并在文档写明实测结论。
  * **分规格自动发货**：对接现有 `cards` / `delivery_rules` 的多规格匹配逻辑（项目已有 `is_multi_spec` 列基础），实现拍规格 A 发预览网盘、拍规格 B 发完整网盘。

---

### [IMG-1] 纯云端生图 API 可选通道（脱离宿主机浏览器依赖）

* **业务痛点**：
  * 当前 `cover_mode = "gemini_raw"` 通过 `auto-chat` 操控宿主机 Chrome 标签页生图，当电脑休眠、Chrome 最小化下载超时或将来迁移至 Linux 云服务器时无法使用，只能回退本地 Pillow 卡片。
* **改造方案（新增 `app/services/cloud_image_client.py`，接入 `app/services/cover_generator.py`）**：
  * 在 `PrePublishPipelineConfig.cover_mode` 新增可选值 `"cloud_image"`。
  * 支持两类标准云端生图协议（密钥与 Base URL 统一存于 `system_settings`，UI 可配）：
    1. **OpenAI Images 兼容接口**（`POST {base_url}/images/generations`，兼容硅基流动 `Kwai-Kolors/Kolors` / `black-forest-labs/FLUX.1-schnell`、NewAPI/OneAPI 中转 `gpt-image-1` / `dall-e-3`）；
    2. **Google Gemini 原生 REST 接口**（`generateContent` / `imagen` 端点）。
  * 复用已打磨成熟的闲鱼小红书高点击提示词模板（便签荧光笔风 / 自然光书桌实拍风 / 温暖编辑插画卡），失败时同样无缝回退本地 `template_card` 保底。

---

## 3. P3 无人值守运维与老品生命周期闭环

### [ALERT-1] 核心异常主动推送告警（复用通知渠道通知飞书 / 企微 / Bark）

* **业务痛点**：
  * `ShelfScheduler` 遇到 `AccountOfflineError`（Cookie 失效需重扫）、`RiskBlockedError`（命中 `RGV587_ERROR` 滑块熔断）、`MON-1` 发现 `-9` 静默限流、`MON-2` 发现网盘死链时，目前仅写日志，卖家无法第一时间获知。
* **改造方案（新增 `app/services/ops_notifier.py`）**：
  * 对接项目现有的 `notification_channels` 表（飞书 Webhook、企业微信、Bark、钉钉、Telegram 等），封装统一告警入口 `notify_ops_event(db, event_type, cookie_id, title, detail)`。
  * **告警防刷屏去重**：同一 `(cookie_id, event_type)` 默认冷却 `4 小时` 内不重复轰炸。

---

### [REL-1] 滞销品「彻底下架旧链接 + 换新标题/新封面重发全新宝贝 ID」

* **业务痛点**：
  * 当前 `ShelfScheduler.sweep_stale` 的 `reshelf_retitled` 是在原 `item_id` 上编辑重上架，历史低转化率标签仍绑定在旧 `item_id` 上，拿不到闲鱼“新发宝贝”流量扶持。
* **改造方案（扩展 `app/services/shelf_scheduler.py`）**：
  * 在 `stale_action` 新增枚举值 `"republish_fresh"`：
    1. 找到原商品关联的 `delivery_rules` 发货内容（或原 `product_catalog` 条目）；
    2. 调用 `downshelf_item(cookie_id, old_item_id)` 下架旧商品；
    3. 等待 `12~25 秒` 随机抖动；
    4. 重新走 `PrePublishPipeline` 换用另一套封面主题（如上次 `memo_note` 本次切 `desk_shot`）和微调后的 SEO 标题，调用 `publish_item` 生成**全新 `item_id`**，自动迁移绑定原网盘自动发货规则，并计入当日 `daily_quota` 配额以防单日发品超标。

---

## 4. 推荐实施顺序与测试验收要求

建议按以下 3 个批次推进，每完成一批运行全量单元测试并重建容器验证：

1. **Batch A（监控与防翻车闭环）**：`[POL-1]` $\rightarrow$ `[MON-1]` $\rightarrow$ `[MON-2]` $\rightarrow$ `[ALERT-1]`
   * 对应单测：`tests/test_item_metrics_monitor.py`、`tests/test_delivery_link_checker.py`、扩展 `tests/test_item_lifecycle_mock.py`。
2. **Batch B（转化率与老品重发）**：`[CONV-1]` $\rightarrow$ `[REL-1]`
   * 对应单测：`tests/test_buyer_followup.py`、扩展 `tests/test_open_api_items.py`。
3. **Batch C（云端生图与多规格 SKU）**：`[IMG-1]` $\rightarrow$ `[SKU-1]`
   * 对应单测：`tests/test_cloud_image_client.py`、`tests/test_multi_sku_publish.py`。

### 统一回归验证命令

```bash
export PATH="/Users/leo/.nvm/versions/node/v20.20.0/bin:/usr/local/bin:$HOME/.orbstack/bin:$PATH"
cd /Users/leo/Documents/xianyu-super-butler

# 1. 前端类型检查与生产构建
cd frontend && npm run build && cd ..

# 2. 重建并启动容器
docker compose -f docker-compose-cn.yml up -d --build

# 3. 使用最新构建镜像运行全量单元测试
docker run --rm --entrypoint python3 -v "$PWD/tests:/app/tests:ro" xianyu-super-butler:latest \
  -m unittest discover -s tests -p "test_*.py" -v
```
