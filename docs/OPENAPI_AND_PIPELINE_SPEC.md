# OpenAPI 接口契约与配置化上架前流水线设计规范

本文档定义 `xianyu-super-butler` 二次开发的核心技术规范，重点覆盖：
1. **对外标准 OpenAPI（`/api/v1/open/*`）**：支持外部 AI Agent、MCP Server、CLI、n8n 工作流直接通过 HTTP API 创建商品、上下架、擦亮、同步与绑定自动发货。
2. **配置化上架前处理流水线（`PrePublishPipelineConfig`）**：将「违禁词检测、AI 生成标题、AI 生成正文、自动生成封面图」设计为**按需开关的可插拔组件**，兼顾“原样直通发品”与“粗糙货盘全自动包装发品”。

---

## 一、 架构数据流总览

```mermaid
flowchart LR
    Caller["外部调用方 (Agent / CLI / n8n / Web UI)"]
    Auth["OpenAPI 鉴权层 (X-API-Key / JWT)"]
    Pipe["配置化上架前流水线 (按开关可选执行: 合规检测 / AI标题 / AI正文 / 封面渲染)"]
    Queue["账号级风控守卫与串行限流队列 (risk_control + 随机抖动)"]
    Lifecycle["Mtop 商品生命周期引擎 (upload / publish / downshelf / edit-reshelf / polish)"]
    Delivery["自动履约联动 (自动创建卡券并绑定商品发货规则)"]

    Caller -->|"REST JSON"| Auth --> Pipe --> Queue --> Lifecycle --> Delivery
```

---

## 二、 OpenAPI 通用规范

### 2.1 路由前缀与文档发现
* **统一前缀**：`/api/v1/open`
* **OpenAPI 3.1 描述文件**：`GET http://localhost:8080/openapi.json`（FastAPI 原生生成，所有端点必须使用强类型 Pydantic `BaseModel` 声明 `request_model` 与 `response_model`，禁止裸写 `request: dict`）。
* **交互式调试页**：`http://localhost:8080/docs`（独立分组 Tag：`OpenAPI - Items & Shelf`、`OpenAPI - Accounts & Tasks`）。

### 2.2 鉴权方式（双兼容）
支持以下任一请求头通过鉴权：
1. **静态 API Key（推荐外部 Agent / 脚本使用）**：
   * `X-API-Key: xyb_sk_<32位随机安全令牌>`
   * 或 `Authorization: Bearer xyb_sk_<32位随机安全令牌>`
2. **管理后台会话 JWT**：
   * `Authorization: Bearer <登录获取的 JWT>`

### 2.3 统一响应结构与标准错误码
```json
{
  "success": true,
  "code": "OK",
  "message": "操作成功",
  "data": {}
}
```

常见业务错误码（HTTP 4xx / 409 / 422 / 502）：
* `COMPLIANCE_REJECTED`（`422`）：命中红线违禁词（涉币/外挂/私服等），已被合规引擎硬拦截。
* `RISK_CONTROL_BLOCKED`（`409`）：目标闲鱼账号正处于滑块/风控冷却期，附带 `remaining_seconds` 与后台人工验证提示。
* `SELLER_VERIFY_REQUIRED`（`403`）：闲鱼返回 `FAIL_BIZ_STRONG_VALID_VERIFY_INFO`，需卖家首次手机扫码签署准入协议。
* `ACCOUNT_OFFLINE`（`401`）：目标闲鱼账号 Cookie 已失效需重新扫码。
* `MTOP_UPSTREAM_ERROR`（`502`）：闲鱼网关返回其他业务失败，响应 `data.ret` 原样透传上游 `ret` 数组便于排障。

---

## 三、 配置化「上架前处理流水线」Schema（`PrePublishPipelineConfig`）

**核心原则**：不是所有商品都需要 AI 生成！调用方可以通过 `profile_id`（引用已保存的预设模板）或内联 `pipeline` 对象，独立控制每一个环节：

```json
{
  "compliance_mode": "strict",
  "title_mode": "raw",
  "description_mode": "raw",
  "cover_mode": "provided",
  "ai_provider_override": null,
  "title_prompt_template": null,
  "description_prompt_template": null,
  "append_footer_template": null,
  "card_theme": "warm_paper"
}
```

### 各字段取值与行为矩阵

| 配置字段 | 可选枚举值 | 默认值（OpenAPI 直通默认） | 具体执行逻辑 |
| :--- | :--- | :--- | :--- |
| `compliance_mode` | `"strict"` \| `"warn"` \| `"off"` | `"strict"` | • `strict`：命中红线违禁词直接报错拦截；若开启了 AI/模板改写，对改写后文本二次校验<br>• `warn`：仅在响应 `warnings` 返回命中词，不阻断<br>• `off`：跳过本地词库扫描 |
| `title_mode` | `"raw"` \| `"template"` \| `"ai"` | `"raw"` | • **`raw`（免 AI）**：原样采用请求传入的 `title`<br>• **`template`（免 AI）**：用规则词典替换黄线词并套用标题模板<br>• **`ai`**：调用大模型把粗糙原始标题改写为合规闲鱼标题（`≤30字`） |
| `description_mode` | `"raw"` \| `"template"` \| `"ai"` | `"raw"` | • **`raw`（免 AI）**：原样采用请求传入的 `description`（为空时使用 `title`）<br>• **`template`（免 AI）**：在 `description` 末尾自动拼接 `append_footer_template`（如免责/不退换声明）<br>• **`ai`**：调用大模型根据标题与补充信息生成完整种草/学习资料详情文案 |
| `cover_mode` | `"provided"` \| `"template_card"` \| `"ai_card"` \| `"gemini_raw"` | `"provided"` | • **`provided`（免生图）**：直接使用请求传入的 `images`（URL / Base64 / 本地路径）<br>• **`template_card`（免 AI）**：当未传图或显式指定时，用 Pillow + 中文字体直接把标题排版渲染成封面卡片图<br>• **`ai_card`**：先让 AI 提炼副标题与 3 条核心卖点，再渲染成高颜值知识卡片首图<br>• **`gemini_raw`（Gemini Plus 联动）**：通过本机 `auto-chat` 桥接调用 Gemini 网页端直出 1:1 海报封面，配合滑动水位线缓冲池（默认 8 件）按排期惰性补图，桥接离线时自动降级本地知识卡片不卡壳 |
| `card_theme` | `"auto"` \| `"memo_note"` \| `"editorial_card"` \| `"desk_shot"` \| `"minimal_zine"` \| `"folder_pack"` \| `"warm_paper"` \| `"clean_white"` \| `"dark_tech"` \| `"sage_note"` | `"warm_paper"` | 控制 `gemini_raw`（`auto` 自由高审美混搭 / 荧光笔便签风 / 温暖现代插画卡 / 自然光桌面风 / 极简留白）及本地卡片渲染器的视觉风格 |
| `cover_prompt_template` | `string` \| `null` | `null` | 可选：完全自定义 `gemini_raw` 的生图提示词模板，支持 `{title}` / `{subtitle}` / `{bullets}` 占位符 |
| `append_delivery_card` | `bool` | `false` | 可选开关：开启后在首图后自动拼装并上传第 2 张『包含内容与 24h 自动发网盘流程说明』副图 |

### 典型调用组合示例
1. **场景 1：外部已有完整图文，纯当标准闲鱼发品 API 用（零 AI 介入）**
   不传 `pipeline`（全部走默认 `raw` + `provided`），直接传 `title`、`description`、`price`、`images` 即可原样发布。
2. **场景 2：导入只有一行粗糙标题的虚拟资料清单（全自动 AI 包装）**
   传 `pipeline: {"compliance_mode": "strict", "title_mode": "ai", "description_mode": "ai", "cover_mode": "ai_card"}`，只需给一个 `raw_title` 和 `price`，系统自动完成脱敏、写标题、写详情、画封面图、上传闲鱼 CDN、发布上架并绑定网盘发货链接。
3. **场景 3：不消耗 Token 的快速批量规则生品**
   传 `pipeline: {"title_mode": "template", "description_mode": "template", "cover_mode": "template_card"}`，毫秒级本地规则替换 + 本地渲染文字卡片图并上架。

---

## 四、 核心 OpenAPI 端点详细定义

### 4.1 查询可用账号列表
* **`GET /api/v1/open/accounts`**
* **用途**：获取 `cookie_id`（闲鱼用户 UID）、昵称、在线心跳状态、是否处于风控冷却。

### 4.2 上架前流水线预览（Dry-Run，不发往闲鱼）
* **`POST /api/v1/open/items/prepare`**
* **用途**：供前端或外部 Agent 在正式发布前预览 AI 改写后的标题、详情、生成的本地封面预览图 URL 以及红黄绿合规检测报告。

### 4.3 创建商品（立即发布上架 或 存为待发草稿）
* **`POST /api/v1/open/items`**
* **请求体（`CreateItemOpenRequest`）**：
  ```json
  {
    "cookie_id": "2221732934637",
    "publish_immediately": true,
    "title": "小学生练字字帖在线排版生成工具",
    "description": "支持田字格、米字格排版与A4打印参考...",
    "price": 9.90,
    "orig_price": 0,
    "quantity": 1,
    "free_shipping": true,
    "category": {
      "cat_id": "50023914",
      "cat_name": "电子资料",
      "channel_cat_id": "202036301"
    },
    "location": {
      "prov": "浙江",
      "city": "杭州",
      "area": "余杭区",
      "division_id": 330110,
      "gps": "30.379809,119.764982",
      "poi_id": "B023B07SGS",
      "poi_name": "径山寺"
    },
    "images": [
      "https://example.com/my-cover.jpg"
    ],
    "delivery_bind": {
      "enabled": true,
      "card_type": "text",
      "content": "百度网盘链接：https://pan.baidu.com/s/xxx 提取码：8888"
    },
    "profile_id": null,
    "pipeline": {
      "compliance_mode": "strict",
      "title_mode": "raw",
      "description_mode": "raw",
      "cover_mode": "provided"
    }
  }
  ```
  *注：`location` 与 `category` 均可省略——省略 `category` 时默认使用已验证的 `电子资料`（`50023914` / `202036301`）；省略 `location` 时自动读取账号默认发货地配置。当 `cover_mode` 为 `"template_card"` 或 `"ai_card"` 时，`images` 可传空数组 `[]`。*

* **成功响应（`200 OK`）**：
  ```json
  {
    "success": true,
    "code": "OK",
    "message": "商品发布成功并已绑定自动发货规则",
    "data": {
      "item_id": "1101736171554",
      "item_url": "https://www.goofish.com/item?id=1101736171554",
      "listing_status": "on_sale",
      "final_title": "小学生练字字帖在线排版生成工具",
      "final_description": "支持田字格、米字格排版与A4打印参考...",
      "uploaded_images": [
        "https://img.alicdn.com/imgextra/i4/O1CN01..._!!2221732934637-0-fleamarket.jpg"
      ],
      "compliance": {
        "risk_level": "GREEN",
        "hits": []
      },
      "delivery_rule_id": 12,
      "card_id": 8
    }
  }
  ```

### 4.4 单商品下架、重新上架、编辑与擦亮

| 动作 | HTTP 方法与路径 | 请求体关键参数 | 底层闲鱼 Mtop 实现要点 |
| :--- | :--- | :--- | :--- |
| **下架商品** | `POST /api/v1/open/items/{item_id}/downshelf` | `{"cookie_id": "2221732934637"}` | 调 `mtop.taobao.idle.item.downshelf` (**v2.0**)，成功后更新 `item_info.listing_status = 'off_shelf'` |
| **重新上架** | `POST /api/v1/open/items/{item_id}/reshelf` | `{"cookie_id": "2221732934637", "price": null, "title": null, "description": null}` | 调 `mtop.idle.pc.idleitem.editDetail` (v1.0) 取原商品结构 $\rightarrow$ **强制设 `itemStatus = "0"`**（可选应用覆盖字段与 `pipeline`）$\rightarrow$ 调 `mtop.idle.pc.idleitem.edit` (v1.0)，更新 `listing_status = 'on_sale'` |
| **编辑商品** | `PUT /api/v1/open/items/{item_id}` | `{"cookie_id": "...", "title": "...", "description": "...", "price": 12.9, "images": [...]}` | 调 `editDetail` 合并修改字段后提交 `mtop.idle.pc.idleitem.edit` (v1.0)，保持原 `itemStatus` 不变 |
| **擦亮商品** | `POST /api/v1/open/items/{item_id}/polish` | `{"cookie_id": "2221732934637"}` | 复用 `utils.item_polish.polish_item` (`mtop.taobao.idle.item.polish` **v2.0**)，若返回 `IDLEITEM_POLISH_AGAIN` 视为幂等成功 (`already_polished: true`) |
| **查询商品列表** | `GET /api/v1/open/items` | Query: `cookie_id`, `status=on_sale\|off_shelf\|all`, `sync_remote=false`, `page=1`, `page_size=20` | 默认读本地 `item_info`；当 `sync_remote=true` 时先触发一次 `XianyuLive.get_all_items()` 同步最新线上状态再返回 |

### 4.5 批量上下架 / 批量发布异步队列接口（防风控必备）
* **`POST /api/v1/open/items/batch-shelf`**
  * 请求体：`{"cookie_id": "2221732934637", "action": "downshelf" | "reshelf" | "polish", "item_ids": ["id1", "id2"], "min_delay_sec": 8, "max_delay_sec": 20}`
  * 行为：当 `item_ids` 数量 `> 1` 时，创建后台异步任务返回 `task_id`，内部严格串行执行，每次操作间隔 `random.uniform(min_delay_sec, max_delay_sec)` 秒；若中途遇到滑块风控立即熔断中止剩余任务并记录失败原因。
* **`GET /api/v1/open/tasks/{task_id}`**
  * 查询批量异步任务的进度（`queued` / `running` / `completed` / `aborted_by_risk`）及逐条商品执行明细。

---

## 五、 真实已验证 Mtop 报文结构参考（供实现层直接对齐）

### 5.1 新建发布 `mtop.idle.pc.idleitem.publish/1.0/` 核心 `data` 结构
> 完整实测样本见本地 `./data/captured_publish_payload.json`。

关键字段提取：
* **图文分离标志**：闲鱼新版网页端发布默认采用首行充当标题的合并文本模式：
  ```json
  "itemTextDTO": {
    "desc": "<标题首行>\n<正文描述>",
    "title": "<标题首行>\n<正文描述>",
    "titleDescSeparate": false
  }
  ```
* **价格（单位为“分”的字符串）**：
  ```json
  "itemPriceDTO": {
    "priceInCent": "990"
  }
  ```
* **主图列表（上传接口返回的 CDN URL 与像素宽高）**：
  ```json
  "imageInfoDOList": [
    {
      "extraInfo": { "isH": "false", "isT": "false", "raw": "false" },
      "isQrCode": false,
      "url": "https://img.alicdn.com/imgextra/...",
      "heightSize": 1800,
      "widthSize": 1800,
      "major": true,
      "type": 0,
      "status": "done"
    }
  ]
  ```
* **`电子资料` 类目与标签结构**：
  ```json
  "itemCatDTO": {
    "catId": "50023914",
    "catName": "电子资料",
    "channelCatId": "202036301"
  },
  "itemLabelExtList": [
    {
      "channelCateName": "电子资料",
      "channelCateId": "202036301",
      "labelType": "common",
      "propertyName": "分类",
      "isUserClick": "0",
      "from": "newPublishChoice",
      "propertyId": "-10000",
      "labelFrom": "newPublish",
      "text": "电子资料",
      "properties": "-10000##分类:202036301##电子资料"
    }
  ]
  ```
* **包邮与发布场景固定参数**：
  ```json
  "freebies": false,
  "itemTypeStr": "b",
  "quantity": "1",
  "simpleItem": "true",
  "defaultPrice": false,
  "itemPostFeeDTO": {
    "canFreeShipping": true,
    "supportFreight": true,
    "onlyTakeSelf": false
  },
  "uniqueCode": "<每次请求生成的唯一字符串，如毫秒时间戳+随机数或uuid4.hex>",
  "sourceId": "pcMainPublish",
  "bizcode": "pcMainPublish",
  "publishScene": "pcMainPublish"
  ```

### 5.2 重新上架 `mtop.idle.pc.idleitem.edit/1.0/` 关键注意点
1. 先请求 `mtop.idle.pc.idleitem.editDetail/1.0/`（入参 `{"itemId": "<item_id>"}`）。
2. 将返回的 `data` 中有效业务字段提取出来后，**必须强制覆盖**：
   * `payload["itemId"] = str(item_id)`
   * **`payload["itemStatus"] = "0"`**（下架商品读出的值是 `-2`，必须改成 `"0"` 才会恢复在售！）
   * `payload["uniqueCode"] = uuid.uuid4().hex`
   * `payload["bizcode"] = "pcMainPublish"`
   * `payload["publishScene"] = "pcMainPublish"`
   * 确保 `itemPostFeeDTO` 内的 `canFreeShipping`、`supportFreight`、`onlyTakeSelf` 转回原生 JSON `bool` 类型（`editDetail` 有时返回 `"true"` / `"false"` 字符串）。
