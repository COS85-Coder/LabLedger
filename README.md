# LabLedger · 实验室仪器与标物有效期台账预警系统

> **📦 不懂代码？点这里直接下载 Windows 一键版压缩包：** [**下载最新版 LabLedger_Windows一键版.zip**](https://github.com/COS85-Coder/LabLedger/releases/latest)
> 下载后解压，双击 `一键启动.bat` 即可运行（需先安装 Python 3.10+，安装时勾选 Add Python to PATH）。

▶ 演示视频：B 站 76 秒演示（链接待补充）


面向高校课题组、中小检测实验室和环境监测站的轻量台账系统：统一管理 **仪器设备**、**标准物质/试剂**、**人员上岗证** 三类记录的有效期，自动分级提醒（已过期 / 7 天内 / 30 天内 / 正常），支持扫码查状态、续期留痕、CSV 批量导入导出，以及飞书 / 钉钉 / 企业微信群机器人或邮件推送。

- 纯 Python（FastAPI + SQLite），前端为单个中文页面，**不依赖任何外部 CDN**，实验室局域网 / 内网离线环境可直接运行。
- 核心功能 **不需要 AI、不需要联网、不产生 API 费用**；配置大模型 Key 后可启用 AI 智能识别录入，未配置时自动使用内置本地规则识别。

## 界面截图

| 首页看板（到期分级统计、三类台账） | 手机扫码状态页 |
| --- | --- |
| ![首页看板](screenshots/dashboard.png) | ![手机扫码页](screenshots/mobile.png) |

## 功能一览

| 模块 | 说明 |
| --- | --- |
| 三本台账 | 仪器设备、标准物质/试剂、人员上岗证；支持新增、编辑、删除、按类别 / 状态 / 关键词筛选 |
| 到期分级 | 按服务器本地日期计算：已过期、7 天内到期（紧急）、30 天内到期（提醒）、正常；阈值可在设置中修改 |
| KPI 看板 | 总数 / 已过期 / 7 天内 / 30 天内 四张卡片，点击即可筛选列表 |
| 续期 / 校准 | 登记新的检定、更换或复审结果，自动更新上次日期与有效期，并写入历史记录（审计留痕） |
| 一物一码 | 每条记录生成 SVG 二维码标签，可打印；手机扫码打开 /item/{id} 状态页，显示是否有效及检定历史 |
| CSV | 下载模板、导出（UTF-8 BOM，Excel/WPS 不乱码）、批量导入（逐行校验并汇总新增 / 更新 / 跳过 / 失败原因，兼容 GBK） |
| 预警推送 | 每日定时扫描（默认 09:00），可推送到飞书 / 钉钉 / 企业微信 / 通用 JSON Webhook 和 SMTP 邮件；支持手动扫描、演练、测试推送与日志查看 |
| 智能识别录入 | 粘贴检定证书、标物标签或聊天文字，自动抽取名称、编号、日期、负责人等字段，确认后入库 |
| 多账号与权限（v0.2） | 游客只读；实验员可新增 / 编辑 / 续期 / 导入 / 智能识别，但不能删除；管理员额外可删除记录、管理成员、修改预警设置、清理明面日志 |
| 双层操作日志（v0.2） | 明面操作日志可在网页查看、导出，管理员可删除；底层黑匣子日志只追加、带 SHA-256 哈希链和 HMAC 封印，网页和接口都无法查看或删除，管理员删除明面日志时会连同被删日志的完整快照永久记录 |

## 目录结构

    lab-ledger/
    ├── app/
    │   ├── main.py        # FastAPI 应用、路由、启动初始化、每日定时任务、扫码页渲染
    │   ├── config.py      # .env 配置读取
    │   ├── db.py          # SQLite 表结构与数据操作（items / calibration_logs / alert_settings / alert_logs / users / sessions / audit_logs）
    │   ├── auth.py        # 登录会话、PBKDF2 密码哈希、角色权限校验
    │   ├── audit.py       # 明面操作日志 + 底层哈希链黑匣子日志
    │   ├── alerts.py      # 到期状态计算、消息格式化、Webhook/SMTP 发送、扫描任务
    │   ├── ai_parser.py   # 智能识别：LLM（OpenAI 兼容）+ 本地规则兜底
    │   ├── qr.py          # SVG 二维码生成（segno）
    │   ├── csv_io.py      # CSV 模板 / 导出 / 导入
    │   └── seed.py        # 12 条环境监测实验室演示数据（日期相对今天动态生成）
    ├── static/
    │   ├── index.html     # 管理台单页（内联 CSS/JS，无外部依赖）
    │   └── item_mobile.html  # 手机扫码状态页模板
    ├── tools/
    │   └── verify_shadow_log.py  # 命令行查看并校验底层黑匣子日志
    ├── tests/test_app.py  # pytest 测试
    ├── requirements.txt
    ├── .env.example
    ├── Dockerfile
    ├── CHANGELOG.md
    ├── LICENSE
    ├── screenshots/
    └── README.md

## 本地运行

需要 Python 3.10+。

    cd lab-ledger
    python3 -m venv .venv
    .venv/bin/pip install -r requirements.txt
    cp .env.example .env          # 可选
    .venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8089

Windows 用户也可以直接双击 `一键启动.bat`（会自动创建虚拟环境并安装依赖）。
浏览器打开 http://127.0.0.1:8089/ ；局域网内其他电脑或手机访问 http://服务器局域网IP:8089/ 。
首次启动且数据库为空时，会自动写入 12 条演示数据（可用 AUTO_SEED=false 关闭）。
接口文档：http://127.0.0.1:8089/docs ，健康检查：/health 。

运行测试：

    .venv/bin/python -m pytest -v

## Docker 部署

    docker build -t labledger .
    docker run -d --name labledger -p 8089:8089 -v labledger-data:/app/data --env-file .env labledger

数据保存在 /app/data 卷中，升级容器不会丢失台账。

## 预警推送配置

可在网页右上角「预警与推送设置」中填写，也可以写在 .env 中。

- **飞书**：群设置 → 群机器人 → 添加「自定义机器人」，复制 Webhook 地址；如开启签名校验，把密钥填到 ALERT_WEBHOOK_SECRET。
- **钉钉**：群设置 → 智能群助手 → 添加「自定义」机器人，复制 Webhook；如选择「加签」，把密钥填到 ALERT_WEBHOOK_SECRET。
- **企业微信**：群聊 → 添加群机器人，复制 Webhook 地址。
- **通用 JSON Webhook**：POST JSON，包含 title、text、counts、items 字段。
- **邮件 SMTP**：填写服务器、端口（465 SSL / 587 STARTTLS）、用户名、授权码和收件人（多个用逗号分隔）。

说明：

- 未配置任何渠道时，扫描结果会以「演练」方式写入预警日志，不会发送。
- 设置接口不会返回 Webhook 地址和 SMTP 密码原文，只返回是否已配置及脱敏后的地址；保存时留空表示不修改。
- 每天到达设定整点后自动扫描一次；当天已扫描过不会重复发送。

## 可选 AI 智能识别

默认不配置 LLM_API_KEY，系统使用内置本地规则识别（返回 mode: "local_rules"）。
如需使用大模型，在 .env 中填写 OpenAI 兼容接口：

    LLM_API_KEY=sk-xxxx
    LLM_BASE_URL=https://api.openai.com/v1
    LLM_MODEL=gpt-4o-mini

也可接入其他兼容 /chat/completions 的服务（如 DeepSeek：LLM_BASE_URL=https://api.deepseek.com/v1 、LLM_MODEL=deepseek-chat）。调用失败时会自动退回本地规则识别。

## 主要接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | /health | 健康检查 |
| GET/POST | /api/items | 列表（category / status / q）/ 新增 |
| GET/PUT/DELETE | /api/items/{id} | 详情（含历史）/ 修改 / 删除 |
| POST | /api/items/{id}/renew | 续期 / 校准并记录历史 |
| GET | /api/items/{id}/qr.svg | 二维码 SVG |
| GET | /item/{id} | 手机扫码状态页 |
| GET | /api/stats | KPI 统计 |
| POST | /api/ai/parse | 智能识别录入 |
| GET | /api/csv/template 、/api/csv/export | CSV 模板 / 导出 |
| POST | /api/csv/import | CSV 导入 |
| GET/PUT | /api/alerts/settings | 预警设置（脱敏） |
| POST | /api/alerts/scan | 手动扫描（dry_run、force） |
| GET | /api/alerts/logs | 预警日志（登录后） |
| POST | /api/auth/login 、/api/auth/logout | 登录（写 Cookie 并返回 token）/ 退出 |
| GET | /api/auth/me | 当前登录用户（未登录返回 null） |
| POST | /api/auth/change-password | 修改自己的密码 |
| GET/POST | /api/users | 成员列表 / 新增成员（仅管理员） |
| PATCH/DELETE | /api/users/{id} | 修改（姓名 / 角色 / 启用禁用 / 重置密码）/ 删除成员（仅管理员） |
| GET | /api/audit-logs 、/api/audit-logs/export | 明面操作日志（登录后）/ 导出 CSV |
| DELETE | /api/audit-logs/{id} | 删除一条明面日志（仅管理员，底层黑匣子留痕） |
| POST | /api/audit-logs/batch-delete | 批量删除 / 清空明面日志（仅管理员，底层黑匣子留痕） |

## 账号、权限与操作日志（v0.2）

### 默认账号

首次启动（用户表为空）时自动创建：

| 账号 | 姓名 | 角色 | 默认密码 |
| --- | --- | --- | --- |
| `admin` | 实验室管理员 | 管理员 | `admin123`（可用 `.env` 中 `ADMIN_INIT_PASSWORD` 修改初始值） |
| `lab01` | 实验员小王 | 实验员 | `lab123`（可用 `.env` 中 `MEMBER_INIT_PASSWORD` 修改初始值） |

**使用默认密码的账号首次登录时，系统会强制要求修改密码，修改完成前不能继续操作。** 登录后也可以随时点击右上角「改密码」修改密码。密码使用 PBKDF2-SHA256（每用户随机盐）存储，任何接口都不会返回密码哈希。

### 权限

| 操作 | 游客（未登录） | 实验员 | 管理员 |
| --- | --- | --- | --- |
| 查看台账、统计、扫码页、二维码、CSV 导出 / 模板 | ✅ | ✅ | ✅ |
| 新增、编辑、续期 / 校准、CSV 导入、智能识别录入 | ❌ | ✅ | ✅ |
| 查看 / 导出明面操作日志、查看预警日志 | ❌ | ✅ | ✅ |
| 删除记录、成员管理（新增 / 禁用 / 重置密码 / 删除）、预警设置、手动扫描、删除明面日志 | ❌ | ❌ | ✅ |

系统会阻止删除当前登录的自己，以及禁用、降级或删除最后一个启用状态的管理员。

### 明面操作日志

登录后点击右上角「📋 操作日志」，可按动作筛选、关键词搜索并导出 CSV。管理员可以删除单条、删除选中或清空全部明面日志。

### 底层防篡改黑匣子日志（只能用命令行查看）

所有操作（包括登录、失败登录）都会同步追加写入 `data/.shadow_audit.jsonl`。网页和接口没有任何查看、修改或删除它的入口，管理员也不能。每条记录包含序号、时间、操作人、动作、对象、摘要和完整快照，并通过 `prev_hash` 串成 SHA-256 哈希链，再用封印密钥计算 HMAC 签名；另有一个带 HMAC 的链尾锚点 `data/.shadow_audit.head`，用于发现末尾被删行。管理员删除明面日志时，黑匣子会记录是谁删了哪几条，并保存被删日志的完整内容。

在项目根目录（Windows 上是解压后的 LabLedger 文件夹，先打开命令提示符 `cmd` 并 `cd` 进去）执行：

    # Windows
    .venv\Scripts\python.exe tools\verify_shadow_log.py
    # macOS / Linux
    .venv/bin/python tools/verify_shadow_log.py

常用参数：

    python tools/verify_shadow_log.py --only-deleted-logs   # 只看管理员删除明面日志的记录（含被删内容）
    python tools/verify_shadow_log.py --action item.delete  # 按动作前缀筛选（也可用 user. / visible_log. 等）
    python tools/verify_shadow_log.py --actor admin        # 按操作人账号筛选
    python tools/verify_shadow_log.py --tail 20            # 只看最后 20 条
    python tools/verify_shadow_log.py --full               # 显示完整快照
    python tools/verify_shadow_log.py --json               # JSON 输出

校验通过时输出 `✅ 哈希链与 HMAC 签名校验通过（共 N 条，未被篡改或删行）`，退出码 0；任何一行被改动、删除或调换顺序时输出 `❌ 检测到篡改/删行！` 并指出行号和原因，退出码 1。

封印密钥默认自动生成在 `data/.audit_seal.key`，也可以通过 `.env` 的 `AUDIT_SEAL_KEY` 指定。请备份 `data/` 目录；如果更换密钥，旧日志会显示 HMAC 无效。注意：拥有服务器文件和密钥的人理论上可以整条链重算，这套机制的目标是发现事后篡改和删改痕迹，而不是阻止拥有最高系统权限的人。

## 数据在哪、怎么备份、怎么换电脑

- **数据在哪**：所有数据（台账数据库、操作日志、黑匣子日志、封印密钥）都在项目文件夹下的 `data/` 这一个文件夹里。
- **怎么备份**：定期把整个 `data/` 文件夹复制到 U 盘或网盘即可；建议先关闭程序再复制。
- **怎么换电脑 / 清空**：在新电脑上解压程序后，把旧的 `data/` 文件夹拷过去覆盖，就完成了迁移；删掉 `data/` 文件夹就等于清空全部数据（下次启动会重新生成演示数据和默认账号）。

## 不适合什么场景

LabLedger 定位是小团队的轻量本地台账，以下场景不适合：

- 50 人以上、多个实验室之间需要复杂审批流程和多级权限的大型机构；
- 需要具备法律效力的电子签名、或需要满足 21 CFR Part 11 等合规认证的场景；
- 跨地域、多台设备之间需要实时双向同步的场景（数据保存在单机 / 单台服务器的 SQLite 中）。

## 开源协议与支持服务

- 本项目采用 [MIT 协议](LICENSE) 开源，**免费下载、自行部署使用**。
- 如果实验室需要协助，可以提供以下有偿服务：
  - 远程协助部署，并配置企业微信 / 钉钉 / 飞书 / 邮箱预警推送：**¥99 – ¥299**
  - 按实验室现有表单定制台账字段、导出模板或轻度二次开发：**¥500 起（按需求评估）**
- 联系方式：在本仓库提交 [GitHub Issue](https://github.com/COS85-Coder/LabLedger/issues)，或通过 B 站私信联系。
- 版本变更记录见 [CHANGELOG.md](CHANGELOG.md)。

## 安全提示

v0.2 已加入登录和角色权限，但仍建议只在实验室内网 / 局域网中使用；如需暴露到公网，请在前面加 HTTPS 反向代理。扫码页无需登录即可查看，会展示负责人和存放位置等信息。
