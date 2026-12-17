# AGENTS.md — 闲鱼超级管家二次开发协作指南

本文件面向所有在本仓库（`/Users/leo/Documents/xianyu-super-butler`）工作的 AI Coding Agents（Antigravity、Claude Code、Codex、DeepSeek Harness / `dsh`、Cursor 等），提供统一的环境上下文、已验证协议真值、安全红线与二开架构约定。

---

## 1. 相关核心文档索引

在开始任何功能开发前，请先阅读以下持久化文档：
1. **[TODO.md](./TODO.md)**：全量优化点、Phase 1 已完成基线与 Phase 2 待办 Checklist、目标模块路径与验收标准（完成某项后请同步勾选 `[x]`）。
2. **[docs/PHASE2_ROADMAP_SPEC.md](./docs/PHASE2_ROADMAP_SPEC.md)**：二期 8 项增量能力（浏览/想要监控看板、`-9` 限流自动止损、网盘死链巡检、新发免擦亮识别、未拍温和跟进、云端生图 API、多规格 SKU、滞销换 ID 重发、主动告警）详细技术设计规范。
3. **[docs/OPENAPI_AND_PIPELINE_SPEC.md](./docs/OPENAPI_AND_PIPELINE_SPEC.md)**：对外 OpenAPI（创建商品、上下架、擦亮、发货绑定）接口契约，以及「配置化上架前 AI 标题/内容/封面图流水线」详细 Schema 规范。
4. **[docs/XIANYU_GROWTH_AND_OPERATIONS_GUIDE.md](./docs/XIANYU_GROWTH_AND_OPERATIONS_GUIDE.md)**：闲鱼虚拟资料新号冷启动算法逻辑、“零点击”病因诊断、SEO 标题公式、封面视觉规律与人机协同破零 SOP。
5. **[docs/XIANYU_COMPLIANCE_RULES.md](./docs/XIANYU_COMPLIANCE_RULES.md)**：由手机端录屏完整提取的 **《闲鱼社区信息发布规范》（2026年9月7日最新修订版）全文**、真实 7 天封号复盘档案、虚拟资料高频红线清单与“对标模仿法”安全发布 SOP（**所有标题/描述/封面生成逻辑必须严格遵守**）。

---

## 2. 本机运行与部署环境（macOS Apple Silicon `arm64`）

* **Docker 运行时**：已安装本机原生 OrbStack（Docker Context: `orbstack`，Socket: `~/.orbstack/run/docker.sock`）。若非交互 Shell 找不到 `docker`，请确保 `PATH` 包含 `/usr/local/bin:$HOME/.orbstack/bin`。
* **源码与容器构建方式**（国内镜像源加速，**修改前后端代码后统一用此命令重构建生效**）：
  ```bash
  cd /Users/leo/Documents/xianyu-super-butler
  docker compose -f docker-compose-cn.yml up -d --build
  ```
* **持久化挂载卷（重构建不丢数据）**：
  * `./data` $\rightarrow$ `/app/data`（SQLite 主库 `/app/data/xianyu_data.db`）
  * `./logs` $\rightarrow$ `/app/logs`
  * `./backups` $\rightarrow$ `/app/backups`
  * `./global_config.yml` $\rightarrow$ `/app/global_config.yml`
* **服务端点**：
  * Web 管理后台：`http://localhost:8080/`（管理员账号见 `.env`，切勿在代码或文档中硬编码明文密码）
  * FastAPI Swagger / OpenAPI Schema：`http://localhost:8080/docs` 与 `http://localhost:8080/openapi.json`
  * 健康检查：`http://localhost:8080/health`
* **AI 模型网关参考**：
  * 本机 `~/.dsh` 配置了 OpenAI 兼容网关 `https://api.squarefaceicon.org/v1`（模型：`deepseek-v4.1-flash`，密钥引用 `~/.dsh/.credentials.yaml` 中的 `SQUAREFACE_API_KEY`，已在数据库 `system_settings` 与账号 AI 配置中落库生效，**严禁将明文 API Key 提交进代码库**）。

---

## 3. 代码库关键模块地图

| 路径 | 职责说明 |
| :--- | :--- |
| `Start.py` | 容器启动入口，初始化数据库、Cookie 管理任务与 Uvicorn 服务 |
| `app/reply_server.py` | FastAPI 主应用路由入口（计划将新增的 `/api/v1/open/*` 独立拆分至 `app/routers/open_api.py` 挂载，避免继续膨胀单文件） |
| `app/db_manager.py` | SQLite 数据库 Schema、迁移与 CRUD 封装 |
| `app/ai_reply_engine.py` | 售前客服与议价 AI 回复引擎（支持 OpenAI 兼容 / Gemini / DashScope） |
| `app/product_automation.py` | 现有商品自动化服务（目前仅有本地素材筛选和 `dry_run` 删除预演，待扩展真实发布与上下架能力） |
| `XianyuAutoAsync.py` | 闲鱼 WebSocket 长连接保活、消息收发与在售商品列表同步（`get_all_items`） |
| `utils/xianyu_seller_api.py` | 卖家端（`seller.goofish.com`）订单、SKU、评价、小红花 Mtop 客户端与风控熔断守卫接入 |
| `utils/item_polish.py` | 商品擦亮接口封装（`mtop.taobao.idle.item.polish` **v1.0** 真机校验版，`v2.0` 不校验当日状态勿用） |
| `utils/image_uploader.py` | 闲鱼图片 CDN 上传器（`stream-upload.goofish.com/api/upload.api`） |
| `utils/risk_control.py` | 账号级请求限流与风控熔断冷却器（新增写接口必须接入此守卫！） |
| `frontend/components/` | React 19 + TypeScript + Tailwind 管理端界面（构建输出至 `static/`） |

---

## 4. 已真机实测验证的闲鱼协议铁律与避坑指南（必读）

以下结论均已在真实闲鱼账号上完成端到端实测验证，实现上下架与发品代码时**必须严格遵循**，切勿盲目照搬外部过时开源代码：

1. **Mtop 统一签名机制**：
   * `appKey = "34839810"`，从账号最新 Cookie 的 `_m_h5_tk` 取下划线前半段 `token`，计算 `sign = md5(f"{token}&{timestamp_ms}&34839810&{compact_json_data}")`（复用 `utils.xianyu_utils.generate_sign`）。
   * **每次请求响应后必须合并响应头 `Set-Cookie` 下发的新 `_m_h5_tk` / `_m_h5_tk_enc` 并回写数据库**；若返回 `TOKEN_EXPIRED` / `TOKEN_EXOIRED`，使用新令牌自动重签重试 1 次。
2. **新商品发布（`mtop.idle.pc.idleitem.publish` v1.0）**：
   * 实测闲鱼 PC 网页端已原生支持 **`电子资料` 类目**（`catId: "50023914"`, `channelCatId: "202036301"`）直接发布包邮商品。
   * 真实抓包成功样本已保存在本地 `./data/captured_publish_payload.json`（在 `.gitignore` 保护范围内），开发 `publish` 接口时直接以该 JSON 结构为唯一真值模板。
   * 若新账号未完成首次卖家实名准入认证，接口会返回 `FAIL_BIZ_STRONG_VALID_VERIFY_INFO::未签署相关认证协议`，OpenAPI 需原样透传清晰错误码提示人工扫码认证。
3. **商品下架（`mtop.taobao.idle.item.downshelf` v2.0）**：
   * 注意版本号必须是 **`2.0`**（传 `1.0` 会报错），请求体为 `{"itemId": "<item_id>"}`。下架成功后商品内部状态变为 `itemStatus = -2`。
4. **商品重新上架（`editDetail` + `edit` 组合，修复开源社区通病）**：
   * 闲鱼**不存在** `mtop.taobao.idle.item.reshelf` 或 `upshelf` 接口（实测返回 `FAIL_SYS_API_NOT_FOUNDED`）。
   * 正确的重上架流程：先调 `mtop.idle.pc.idleitem.editDetail` (v1.0) 读取完整商品 DTO $\rightarrow$ 构造提交载荷时**必须显式将 `itemStatus` 覆盖为 `"0"`**（下架态读出来是 `-2`，若原样传 `-2` 给 `mtop.idle.pc.idleitem.edit`，接口虽返回 `SUCCESS` 但商品依然停留在已下架状态！）$\rightarrow$ 调用 `mtop.idle.pc.idleitem.edit` (v1.0) 提交。
5. **商品擦亮（`mtop.taobao.idle.item.polish` v1.0）与敏感词静默屏蔽（`itemStatus = -9`） / 图片 OCR 违规**：
   * 实测 `mtop.taobao.idle.item.polish` 的 `v=2.0` 会无脑返回 `SUCCESS`（`{"exposure": true}`），不校验当日擦亮额度；**必须使用 `v=1.0`**，当日已擦亮过的商品会返回 `FAIL_BIZ_IDLEITEM_POLISH_AGAIN::宝贝已经擦亮过了，请刷新一下~`（视为幂等成功 `already_polished=True`）。闲鱼每日 `09:00` 重置擦亮资格，严禁在 `00:00~09:05` 消耗擦亮次数。
   * 闲鱼不仅审标题与正文，**还会对商品图片/封面做全量 OCR 审核**！实测封面图残留 `OpenAI` 字样即使标题已脱敏，仍会被判“涉及 chatgpt 服务违禁风险”并删商品；因此所有封面文字与生图 Prompt 必须强制过 `ComplianceChecker` 脱敏/拦截。
   * 闲气值初始 100 分，**扣至 80 分（含）以下直接触发全店下架 + 7 天封禁限权**（实测“自动签到/每日积分助手”类描述一次性扣 **-20 分**直接封号 7 天）。详情见 [docs/XIANYU_COMPLIANCE_RULES.md](./docs/XIANYU_COMPLIANCE_RULES.md)。
6. **推理模型 `max_tokens` 预算陷阱**：
   * `deepseek-v4.1-flash` 等带思维链（Reasoning）的模型在 `max_tokens=200` 时会将额度耗尽在思维链上，触发 `ReasoningBudgetExhausted` 导致无谓的二次重试（额外增加 8~10 秒延迟）。所有调用此类模型的默认 `max_tokens` 应设为 `>= 800`。

---

## 5. 账号安全与测试合规红线（最高优先级）

1. **严禁使用高危违禁商品测试线上接口**：
   * 任何自动化联调、冒烟测试、上下架测试，**只允许使用纯技术学习工具类绿线白名单内容**（如“练字字帖前端排版学习工程”、“垃圾分类识别小程序练习参考”）。
   * **绝对禁止**向闲鱼上传任何涉及虚拟货币/区块链/ICO/矿机、游戏外挂/修改器/私服/GM后台、**自动签到/刷积分/打卡脚本/第三方 AI 积分额度服务**、代挂/爬虫/群发/接码/VPN 黑产、**盗版网课/考研考公教培机构资料（如王道、肖秀荣、粉笔等）/电子书合集**、盗版影视及含有“网赚/日入过千/暴利/揭秘/加微/二维码/网址”字样的商品或测试数据。
   * **文案与封面最佳实践（对标模仿法）**：生成标题、描述与封面时，优先参考闲鱼上已有且长期正常在售的同品类合规商品的朴实个人卖家表达，切勿凭空堆砌敏感技术品牌词或营销黑话。
2. **写操作限流与风控熔断**：
   * 批量创建、上架、下架、擦亮严禁并发瞬时请求，必须经过串行随机抖动队列（写操作建议间隔 `8~20 秒`），并接入 `utils.risk_control` 熔断器；一旦命中 `RGV587_ERROR` / 滑块验证立即暂停队列，绝不死循环重试。
