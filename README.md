# Video-Publishing

内部**视频发布工作台**：网页提交素材 → 自动发布到抖音 / 视频号 / 快手 / 小红书 / B站 → 回执留痕，无审核环节。

本项目基于 [dreammis/social-auto-upload](https://github.com/dreammis/social-auto-upload)（MIT）开发：平台操作全部复用其 `sau` CLI，工作台只负责「提交—调度—留痕」，因此上游升级平台适配时，这里基本无需改动。

---

## 功能特性

- **一站式提交**：一个网页上传视频，勾选平台，分别为每个平台填写标题/描述/标签，一键进入发布队列。
- **按平台并发**：同一平台的登录态是同一份 cookie，无法并行，执行器按平台加锁（同平台串行、不同平台并行），总耗时≈最慢平台。
- **账号状态可视化**：自动识别登录态（文件、关键 cookie、上次在线校验）并分档提示；后台默认每 24 小时无头在线校验一次，发布时自动让路。
- **网页扫码登录**：五个平台都在弹层里直接出二维码扫码，无需登服务器敲命令（B站走 TV 端扫码接口，扫码后自动落盘成 `biliup` 账号文件）。
- **短信验证码回填**：抖音触发短信验证时，任务详情页弹出输入框，几秒内填入即继续；超时（默认 240s）自动中断并标失败，不空转。
- **登录鉴权与留痕**：密码 PBKDF2 存储 + 会话鉴权，两种角色（submitter / admin），操作写入审计日志，登录失败防爆破。
- **发布前统一转码**：Chromium 不带 HEVC/H.265 解码器，发布前自动把不兼容或过大的视频转成 H.264，避免「上传失败」。
- **便携单机模式**：可打包成解压即用、免登录、只监听 `127.0.0.1` 的本地版本。

## 支持平台

| 平台 | CLI | 网页扫码登录 | 封面参数 | 主要限制 |
|---|---|:---:|---|---|
| 抖音 | `sau douyin` | ✅ | `--thumbnail-portrait`（3:4） | 标题建议 ≤55 字 |
| 视频号 | `sau tencent` | ✅ | `--thumbnail-portrait`（3:4） | 可选短标题 / 原创分类 / 草稿 |
| 快手 | `sau kuaishou` | ✅ | `--thumbnail` | 标题建议 ≤30 字 |
| 小红书 | `sau xiaohongshu` | ✅ | `--thumbnail` | 标题建议 ≤20 字 |
| B站 | `sau bilibili` | ✅ | `--thumbnail`（建议 16:10） | **必填 `--tid` 分区**；标题 ≤80 字 |
| 今日头条 | `sau toutiao` | ✅ | `--thumbnail`（建议 16:9） | 标题 2–30 字；横版视频头条/西瓜双端可见，竖版归「小视频」 |
| 微博 | `sau weibo` | ✅ | `--thumbnail`（建议 16:9，<5MB） | 标题 ≤30 字；视频播放需认证账号的视频权限 |
| 百家号 | `sau baijiahao` | ✅ | `--thumbnail`（建议 16:9） | 标题 8–30 字；百度风控较敏感，建议低频发布 |

> 视频号对应 `sau tencent`，不是 `sau wechat`（后者是公众号图文）。
> 今日头条与西瓜视频是同一套账号、同一份内容池，所以只做一个 `toutiao` 平台；
> 发布页的「同步到抖音」会被强制关闭，避免和本工作台的抖音任务重复发布。

## 目录结构

```
.
├── sau_cli.py            # 上游统一 CLI 入口（sau）
├── sau_commands/         # 各平台 CLI 命令
├── uploader/             # 上游各平台发布实现
├── internal_console/     # 本项目新增：内部发布工作台
│   ├── app.py            #   FastAPI 路由：登录 / 提交 / 记录 / 账号
│   ├── publisher.py      #   发布执行器：按平台并发调用 sau CLI
│   ├── account_state.py  #   登录态识别与在线校验调度
│   ├── media.py          #   发布前转码为 H.264
│   ├── db.py / auth.py   #   SQLite 存储 / 密码与会话
│   ├── run.py            #   uvicorn 启动入口
│   └── static/index.html #   前端单页
├── cookies/              # 各平台登录态（账号凭证，不入库）
└── internal_console/data/  # 数据库 + 上传素材（不入库）
```

## 快速开始

环境要求：**Python 3.11–3.12**、[uv](https://docs.astral.sh/uv/)。

```powershell
git clone https://github.com/abc123238/Video-Publishing.git
cd Video-Publishing
uv sync
.\.venv\Scripts\Activate.ps1            # Windows；Git Bash 用 source .venv/Scripts/activate
python -m internal_console.run          # 只允许本机访问，端口 8770
```

浏览器打开 <http://127.0.0.1:8770>。

- 首次启动会在 `internal_console/data/server.log` 里打印 admin 的随机初始密码；
- 错过可重置：`python -m internal_console.manage passwd admin "你的新密码"`
- 让内网同事访问：`python -m internal_console.run 0.0.0.0 8770`（并放行防火墙 8770）。

接着在「账号」页登记并扫码登录各平台账号，即可在「提交素材」页上传视频发布。
完整的使用、账号接入、登录态识别、验证码、运维与部署细节见 **[internal_console/README.md](internal_console/README.md)**。

## 相对上游的改进

在复用上游发布能力的基础上，本仓库做了以下改进：

**登录**
- **网页扫码登录（5 个平台）**：抖音 / 视频号 / 快手 / 小红书的 `setup` 增加了二维码与状态回调，可在网页弹层里直接出码；**B站复刻 biliup 的 TV 端扫码接口**（`bili_login.py`）绕开其终端 `isatty` 限制——五个平台都无需在服务器上敲命令即可扫码登录。
- **登录态自动识别 + 后台在线校验**：打开页面即按「文件 / 关键 cookie / 上次校验」分档判断；后台默认每 24h 无头在线校验，发布任务到来时自动让路。

**发布稳定性**
- **抖音 CSP 放行**：抖音 CSP 不含 `blob:`，上传依赖的 blob Worker 被浏览器拦截，导致卡约 50 秒后报「上传失败，重新上传」。用 CDP `Page.setBypassCSP` 放行（视频与图文上传），实测上传 1 秒完成。
- **快手上传按钮自愈**：页面卡在「加载中」时按「等待 → 刷新 → 再等」自动恢复；验证码超时等明确错误向上抛出，不被重试吞掉。
- **超时杀整棵进程树**：`taskkill /F /T` 连 Chromium 孙进程一起结束，避免残留。
- **瞬时故障自动重试一次**：仅对网络 / CSP 类瞬时错误重试；鉴权失效、验证码、超时一律不重试，避免重复发帖。
- **发布前统一转码 H.264**：Chromium 无 HEVC 解码器、超大文件易传失败，发布前探测并在必要时重编码。
- **自主声明默认不声明**：仅在显式传入时选择声明类型。

**网络与依赖**
- **浏览器直连**：启动加 `--no-proxy-server`，规避系统代理 / VPN 造成的连接类报错。
- **B站 biliup 下载镜像回退**：直连失败自动切换 gh-proxy / ghfast / ghproxy，并用流式校验防止镜像错误页或截断文件冒充；可用 `SAU_BILIUP_MIRROR` 指定自有加速前缀。
- **可跳过冗余校验**：工作台已校验登录态时，置 `SAU_SKIP_COOKIE_CHECK=1` 可跳过上游额外的浏览器校验。

**工作台**
- 网页提交 / 调度 / 留痕、按平台并发（同平台串行共享登录态）、短信验证码网页回填 + 看门狗超时中断、鉴权与角色、审计日志、便携单机包。

## 安全与使用边界

- **仅限本机**：个人单机版固定只监听 `127.0.0.1`，**无登录**、也无 HTTPS；具备发布能力的服务绝不要对外网或局域网暴露。
- **登录态即凭证**：`cookies/` 与 `internal_console/data/` 含账号登录态与业务数据，已被 `.gitignore` 排除，**切勿提交或外传**；离职交接按需删除并重新登录。
- **仅用于自有账号、自有内容**：不做批量养号、代理轮换、指纹伪装，不做多平台同文案同时群发。
- 五个平台都是**浏览器自动化**（B站走 `biliup`），平台改版或风控升级时可能失效，需要人工跟进修复；验证码、滑块、二次确认属常态，有头模式 + 人工兜底更稳。

## 部署

- **开机自启**：Windows「启动」文件夹放置 `service.vbs`，经 `service.pyw` 无窗口守护、退出 5 秒内自动拉起。
- **仅本机使用**：个人单机版没有登录，服务固定绑定 `127.0.0.1`；多人请各自跑一份便携包。
- **单机便携包**：`python internal_console/deploy/build_portable.py` 产出解压即用的包（内置 Python / 依赖 / Chromium / biliup）。
- 换机器部署、依赖体检与体积清单见 [internal_console/deploy/部署手册.md](internal_console/deploy/部署手册.md)。

## 致谢与许可

本项目基于 [dreammis/social-auto-upload](https://github.com/dreammis/social-auto-upload) 开发，沿用其 [MIT License](LICENSE)（Copyright © 2023 dreammis）。
