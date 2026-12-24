<div align="center">

<h1>Super-Recruitment</h1>

<p>面向 HR 的招聘工作台，支持 AI 辅助初筛，跟进面试、Offer 与入职。</p>

<p>
  <img src="https://img.shields.io/badge/Python-3.11-3776AB?logo=python&amp;logoColor=white" alt="Python 3.11">
  <img src="https://img.shields.io/badge/Web-FastAPI-009688?logo=fastapi&amp;logoColor=white" alt="FastAPI">
  <img src="https://img.shields.io/badge/AI-OpenAI%20compatible-E7B679" alt="OpenAI 兼容接口">
  <img src="https://img.shields.io/badge/Storage-SQLite-617F91?logo=sqlite&amp;logoColor=white" alt="SQLite">
</p>

<p><a href="#预览">预览</a> · <a href="#功能特性">功能特性</a> · <a href="#快速开始">快速开始</a> · <a href="#按需连接服务">按需连接服务</a> · <a href="#项目结构">项目结构</a></p>

</div>

**本机试用无需配置外部服务。** 用[示例简历](samples/resumes/backend_intern_chen_bozhou.txt)即可体验从创建实习岗位到确认入职的全过程。

## 预览

<p align="center">
  <img src="demo/super-recruitment-preview.gif" alt="简历采集、AI 评估、面试排期、Offer 和入职跟进流程示意" width="960">
</p>

从陈泊舟应聘实习岗位到入职，分五段演示。候选人信息和 AI 评分均为测试数据。

<details>
<summary>1. 工作台与岗位 · 筛选投递，新建岗位</summary>

![在工作台筛选投递，填写岗位职责并创建实习岗位](demo/01_登录与工作台.webp)

</details>

<details>
<summary>2. 简历导入与解析 · 批量上传，核对查重结果</summary>

![批量导入简历，核对解析结果和重复记录，确认入库](demo/02_数据采集与解析.webp)

</details>

<details>
<summary>3. 初筛与 AI 评估 · 查看依据，人工复核</summary>

![查看简历与岗位的匹配依据，人工决定是否进入面试](demo/03_AI评估与排期.webp)

</details>

<details>
<summary>4. 面试与反馈 · 预约时段，登记面试结论</summary>

![安排线下面试，候选人选择时段，HR 登记反馈](demo/04_面试反馈与Offer.webp)

</details>

<details>
<summary>5. Offer 与入职 · 审批、答复与到岗确认</summary>

![审批 Offer，候选人接受后完成入职准备并确认到岗](demo/05_入职跟进与审计.webp)

</details>

## 功能特性

- **岗位管理** — 维护岗位要求和负责人，修改要求后提示重新评估。
- **简历解析** — 批量上传 TXT、Markdown、文字版 PDF 或 DOCX，也可粘贴文本，按姓名和手机号查重。
- **AI 辅助初筛** — 对照岗位要求列出评分依据和待核实项，由 HR 决定是否通过。
- **投递管理** — 同一人可投多个岗位，进度独立。秋招有测评和笔试，实习初筛通过后直接面试。
- **面试预约** — 候选人在线选时，HR 可改期、取消和记录多轮反馈。
- **Offer 与入职** — 审批后通过邮件或链接发放，候选人接受后自动生成入职事项。
- **招聘看板** — 按阶段查看候选人，通过面试月历和招聘漏斗跟进进度。
- **提醒与导出** — 跟踪超时任务，向企业微信群发送提醒，支持导出 XLSX 和 CSV。

## 快速开始

在 Windows PowerShell 中使用 Conda 安装。脚本会创建或复用 `testin` 环境，首次生成 `.env` 时自动写入随机会话密钥。

```powershell
git clone https://github.com/IT-coder-Yy/Super-Recruitment.git
cd Super-Recruitment
.\scripts\setup.ps1

# 仅首次安装需要创建管理员，按提示设置至少 12 个字符的密码
conda run --no-capture-output -n testin python -m app.accounts create first-admin --admin
.\scripts\start.ps1
```

启动后可查看[运行状态](http://127.0.0.1:8000/health)。用 `first-admin` 登录[本机工作台](http://127.0.0.1:8000)后即可打开 [API 文档](http://127.0.0.1:8000/docs)。停止服务可运行 `.\scripts\stop.ps1`。

<details>
<summary>其他安装方式 · Python 虚拟环境或 Docker</summary>

在项目根目录打开 PowerShell，选择一种方式。已有账号可跳过创建管理员的命令。

**Python 3.11 虚拟环境**

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
. .\scripts\initialize_env.ps1
.\.venv\Scripts\python.exe -m app.accounts create first-admin --admin
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

**Docker Compose**

```powershell
. .\scripts\initialize_env.ps1
docker compose build
docker compose run --rm app python -m app.accounts create first-admin --admin
docker compose up
```

</details>

<details>
<summary>管理员须知 · 账号权限、数据备份与旧版升级</summary>

- **创建账号** — 系统不开放自由注册。为 HR 建号时，将上方命令的 `first-admin` 换成新用户名，并去掉 `--admin`。
- **账号权限** — 招聘资料默认按账号隔离。审批 Offer 需管理员身份或单独授权（`python -m app.accounts update 主管账号 --approve-offers yes`）。账号交接命令见 `python -m app.accounts --help`。
- **指定审批人** — 在服务器运行 `python -m app.accounts update 经办人账号 --offer-approver 主管账号`。该经办人提交的完整条款仅由指定主管审批，仍由经办人发放。运行 `python -m app.accounts update 经办人账号 --clear-offer-approver` 可解除指定。
- **备份与恢复** — 升级或迁移前先停服，备份 `.env` 和整个 `data/` 目录。旧备份可能包含后来清除的简历，恢复后请先核对并清除这些资料，再开放访问。
- **旧版升级** — 将 `APP_ENV=demo` 改为 `local` 或 `production`，并替换示例密钥。若 `demo-admin` 因使用公开密码被停用，停服后在项目环境中运行 `python -m app.accounts reset-password demo-admin`。升级后核对审批权限和历史资料归属。

</details>

### 体验实习招聘流程

1. 在 **岗位管理** 创建实习岗位，点击 **为此岗位导入简历**，上传[示例简历](samples/resumes/backend_intern_chen_bozhou.txt)。
2. 解析并确认入库，完成人工初筛，选择线下面试，填写面试官和地点后生成时段。
3. 用本机无痕窗口打开预约链接并选时。回到工作台登记面试反馈，审批 Offer 并生成转交链接。
4. 在无痕窗口接受 Offer，回到 **入职跟进** 登记报到信息、完成准备事项并确认到岗。

实际使用时，预约和 Offer 链接仅发给候选人本人。

## 按需连接服务

参照 [.env.example](.env.example) 填写 `.env`。在 **系统设置** 中，管理员可修改模型和企业微信配置，HR 可设置个人发件邮箱。

| 服务 | 配置项 | 配置说明 |
| --- | --- | --- |
| **AI 模型** | `LLM_PROVIDER`、`LLM_BASE_URL`<br>`LLM_MODEL`、`LLM_API_KEY` | 选择 `openai_compatible`，填写接口地址、模型名和密钥。 |
| **腾讯会议** | `MEETING_PROVIDER`<br>`TENCENT_MEETING_TOKEN` | 设为 `tencent_mcp` 并填写个人 Token，重启后生效。 |
| **邮件（SMTP）** | `SMTP_HOST`、`SMTP_PORT`<br>`SMTP_USERNAME`、`SMTP_PASSWORD`<br>`SMTP_FROM`、`SMTP_SSL` | 优先用个人邮箱发送邀请和 Offer，未设置则用默认邮箱。 |
| **企业微信** | `WECOM_WEBHOOK_URL` | 填写群机器人 Webhook，向内部群发送跟进提醒。 |
| **公开地址** | `APP_PUBLIC_BASE_URL` | 默认仅限本机。跨设备使用时填候选人可访问的 HTTPS 地址。 |
| **存储与会话** | `DATABASE_URL`、`APP_SECRET_KEY` | 默认使用 SQLite。会话密钥至少 32 个字符，需随机生成。 |

生产部署请设置 `APP_ENV=production`。默认启动脚本只监听本机，可由同机反向代理提供内网 HTTPS 管理入口。候选人入口使用 `APP_PUBLIC_BASE_URL` 指定的 HTTPS 域名，只需转发 `/schedule/`、`/offer/` 和 `/static/`。更换公开地址时，同步修改 `data/runtime.env` 并重启。上线前用另一台内网设备登录后台，再从候选人使用的网络打开测试预约和答复链接。

已发邮件中的访问地址有误时，先在 Offer 详情选择 **撤销链接并退回草稿**。修正配置后重新提交审批并发放。链接已过期时选择 **创建新版并重新审批**，原件保留，旧链接不再展示条款。

## 项目结构

```text
app/
├── main.py                 # FastAPI 路由与应用入口
├── config.py               # 模型、邮件与服务配置
├── accounts.py             # 账号、授权与数据交接
├── db.py                   # 数据库连接与会话
├── models.py               # 招聘数据模型
├── migrations.py           # 数据库升级与备份
├── workbench.py            # 工作台与候选人看板
├── interview_calendar.py   # 面试月历
├── api/                    # 岗位管理接口
├── ai/                     # 模型客户端与评估逻辑
├── adapters/               # 会议与企业微信适配
├── services/               # 简历、面试、Offer 与入职流程
├── templates/              # 管理端与候选人页面
└── static/                 # JavaScript、样式与图标
skills/                     # 岗位匹配评估规则
scripts/                    # 安装、启停、测试与恢复工具
tests/                      # Python 和 JavaScript 测试
data/                       # 本地数据库、附件与运行配置
samples/resumes/            # 虚构简历
demo/                       # 功能预览与操作录屏
```
