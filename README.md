<div align="center">

<h1>Super-Recruitment</h1>

<p><strong>从简历到入职，清晰推进每一步。</strong></p>

<p>面向 HR 的招聘工作台，以 AI 辅助解析和评估，用人工审批推进面试、Offer 与入职。</p>

<p>
  <img src="https://img.shields.io/badge/Python-3.11-3776AB?logo=python&logoColor=white" alt="Python 3.11">
  <img src="https://img.shields.io/badge/Web-FastAPI-009688?logo=fastapi&logoColor=white" alt="FastAPI">
  <img src="https://img.shields.io/badge/AI-OpenAI%20compatible-E7B679" alt="OpenAI-compatible models">
  <img src="https://img.shields.io/badge/Storage-SQLite-617F91?logo=sqlite&logoColor=white" alt="SQLite storage">
</p>

<p><a href="#预览">预览</a> · <a href="#功能特性">功能特性</a> · <a href="#安装与配置">安装与配置</a> · <a href="#运行">运行</a> · <a href="#项目结构">项目结构</a></p>

</div>

## 预览

<p align="center">
  <img src="demo/super-recruitment-preview.gif" alt="Super-Recruitment 简历、AI 评估、面试、Offer 与入职流程示意动画" width="960">
</p>

以下为各个功能的预览

<details>
<summary>1. 登录与工作台：岗位筛选、看板 / 列表与主题切换</summary>

![登录与工作台操作录屏](demo/01_登录与工作台.webp)

</details>

<details>
<summary>2. 数据采集与解析：上传简历、补全资料、确认入库</summary>

![数据采集与解析操作录屏](demo/02_数据采集与解析.webp)

</details>

<details>
<summary>3. AI 评估与排期：复核评估、生成时段、候选人预约</summary>

![AI 评估与排期操作录屏](demo/03_AI评估与排期.webp)

</details>

<details>
<summary>4. 面试反馈与 Offer：填写反馈、审批条款、候选人接受</summary>

![面试反馈与 Offer 操作录屏](demo/04_面试反馈与Offer.webp)

</details>

<details>
<summary>5. 入职跟进与审计：完成事项、确认到岗、查看月历与日志</summary>

![入职跟进与审计操作录屏](demo/05_入职跟进与审计.webp)

</details>

## 功能特性

- **岗位管理** — 维护招聘类型、负责人和岗位要求（JD），按岗位查看投递。修改岗位名称或 JD 后会提示重新评估，保留已有招聘进度。
- **简历采集与整理** — 批量上传 TXT、Markdown、文字版 PDF、DOCX，或直接粘贴文字。逐份核对原文、补齐资料，按姓名和手机号查重。
- **有依据的 AI 评估** — 对照岗位 JD 生成结构化评分、匹配证据与待核实项；支持 OpenAI-compatible 模型接口，评估结果交由 HR 复核。
- **按投递推进招聘** — 同一候选人可投递多个岗位，分别记录进度；支持秋招与实习，实习初筛通过后自动跳过测评、笔试环节，进入面试。
- **面试预约与反馈** — 指定面试官，选择线下地点或腾讯会议。候选人通过链接选时，HR 可改期、取消和登记多轮反馈。
- **Offer 与入职衔接** — 审批后可发邮件或单独转交答复链接。候选人接受后自动生成入职任务，由 HR 确认到岗。
- **工作台与招聘看板** — 按招聘阶段查看候选人，支持关键词、岗位筛选与看板/列表切换；提供今日面试、内部面试月历、漏斗统计、浅色与深色主题。
- **跟进、通知与导出** — 跟踪超时任务，支持 SMTP 邮件、企业微信群机器人通知和 XLSX/CSV 导出；导出文件可人工上传至腾讯文档。
- **记录可追溯** — SQLite 保存业务状态与审计日志；管理端需要登录，个人发件邮箱按 HR 账号配置，模型密钥可在设置页保存或清除。

AI 提供辅助意见，筛选、面试结论、Offer 和到岗确认保留人工决策。

## 安装与配置

推荐使用 **Windows、PowerShell、Python 3.11 和 Conda**。前端由 Jinja2 模板与原生 JavaScript 提供，无需单独构建；运行前端测试时需要 **Node.js**。

### 1. 安装

```powershell
git clone https://github.com/IT-coder-Yy/Super-Recruitment.git
cd Super-Recruitment
.\scripts\setup.ps1
conda run --no-capture-output -n testin python -m app.accounts create first-admin --admin
```

安装脚本会创建或复用 `testin` Conda 环境、安装 [requirements.txt](requirements.txt)，并在 `.env` 不存在时根据 [.env.example](.env.example) 创建配置并生成随机会话密钥。最后一行只在首次建号时执行，按提示设置至少 12 个字符的密码。已有账号可直接登录。

<details>
<summary>不使用 Conda：手动安装</summary>

先准备 Python 3.11，再执行：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
. .\scripts\initialize_env.ps1
.\.venv\Scripts\python.exe -m app.accounts create first-admin --admin
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

</details>

### 2. 按需连接服务

| 服务 | 配置项 | 配置说明 |
| --- | --- | --- |
| **AI 模型** | `LLM_PROVIDER`、`LLM_BASE_URL`、`LLM_MODEL`、`LLM_API_KEY` | 填写兼容接口地址、模型与密钥，并选择 `openai_compatible` 后启用在线评估。 |
| **腾讯会议** | `MEETING_PROVIDER`、`TENCENT_MEETING_TOKEN` | 线上预约需要设置 `tencent_mcp` 并提供个人 Token。线下面试只需填写地点和面试官。 |
| **邮件** | `SMTP_HOST`、`SMTP_PORT`、`SMTP_SSL`、`SMTP_USERNAME`、`SMTP_PASSWORD`、`SMTP_FROM` | 配置发件服务器和发件地址后，可发送测评、笔试、面试邀请和 Offer 邮件。 |
| **企业微信 · 可选** | `WECOM_WEBHOOK_URL` | 配置企业微信群机器人 Webhook，用于发送内部通知。 |
| **公开访问地址** | `APP_PUBLIC_BASE_URL` | 生成候选人预约与 Offer 链接，默认 `http://127.0.0.1:8000`；跨设备使用时应改为候选人能够访问的地址。 |
| **本地存储与会话** | `DATABASE_URL`、`APP_SECRET_KEY` | 默认使用本地 SQLite；共享部署前更换示例会话密钥。 |
| **备份保留天数** | `BACKUP_RETENTION_DAYS` | 在 `.env` 中指定正整数，默认 7 天。启动、生成备份及运行中每小时会检查本库到期的备份，同时清理数据库副本、附件与配置副本。 |
| **清除后的审计保留天数** | `AUDIT_RETENTION_DAYS` | 在 `.env` 中指定正整数，默认 7 天，从资料清除成功时起计算。应用启动和运行期间每小时清理到期的最小审计记录。 |

候选人列表和工作台默认每页 20 条。接口 `GET /api/candidates` 保留数组格式，支持 `page`、`limit`（1–100）、`q`、`job_id`、`status`、`recruitment_type` 和 `archived`；响应头 `X-Total-Count` 给出筛选后的投递总数。导出仍包含所选招聘类型的全部投递。

归档可恢复，历史统计与已安排的流程保留。永久清除需输入 `DELETE`，会清除本账号该候选人的投递、关联导入原件、解析副本和通知，只保留审计的操作者、时间、动作和内部编号。升级前已删除候选人留下的导入，可在导入记录中选择“清除遗留导入”。此前下载或发出的文件由接收方管理。备份在保留期内可含旧资料，从备份恢复后，应在重新开放前核对并补做备份之后的清除操作。

同一候选人有多笔遗留导入时，最后一笔清除成功后，候选人的创建、删除两条审计才开始计时。升级时，可核对旧清除凭证的匿名审计按原清除时间计时。若只能确认已清除，无法区分删除日期和后续清除日期，则从升级时计时。归属不明的旧记录保留供管理员核对。

旧入职备注缺少投递归属时，清除会停止并显示待核对的审计编号。共用附件仍有引用时会显示待清理，最后一个引用释放后重试。新备份的文件名带有库内保存的来源标识，整目录迁移后仍能到期清理。若迁移的是早于该标识的清单，可在 `.env` 的 `BACKUP_PREVIOUS_DATABASE_PATH` 填入核实过的原数据库绝对路径。既无清单也无来源标识的旧备份保留供核对。

原件被占用或共用时，删除凭证和已清空的相关审计会保留到最后一个关联文件清理完成，再按 `AUDIT_RETENTION_DAYS` 计时。升级前积压的文件只有文件名，可能相关的旧凭证从这批旧文件全部清完后起算。新清除逐笔计时。

模型和企微的网页设置保存在 `data/runtime.env`，首次运行时从环境变量或 `.env` 导入。已有安装优先通过 **系统设置** 修改这些配置。在线模型调用失败会报告错误。

腾讯会议模式和 Token 在部署环境或 `.env` 中配置，修改后重启。真实会议请求不自动重试；建会、改期或取消结果未知时，先在排期页查询核实，避免重复创建。

<details>
<summary>邮箱配置与个人发件账号</summary>

部署默认邮箱写入 `.env`，修改后重启。以 QQ 邮箱为例：

```dotenv
SMTP_HOST=smtp.qq.com
SMTP_PORT=465
SMTP_SSL=true
SMTP_USERNAME=你的完整QQ邮箱
SMTP_PASSWORD=QQ邮箱生成的SMTP授权码
SMTP_FROM=同一个QQ邮箱
```

每位 HR 也可以在 **系统设置 → 邮件 → 我的发件邮箱** 保存个人配置。发信优先使用当前 HR 的个人配置，未设置时使用部署默认。个人配置错误不会切换到其他发件账号；清除个人配置后恢复部署默认。

个人配置存放于 `data/users/<用户ID>/smtp.runtime.env`。页面不回显授权码；保留当前服务器和账号时，密码留空可沿用已保存的个人授权码，首次配置必须填写。SMTP 的 `SENT` 表示服务器接受邮件，实际收件仍需确认。

</details>

### 3. 了解数据边界

- **本地数据**：数据库、上传文件、导出和运行配置默认位于 `data/`；迁移时保留该目录，包括个人邮箱配置。密钥保存在本机配置文件中，未提供额外的静态加密。
- **账号与权限**：正式及 local 模式由服务器管理者创建账号。每个账号只访问自己的候选人及关联流程，管理员也不能跨账号访问。全局模型和企微设置仅管理员可改，Offer 审批需要管理员或显式授权；公开链接只允许访问对应记录。
- **人工审批**：在线评估前对手机号和邮箱脱敏；薪资、职级与预计入职日期由 HR 填写，模型只辅助生成草稿和摘要。
- **月历与导出**：项目内月历无需外部日历服务，XLSX/CSV 导出也不代表已同步腾讯文档。

## 运行

```powershell
.\scripts\start.ps1
```

打开 [管理端](http://127.0.0.1:8000)，使用受控创建的账号登录。新库启动时只初始化结构，账号由管理员创建。

首次使用可按以下顺序操作。

1. 在 **岗位管理** 创建岗位，选择“为此岗位导入简历”。可上传[虚构样本](samples/resumes)或粘贴文字，扫描件需先自行提取文字。
2. 在 **数据采集** 解析简历，核对姓名、手机号、邮箱和查重结果，逐份确认入库。在候选人详情填写人工初筛依据和结论，或启用 AI 评估后复核。
3. 秋招初筛通过后，在 **测评与笔试** 发卷并登记结论。实习直接进入面试。生成时段后让候选人通过预约链接选时，再提交面试反馈。
4. 填写 **Offer** 条款并审批，选择邮件或转交链接。退回或修改条款会作废旧链接。候选人接受后，在 **入职跟进** 登记报到信息、完成准备事项，最后独立确认到岗。
5. 查看 **跟进中心、数据看板与审计日志**，按需导出 XLSX/CSV。

本机试用可选 **实习 → 人工初筛 → 线下面试 → 生成转交链接**，全程无需配置外部服务。使用默认地址时，请在同一台电脑的无痕窗口打开候选人链接。链接含个人信息，Offer 还含薪资，请只转交给本人。

接口说明见 [API 文档](http://127.0.0.1:8000/docs)，服务状态见 [健康检查](http://127.0.0.1:8000/health)。停止本项目服务可运行 `.\scripts\stop.ps1`。

<details>
<summary>可选 Docker 启动</summary>

仓库提供 Docker 配置；Docker 运行环境需单独验证。

```powershell
. .\scripts\initialize_env.ps1
docker compose up --build
```

访问 [管理端](http://127.0.0.1:8000)。Compose 从 `.env` 读取配置，并将 `./data` 挂载到容器 `/app/data`，保留数据库、上传、导出和运行配置。

</details>

## 项目结构

```text
app/
├── main.py                 # FastAPI 路由、页面与应用生命周期
├── config.py               # 模型、集成服务和个人邮箱配置
├── db.py                   # 数据库连接与会话
├── models.py               # 候选人、投递、面试、Offer 等数据模型
├── migrations.py           # 既有数据库升级
├── workbench.py            # 工作台汇总与候选人看板
├── interview_calendar.py   # 内部面试月历
├── ai/                     # 模型客户端、提示词与评估服务
├── adapters/               # 会议与企业微信通知适配
├── services/               # 采集、审批、排期、Offer、入职与导出
├── templates/              # Jinja2 管理端和候选人页面
└── static/                 # 原生 JavaScript、样式与图标
scripts/                    # 安装、启停、测试与备份恢复工具
tests/                      # Python 和 JavaScript 测试
samples/resumes/            # 可上传的虚构简历
demo/                       # 功能预览与操作录屏
```

在项目环境中运行 `python scripts/run_tests.py` 可执行 Python 和前端回归。样本工具 `python scripts/check_demo_samples.py` 默认只准备请求，传入 `--online-config` 指定测试模型配置后才会调用在线服务。

## 创建受控账号

在服务器本机执行以下命令，交互输入并确认至少 12 字符的密码，输入不回显：

```powershell
conda run --no-capture-output -n testin python -m app.accounts create first-admin --admin
```

此命令创建首个管理员。创建普通 HR 时省略 `--admin`。用户名忽略大小写判重。已有数据库会在建号前连同附件和运行配置一起备份，创建操作写入审计。

## 账号权限与数据交接

候选人、来源、岗位、投递、评估、考试、面试、Offer、入职、通知、导出和审计按登录账号隔离，查重限定在本账号内。定时跟进逐个账号处理。

在服务器本机维护账号及权限：

```powershell
python -m app.accounts create hr-one
python -m app.accounts update hr-one --approve-offers yes
python -m app.accounts update hr-one --active no
python -m app.accounts update demo-admin --admin yes --approve-offers yes
```

升级会先备份旧数据库、附件与配置；没有可靠归属的历史数据保留且不对任何账号开放。停止服务并核实账号后，执行 `python -m app.accounts assign-legacy demo-admin` 分配全部无归属资料。账号间完整交接使用 `python -m app.accounts transfer 来源账号 接收账号`；唯一约束冲突会整体回滚，不自动合并跨账号候选人。归属迁移不自动授予权限。

停用账号会立即阻止其管理端会话和候选人公开链接。普通 HR 只能处理自己的业务，审批授权也不增加跨账号读取权限。

升级会在备份后一次性清除所有旧账号的独立 Offer 审批权，包括过去单独授予的权限，并为每个被撤销授权的账号记录审计。现任管理员凭角色可以审批，降级后这项权限立即失效。升级后可用 `python -m app.accounts update 用户名 --approve-offers yes` 重新单独授权，这项授权在重启或角色降级后仍有效。

每次交接或历史分配后，接收人首次重试失败邮件前须在通知中心填写重发原因并确认当前邮箱。交回原账号且邮箱相同时也须确认。较早的记录可点“更早的通知”查找。确认只记录授权，实际发送仍在原业务页面完成。重试链接会切换到全部招聘类型，测评会打开原投递和试卷。每次发送保留当时的发件身份、交接记录和重试关联。更换发件身份后须重新确认，送达未知的邮件仍须先人工核实。

试用库若在旧版发生过多次交接，升级会先备份，再用每次发送所引用的授权还原被覆盖的交接编号。能确认旧编号来自后一次交接、但找不到当次发送授权时，只保留当前归属，历史编号留空。

旧版本已分配但缺少确认入口的失败邮件，由本机维护者核实通知 ID 后执行 `python -m app.accounts assign-legacy demo-admin --confirm-assigned-mail 123`（将 `123` 替换为实际 ID，可重复该参数指定多条）。带此参数时仅补录指定邮件，其他无归属资料保持原状。补录只接受目标账号下尚无交接标记的明确失败邮件，保留原发送身份并记录所选 ID 和分配审计；之后仍需在通知中心确认当前邮箱，再回原业务页面重试。

## 会话密钥配置

正式部署设 `APP_ENV=production`，由反向代理提供 HTTPS，`APP_PUBLIC_BASE_URL` 填对外的 HTTPS 地址。本机 HTTP 使用 `APP_ENV=local`。升级后需重新登录。退出只撤销当前设备的登录，改密、停用或在服务器执行 `python -m app.accounts logout-all 用户名` 会撤销该账号全部登录。

安装和启动脚本只在 `.env` 不存在时生成随机会话密钥，不覆盖已有配置。正式及 `local` 模式必须设置至少 32 字符的随机 `APP_SECRET_KEY`；缺失、空值、过短值和公开示例密钥会拒绝启动。

已有安装必须自行替换弱密钥并重启所有应用进程。密钥固定保存在部署环境或 `.env`；轮换后旧登录会话与预约签名失效，需要重新登录或签发预约链接。

## 旧账号与配置升级

旧配置使用 `APP_ENV=demo` 时，请先设置随机会话密钥，再切换到 `production` 或 `local`。原先选择模拟模型或会议的部署需显式启用对应服务。历史模拟通知和会议继续按原状态展示。

旧安装的 `demo-admin` 如果仍使用公开演示密码，正式启动会停用它。停止服务后，执行 `conda run --no-capture-output -n testin python -m app.accounts reset-password demo-admin`，交互设置至少 12 字符的新密码后恢复使用。修改前自动备份数据库、附件和运行配置；重置密码立即使该账号旧登录会话失效。历史候选人不会被删除或重新播种。
