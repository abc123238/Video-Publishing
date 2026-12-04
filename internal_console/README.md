# 内部视频发布工作台

个人使用（也可内网共享）的轻量工作台：**提交素材 → 自动发布到抖音 / 视频号 / 快手 / 小红书 / B站 → 回执留痕**，无审核环节。

它本身不含任何平台操作逻辑，发布动作全部交给仓库里的 `sau` CLI 执行。
上游（social-auto-upload）升级平台适配时，这里基本不用改。

```
internal_console/
├── app.py          FastAPI 路由：登录、提交、发布记录、重试、账号
├── publisher.py    发布执行器：按平台并发调用 sau CLI，捕获结果
├── db.py           SQLite 存储
├── auth.py         密码与会话
├── manage.py       人员管理命令行
├── run.py              服务启动入口（uvicorn）
├── service.pyw         后台守护：无窗口启动、进程退出自动拉起
├── service.vbs         登录自启用（副本已放进 Windows「启动」文件夹）
├── 停止工作台.bat      需要停服务时双击
├── start_console.bat   排查用：前台运行、日志直接显示在窗口
├── static/index.html   前端单页
└── data/               数据库、上传的音视频（不要提交到 Git）
```

---

## 一、启动

**日常只需要一个链接**：浏览器打开或收藏

> <http://127.0.0.1:8770>

登录 Windows 后服务会自动在后台跑起来：Windows「启动」文件夹里的 `视频发布工作台.vbs`
→ `service.pyw` → uvicorn，全程无窗口、无托盘图标，也不需要点任何脚本。

- 服务进程意外退出时，`service.pyw` 会在 5 秒内自动重新拉起；
- 日志在 `internal_console\data\server.log`；
- 要停服务：双击 `internal_console\停止工作台.bat`（或在任务管理器结束 `pythonw.exe`）；
- 开机后链接打不开时排查：双击 `internal_console\start_console.bat`，报错直接打在窗口里。

命令行方式（等价，排查问题时用）：

```bash
# Git Bash，仓库根目录
source .venv/Scripts/activate
python -m internal_console.run                 # 只允许本机访问，端口 8770
python -m internal_console.run 0.0.0.0 8770    # 允许内网同事访问
```

> 首次启动会在 `data\server.log` 里打印 admin 的随机初始密码。
> 如果错过了，用下面的命令重置。

### 改密码

```bash
python -m internal_console.manage passwd admin "你的新密码"
```

密码至少 8 位。重置后该用户已有的登录会话会立即失效。

### 加人

个人使用保留两种角色（日常直接用 admin 登录即可）：

| 角色 | 能做什么 |
|---|---|
| `submitter` 使用人 | 提交、查看记录、重试、扫码登录平台账号 |
| `admin` 管理员 | 全部权限 + 管理平台账号 + 发布设置 + 操作日志 |

```bash
python -m internal_console.manage adduser zhangsan 张三 submitter "Init@12345"
python -m internal_console.manage list
```

---

## 二、接入平台账号

**第 1 步**：登记账号。网页「账号」页可以加，也可以用命令行：

```bash
# 平台 别名 显示名 [负责人] [备注]
python -m internal_console.manage addaccount douyin company_main "公司官方抖音" "市场部-张三"
python -m internal_console.manage addaccount tencent company_channels "公司视频号" "市场部-李四"
python -m internal_console.manage addaccount kuaishou company_ks "公司快手" "市场部-王五"
python -m internal_console.manage addaccount xiaohongshu company_xhs "公司小红书" "市场部-赵六"
python -m internal_console.manage addaccount bilibili company_bili "公司B站" "市场部-孙七"

# 查看已登记的账号
python -m internal_console.manage accounts
```

目前支持 5 个平台，各平台参数并不一致，工作台已按平台分别处理：

| 平台 | CLI | 封面参数 | 特有必填 / 限制 | 网页扫码登录 |
|---|---|---|---|---|
| 抖音 | `sau douyin` | `--thumbnail-portrait`（3:4） | 标题建议 ≤55 字 | 支持 |
| 视频号 | `sau tencent` | `--thumbnail-portrait`（3:4） | 可选短标题、原创分类、草稿模式 | 支持 |
| 快手 | `sau kuaishou` | `--thumbnail` | 标题建议 ≤30 字 | 支持 |
| 小红书 | `sau xiaohongshu` | `--thumbnail` | 标题建议 ≤20 字 | 支持 |
| B站 | `sau bilibili` | `--thumbnail`（建议 16:10） | **必填 `--tid` 分区**；标题 ≤80 字 | **不支持，需终端** |

> 注意：**视频号对应 `sau tencent`**，不是 `sau wechat`（后者是微信公众号图文）。

**第 2 步**：在网页「账号」页点 **「扫码登录」**，二维码会直接显示在弹层里，
用对应平台的手机 App 扫码即可，**不需要在服务器上敲任何命令**。
抖音、视频号、快手、小红书都走这条路。

默认**带窗口**（headed）：扫码后手机上点确认，页面需要真实跳转才会写入登录态，
无头模式下抖音经常"扫了但状态没保存"。窗口只是用来完成跳转，登录成功后会自动关闭。

如果长时间拿不到二维码（页面改版导致定位失败），弹层会提示重试；
实在不行就在这台机器的桌面上手动操作窗口里的登录流程。

**B站是唯一例外**：它走 biliup 交互式登录，终端里直接打印二维码，拿不到网页能用的二维码图片。
所以账号页对 B站显示的是 **「如何登录」**，点开是需要在**本机终端**执行的一次性命令。

注意 `sau` 只装在项目的 `.venv` 里，**没有加到系统 PATH**，所以在任意目录直接敲 `sau` 会报
「无法将"sau"项识别为 cmdlet」。用下面这种带路径的写法（PowerShell 里运行当前目录的程序要加 `.\`）：

```powershell
cd C:\social-auto-upload
.\.venv\Scripts\sau.exe bilibili login --account company_bili
```

或者不切目录，直接全路径调用：

```powershell
& "C:\social-auto-upload\.venv\Scripts\sau.exe" bilibili login --account company_bili
```

终端二维码显示不完整时，仓库根目录会生成 `qrcode.png`，直接打开这张图扫码。
成功后终端会打印 `Bilibili login flow completed: ...\cookies\bilibili_company_bili.json`，
回网页刷新即可看到状态变绿。

第一次执行这条命令会先下载 biliup 主程序（约 48MB），网络相关报错见「运维 → B站首次登录时下载 biliup 失败」。

其他平台需要命令行时仍然可用（适合排查问题）：

```powershell
.\.venv\Scripts\sau.exe douyin login --account company_main --headed
.\.venv\Scripts\sau.exe tencent login --account company_channels --headed
.\.venv\Scripts\sau.exe kuaishou login --account company_ks --headed
.\.venv\Scripts\sau.exe xiaohongshu login --account company_xhs --headed
```

**第 3 步**：回网页看状态。登录态是**自动识别的**，不用先点按钮（见下）。
识别结果不确定时无需手动操作，后台会按设定间隔自动在线校验。

登录态保存在仓库的 `cookies/` 目录，文件名形如 `douyin_company_main.json`。
这是账号凭证，**不要外传、不要提交 Git**，离职交接时按需删除并重新登录。

### 登录态是自动识别的（5 个平台都支持）

页面一打开就会识别，不启动浏览器、不联网，所以很快。判断依据三件事：

1. `cookies/<平台>_<别名>.json` 在不在、多大、什么时候更新的；
2. 文件里有没有该平台「登录后才会出现」的关键 cookie
   （抖音 `sessionid`、B站 `SESSDATA`、小红书 `web_session`、快手 `api_st`、视频号 `sessionid/wxuin`）；
3. 数据库里上一次在线校验（`sau <平台> check`）的结论。

结果分 6 档，页面用颜色区分，并给出"下一步该做什么"：

| 状态 | 含义 | 页面提示的下一步 |
|---|---|---|
| 已登录 | 上次校验通过 | 可直接发布 |
| 已登录·待校验 | 有登录文件，但没在线校验过 | 可先发；后台会定期自动在线校验 |
| 待确认 | 有 cookie 但没匹配到关键项（平台可能改名） | 不阻断提交；后台自动在线校验会确认 |
| 可能已过期 | 登录文件超过 7 天没更新 | 建议先校验再发 |
| 已失效 | 上次校验明确失败 | 重新扫码（B站去终端执行命令） |
| 未登录 / 登录态不完整 | 没有文件，或文件无法解析 | 提交会被**当场拦下**，提示去哪登录 |

页面上的提示位置：

- **账号页顶部**：5 个平台的总览小卡（可用数量 + 首个待处理账号），点一下跳到对应平台卡片；
- **账号页每行**：状态标签 + 一句判断依据（文件更新时间、上次校验时间）+ 扫码登录按钮（B站为「如何登录」）；
- **导航「账号」上的红色数字**：还有几个账号没登录好；
- **提交素材页**：每个平台标题旁有状态标签，选中账号后下方出现彩色提示条，未登录的直接给「去账号页处理」链接；
- **发布详情页**：失败原因与登录有关时，报错下方直接给该账号的登录提示和跳转。

> 识别只做判断、不发起任何请求，所以它可能"保守"：显示可能已过期但其实还能用。
> 真正的结论以后台自动在线校验为准。

### 后台自动检查

页面上的判断不发起请求，真正的在线校验由工作台**后台自动跑**：
默认每 24 小时对 5 个平台已启用的账号轮流做一次无头 `check`（不弹窗），结果写回账号表
并记入审计日志，账号页下次刷新就会显示最新状态。

- 有发布任务时**自动让路**，先发布、后检查，不会抢浏览器锁；
- 间隔和开关在「账号 → 发布设置」里改（1–168 小时），改完立即生效；
- 检查走无头浏览器，不会打扰你；无头下万一误判，可在本机终端执行 `sau <平台> check --account <别名>` 复核。

---

## 三、日常流程

1. 在「提交素材」页上传视频，勾选平台，**每个平台分别填标题/描述/标签**；
2. 点「提交并发布」后直接进队列，这台机器按平台并发执行发布（同平台串行、不同平台并行，无审核环节）；
3. 在「发布记录」里看每个平台的结果、执行输出和实际命令；
4. 失败的可以点「重试失败项」，不会重发已成功的平台。

### 为什么是「按平台并发」

同一平台的登录态是共享的同一份 cookie，不能同时开两个浏览器上下文，否则会互相踩踏导致登录态失效。
执行器因此按**平台**加锁：同一平台串行（该平台的登录态检查、扫码登录、发布共用一把锁），
不同平台之间并行。结果是一条任务勾选 5 个平台时，总耗时约等于最慢的那个平台，而不是 5 个相加。

### 关于「已完成」

状态「已完成」的含义是 **sau CLI 返回成功**，不等于平台侧 100% 发布成功。
上线初期建议发布后到平台后台抽查一次，确认没有重复或遗漏。

### 短信验证码（抖音首次发布会遇到）

抖音在首次发布、换设备或触发风控时会弹「短信验证码」，此时：

1. 脚本会自己点「获取验证码」，账号绑定的手机会收到 6 位数字；
2. **任务详情页会跳出黄色输入框**，把验证码填进去点「提交验证码」，几秒后继续发布；
3. 超过 `设置` 里的等待秒数（默认 240 秒）没输入，执行器会**主动中断**并把任务标为失败，
   不会一直空转——这一点和上游行为不同，是有意加的。

底层实现：上游约定把验证码写进仓库根目录的 `verify_code.txt`，脚本读到后填入并删除该文件。
工作台只是把这个文件做成了页面入口，没有改上游代码。

同理，如果弹出来的是滑块、点选、人脸等无法用文字解决的验证，直接在弹出的浏览器窗口里手动完成即可
（见下方「发布设置」）。

### 发布设置（账号页底部，仅管理员）

| 设置 | 说明 |
|---|---|
| 发布时显示浏览器窗口 | **默认开启**。关闭后为无头模式，遇到验证码无人可操作；实测无头也更容易被平台要求二次验证 |
| 等待验证码的最长秒数 | 默认 240 秒，可调 30–1800 |

发现任务卡在某个页面、报错又看不出原因时，最有效的做法就是保持有头模式，
盯一眼那个浏览器窗口停在哪个页面。

---

## 四、运维

| 事项 | 做法 |
|---|---|
| 登录态过期 | 后台默认每 24 小时自动校验一次（可在「发布设置」调间隔或关闭）；失效了重新执行上面的扫码命令 |
| 服务中断 | 直接重启即可，启动时会把上次「运行中」的任务标记为失败，不会卡死 |
| 数据备份 | 备份整个 `internal_console/data/` 目录（数据库 + 上传素材） |
| 开机自启 | 已配置好：Windows「启动」文件夹里的 `视频发布工作台.vbs`（无窗口，源文件 `service.vbs`）。换机器或换路径要重做这个 vbs |
| 日志 | 看最小化的「视频发布工作台（服务）」窗口；排查用 `start_console.bat`；业务留痕在「审计日志」页 |
| 磁盘占用 | `data/uploads/` 会累积视频，建议按月清理已完成任务的素材 |

### 多台电脑 / 换机器部署

**公司内部多人用，不必给每人装**：设一次用户环境变量 `setx SAU_HOST 0.0.0.0`，
再让服务重启（双击 `停止工作台.bat` 后重新登录，或直接重启电脑），
同事浏览器访问 `http://<本机内网IP>:8770` 即可提交发布任务，发布统一在这一台机器执行。

换一台新机器独立部署、或要做真正的安装程序（Inno Setup / NSIS），看
**[`deploy/部署手册.md`](deploy/部署手册.md)**：含依赖清单、体积、逐步操作、安装包要求与硬限制。

先跑一次体检，会列出还差什么：

```bash
.venv\Scripts\python.exe -X utf8 internal_console\deploy\prepare.py
```

### 个人单机版（便携包：解压即用、免登录）

想让每个人在自己电脑上各跑一份、各扫各的码、各发各的视频，用便携包自建：

```powershell
.venv\Scripts\python.exe -X utf8 internal_console\deploy\build_portable.py
```

产出 `dist\视频发布工作台\` 和 `视频发布工作台.zip`（内置 Python / 依赖 / Chromium / biliup）。
对方解压后双击「启动工作台.vbs」即可：免登录、右上角显示「本机模式」，数据与登录态都在各自包内。

安全前提：便携包以 `SAU_SOLO=1` 免密运行，**只监听 127.0.0.1**；`run.py` 会在检测到
免密却监听非回环地址时拒绝启动。**绝不要把免密实例对外暴露**。构建与分发细节见
`deploy/部署手册.md` 的方案 D。

### B站首次登录时下载 biliup 失败

B站走 `biliup` 命令行工具，仓库**不带**这个二进制，第一次用到时会去 GitHub 下载约 48MB 的
release 包，存放在 `%USERPROFILE%\.social-auto-upload\tools\biliup\windows-x86_64\biliup.exe`。

国内网络下直连会报这类错（TLS 握手中断，不是账号问题）：

```
HTTPSConnectionPool(host='api.github.com', port=443): Max retries exceeded ...
SSLError(SSLEOFError(8, '[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol'))
```

现在的下载逻辑已经内置镜像回退（先直连，再 `gh-proxy.com` / `ghfast.top` / `ghproxy.net`），
一般重跑一次就过。如果仍然失败，手动放一个可执行文件即可绕开下载：

```powershell
# 1. 用加速地址下载（ghfast.top 实测 ~1MB/s）
curl -L -o biliup.zip "https://ghfast.top/https://github.com/biliup/biliup/releases/download/v1.3.6/biliupR-v1.3.6-x86_64-windows.zip"

# 2. 解压后把 biliup.exe 放到这个路径（目录不存在就新建）
#    %USERPROFILE%\.social-auto-upload\tools\biliup\windows-x86_64\biliup.exe
#    同目录建一个 version.txt，内容写 v1.3.6

# 3. 验证
.\.venv\Scripts\sau.exe bilibili check --account company_bili
```

离线机器也可以用环境变量直接指定二进制位置，跳过所有下载：

```powershell
$env:SAU_BILIUP_BINARY = "D:\tools\biliup.exe"
```

自定义加速前缀用 `SAU_BILIUP_MIRROR`（例如 `$env:SAU_BILIUP_MIRROR = "https://gh-proxy.com"`）。

### 依赖排错

启动脚本直接跑 `.venv\Scripts\python.exe`，**不会触发依赖同步**，正常用不会有事。
如果手动执行过 `uv sync` / `uv run` 之后报：

```
ImportError: cannot import name 'sentinel' from 'typing_extensions'
```

说明依赖被锁文件里的旧版本覆盖了，执行一次即可修复（不需要改代码）：

```bash
uv pip install -U typing_extensions anyio
```

### 内网访问

默认 `127.0.0.1` 只有本机能开。要让同事访问：

1. 设用户环境变量 `setx SAU_HOST 0.0.0.0`（一次），再双击 `停止工作台.bat` 让服务按新地址重起；
2. 放行 Windows 防火墙 8770 端口；
3. 同事访问 `http://这台机器的内网IP:8770`。

**不要直接映射到公网。** 工作台没有 HTTPS（内网传输不加密），登录虽做了防爆破（同一用户名
连续失败 5 次即锁定 5 分钟），但仍只适合内网，不要直接映射到公网。

### 远程桌面注意事项

如果用 RDP 连这台机器，断开连接后 GUI 会话会被挂起，有头浏览器可能启动失败。
建议用 VNC / 向日葵，或者断开前用 `tscon` 保持会话不注销。

---

## 五、边界与已知限制

这个工具定位是「内部效率工具」，不是群控系统。请守住几条线：

- **只用于公司自有账号、自有内容**，不做批量养号、代理轮换、指纹伪装；
- **不做多平台同文案、同一秒群发**，各平台文案和时间请分开填（这也是防止被判 AI 托管）；
- 抖音的正式「代替用户发布」API 只对特定主体开放，这里走的是浏览器自动化，
  **平台改版或风控升级时会失效**，需要人跟进修复；
- 视频号没有面向第三方的自助发布 API，同样依赖自动化，风控更敏感；
- 五个平台**都是浏览器自动化**（B站走 biliup），没有一家走官方发布 API，
  所以都可能遇到验证码、滑块、二次确认，**有头模式 + 人工兜底是常态**；
- 短信验证码的自动识别只针对抖音（会点「获取验证码」并等输入）。
  快手 / 小红书 / 视频号如果在发布中弹验证，工作台不会自动识别，
  请在弹出的浏览器窗口里人工完成；卡住时详情页的看门狗会中断并写明停在哪一步；
- 如果宣传视频含 AI 生成/合成内容，按《人工智能生成合成内容标识办法》
  加显式标识和元数据隐式标识，**不要提供去标识功能**；
- 账号行为与内容合规的第一责任人是公司，用户协议/内部制度里要写清楚。

## 六、后续可加的东西

- 提交时自动生成各平台差异化文案草稿（接大模型）
- 发布后回采播放/点赞数据做复盘
- 与企业微信/飞书机器人打通，在聊天里收通知
- 素材库与模板，避免重复上传同一文件
- 快手 / 小红书的验证弹窗识别（目前只能人工在窗口里处理）
