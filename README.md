# Relay 3.0 · 课堂平板学习门户
[!WARNING]该README已严重过时，HighspeedG2304正在测试Relay的3.2版本，请不要参考该README并等待README更新。

Relay 是部署在教师机 Windows 上的课堂网络服务平台。它通过 Windows 承载网络（Hosted Network）与 ICS 建立班级无线网络，并借助 DNS 劫持触发平板操作系统自带的强制门户（Captive Portal）认证机制——学生平板连接热点后自动弹出登录页，无需安装任何客户端。门户内提供 AI 问答、课件查阅、班级作业、词典查询、天气等模块，全部服务运行于教师机本地，仅在需要外部数据（AI 接口、天气源、Classworks KV）时出站访问。

## 目录

- [功能特性](#功能特性)
- [工作原理](#工作原理)
- [环境要求](#环境要求)
- [安装部署](#安装部署)
- [默认配置](#默认配置)
- [模块说明](#模块说明)
- [网络诊断与运维](#网络诊断与运维)
- [学生端使用](#学生端使用)
- [常见问题排查](#常见问题排查)
- [目录结构](#目录结构)
- [模块扩展](#模块扩展)
- [安全建议](#安全建议)
- [许可证](#许可证)

## 功能特性

- 一键承载网络：`hostednet.bat` 自动完成热点创建、ICS 共享、DNS 接管、开机任务与看门狗注册，幂等设计，可安全重复执行。
- 强制门户认证：劫持 Android / iOS / Windows / 主流浏览器（含 Edge、Firefox、小米、vivo、OPPO、华为、三星）的联网探测域名，平板连上热点即自动弹出认证页。
- 会话保持（Hold v2）：服务端与客户端双通道记录最后访问 URL 与滚动位置；设备绑定采用 cookie 优先、MAC 兜底。平板闪退、断网重开、服务重启后均可自动回到原位置。
- 任务落库：AI 问答请求状态写入数据库，服务重启与平板闪退双免疫，未完成请求自动跳回结果页。
- 模块化架构：模块在 `relay_apps.json` 中注册，蓝图自动挂载，可按需增删。
- 稳定性设计：AI 熔断排队与让路机制、LibreOffice 独立进程转换（独立 profile 加硬超时）、作业离线同步队列、看门狗每 15 分钟自愈。

## 工作原理

1. 教师机启动承载网络后，"Microsoft Hosted Network Virtual Adapter" 获得 ICS 固定网关地址 `192.168.137.1`。
2. `hostednet_ics.ps1 -DnsTakeover` 将教师机上行网卡的 DNS 指向 `127.0.0.1`。ICS 内置的 DNS 代理会把平板的 DNS 查询转发到教师机自身的 DNS 设置，从而使全部客户端查询进入 Relay 的本地 DNS 服务（`127.0.0.1:53`，TCP 与 UDP 双栈，上游 `223.5.5.5`）。
3. Relay DNS 按三种模式工作：
   - `probe`（默认常态）：仅劫持探测域名与自定义劫持名单，其余查询正常转发，教师机自身上网不受影响；
   - `hijack`：全部劫持（仅用于临时触发认证）；
   - `pass`：全部转发（诊断用）。
4. 平板系统发出的联网探测请求（如 `connectivitycheck.gstatic.com`）被解析到 `192.168.137.1`，其 HTTP 探测路径被统一 302 到门户，系统据此弹出认证 WebView。
5. 登录后进入门户主页。服务端 `before_request` 记录最后页面 URL，页面内嵌心跳脚本上报滚动位置，实现断线恢复。

## 环境要求

| 项目 | 要求 |
| --- | --- |
| 教师机系统 | Windows 10 / 11。注意：Windows 11 24H2 起微软已移除承载网络功能，该类系统需改用路由器等方案 |
| 无线网卡 | 需支持承载网络。用 `netsh wlan show drivers` 查看 "Hosted network supported" 是否为 Yes |
| Python | 3.8 或更高（64 位） |
| LibreOffice | 用于 Office / PPT 文档转 PDF，建议默认路径安装 |
| 权限 | 安装与运行均需管理员权限 |
| 客户端 | 任意带浏览器的平板 / 手机；接入数量受网卡驱动上限约束 |

## 安装部署

1. 将仓库克隆或解压到教师机本地目录。
2. 安装 Python 依赖：

   ```
   pip install flask waitress dnslib requests markdown ziamath pymupdf mutagen
   pip install winrt-Windows.Media.Ocr winrt-Windows.Globalization winrt-Windows.Storage.Streams winrt-Windows.Graphics.Imaging
   ```

3. 安装 LibreOffice（Office 文档转换依赖；未安装时仅影响 Resource 模块，其余功能不受限）。
4. 打开 `relay_main.py`，修改第 46 行的管理密码 `ADMIN_PASSWORD`（默认 `admin123`，务必修改）。
5. 以管理员身份运行 `setup.bat`，完成 Relay 服务部署（hostednet.bat 的服务自检依赖此步）。若仓库未包含该脚本，可直接以管理员身份运行 `python relay_main.py`。
6. 以管理员身份运行 `hostednet.bat`，一键完成：承载网络创建、移动热点清理、ICS 服务保障、共享绑定、网关验证、DNS 接管、开机任务与 15 分钟看门狗注册。脚本为幂等设计，已配置正确的 ICS 绑定不会被清除。
7. 浏览器打开 `http://192.168.137.1/admin`，进入管理中心：
   - 配置 AI API Key（GLM 开放平台 Key，未配置时 AI 问答与资源索引不可用）；
   - 添加学生账号（支持批量导入，每行"账号 密码"）。
8. 在 Resource 管理页确认 LibreOffice 状态为"已就绪"，将课件放入默认目录 `courseware`（或自行配置文件夹）。

## 默认配置

| 项目 | 默认值 | 修改位置 |
| --- | --- | --- |
| 管理密码 | admin123 | relay_main.py |
| HTTP 端口 | 80 | relay_main.py |
| 热点 SSID | Relay | hostednet.bat |
| 热点密码 | Relay12345678 | hostednet.bat |
| 门户网关 | 192.168.137.1 | ICS 固定分配 |
| DNS 上游 | 223.5.5.5 | relay_main.py |
| AI 模型 | glm-4-flash | 管理中心 |
| 夜间索引窗口 | 23:30 - 06:30 | Resource 管理页 |
| 默认课件目录 | courseware | Resource 管理页 |

## 模块说明

### Assistant（AI 问答）

- 基于 GLM 模型的课堂问答，回答为精简 Markdown，LaTeX 公式经 ziamath 渲染为 SVG（自动兼容 `\(...\)`、`\[...\]`、`\boxed{}` 写法）。
- 对话上下文可配置 0 至 10 轮（默认 3），教师可清除单用户或全部用户的上下文。
- 联网搜索开关由教师统一控制。
- 并发 32 路；排队达到 64 触发熔断暂停接入，回落至 32 自动恢复；单请求最长排队 300 秒。
- 按账号统计 Token 用量与最近提问，完整问答记录存于 `data/assistant/relay_qa.csv`。
- 管理页提供"公式渲染自检"，可现场输出 ziamath 版本与渲染结果。若自检报 ImportError，通常是 Windows 服务运行的 python.exe 与 pip 安装目标不一致：用 `sc qc Relay` 查看服务所用解释器路径，再用该解释器执行 `pip install ziamath`。

### Resource（课件资源）

- 自动扫描配置目录（支持多个，含 UNC 路径），支持 png / jpg / jpeg / doc / docx / pdf / ppt / pptx，自动排除 Office 锁文件与临时文件。
- Office 文档经 LibreOffice 无头转换（独立进程、独立 profile、180 秒硬超时，不触碰教师机前台会话），再由 PyMuPDF 渲染为 1080px 页面图与 160px 缩略图。
- 文本层直接提取；扫描件与图片走 Windows OCR（可选安装，单文件最多处理 60 页）。
- AI 自动判断学科并提取关键词（独立并发 2，仅在夜间窗口或 AI 空闲时执行，Assistant 忙碌时自动让路）；文本过短的文件跳过 AI 总结，防止提示词回声式幻觉。
- 支持按文件名 / 学科 / 关键词搜索，多种排序。
- 阅读器支持翻页、页码跳转、缩略图浏览、PPT 滑动手势翻页、图片缩放与拖动，阅读进度自动保持。
- 管理页可配置 soffice 路径、文件夹、学科列表、夜间窗口，并提供立即扫描、预热全部转换、重建索引（同步清洗旧关键词）、清空渲染缓存、失败文件重试等操作。

### RemoteClasswork（班级作业）

- 对接 Classworks KV 服务（默认 `https://kv-service.wuyuan.dev`，管理页可改），仅读写当日 `classworks-data-YYYYMMDD` 键中对应学科的 `content` 字段，`attendance` 等其余字段原样保留。
- 认证双模式互为备份：namespace + password + appId 自动换取 JWT 并续期；或直接粘贴现成 Bearer 令牌（可附 refresh_token 尽力续期）。
- 学科级编辑权限（用户名列表，`*` 表示全部账号）。
- 编辑草稿 0.8 秒防抖自动保存；远端不可达时修改进入离线队列并提示用户，网络恢复后按 60 秒周期自动合并同步写回，单学科重试 50 次仍失败则丢弃并记录日志。
- 管理页提供连接测试（取令牌、列键、试读）、令牌有效期提示、离线队列管理、缓存清理。

### Dictionary（词典查询）

- 教师将 `.mobi` / `.prc` 词典源文件放入 `data/dictionary/dictsource/`，在管理页一键扫描导入。
- 自带 MOBI / PalmDOC 解析器，零第三方依赖（基于 BOOKMOBI 偏移规范与 DeDRM / KindleUnpack 同源的 trailing entries 剥离顺序）；HUFF/CDIC 压缩（AZW3 / KF8）暂不支持。
- 三级自适应词条切分：标准 Kindle `idx:entry`、HTML 标题分段、`<hr>` 加段首加粗词条头，兼容牛津系、古汉语、汉英等多种词典版式。
- 查询按精确、前缀、包含三级合并，最多返回 20 条；前 3 条展开，其余折叠；同一头词多条（多音字）全部保留。
- 每位用户保留最近 10 条查询历史。
- 导入失败时自动在 `data/dictionary/` 生成 `last_extract_*.html` 诊断文件。

### Weather（天气）

- 数据源 Open-Meteo，完全免费、无需 Key。
- 提供当前天气、24 小时逐时预报、15 天预报、US AQI 空气质量、UV 指数、日出日落。
- 管理页支持中文城市搜索与选用，数据缓存 10 分钟。
- 教师机需能访问 `api.open-meteo.com`、`air-quality-api.open-meteo.com`、`geocoding-api.open-meteo.com`。

## 网络诊断与运维

管理中心的"网络诊断"页（`/admin/dns`）提供：

- DNS 三模式切换与自定义劫持域名维护（每行一个域名，`.` 开头表示后缀通配）。
- 最近 60 条 DNS 查询日志，可对陌生域名一键加入劫持（入口排查方法：平板端点一次"更新说明"，观察日志新增域名）。
- 承载网络客户端列表（IP / MAC）与教师机出站白名单连通检测。
- DIRECT 投屏热点扩容：通过投屏软件本机 RPC（127.0.0.1:7378）控制 Wi-Fi Direct GO 热点，作为承载网络客户端数不足时的第二通道；支持一键自愈与 15 分钟自动自愈（可关闭；自愈期间投屏会闪断数秒）。

独立脚本（管理员 PowerShell）：

```
powershell -ExecutionPolicy Bypass -File hostednet_ics.ps1 -VerifyIcs     # ICS 绑定只读自检
powershell -ExecutionPolicy Bypass -File hostednet_ics.ps1 -CheckClients  # 驱动客户端上限
powershell -ExecutionPolicy Bypass -File hostednet_ics.ps1 -DnsTakeover   # DNS 劫持链路验证
```

## 学生端使用

1. 平板连接热点 `Relay`，系统自动弹出登录页；未弹出时手动打开 `http://192.168.137.1/`。
2. 输入教师分配的账号密码登录，进入门户卡片列表。
3. 主页出现"继续上次"入口，可一键回到上次浏览的页面。
4. 断网、闪退后重新打开浏览器会自动恢复到原页面与滚动位置；AI 问答中途闪退也会自动跳回结果页。
5. Assistant 页提供"解绑本设备"，用于更换设备时解除绑定。

## 常见问题排查

| 现象 | 排查方法 |
| --- | --- |
| 页面报 500 | 在 `data/common/relay.log` 中搜索 `HTTP 500 path=`，该段含完整 traceback |
| 平板连上但不弹认证页 | 确认 DNS 模式为 probe；运行 `-DnsTakeover` 验证劫持链；检查 53 端口占用 `netstat -ano | findstr ":53"`；按入口排查法添加劫持域名 |
| 门户无法访问 | 检查 80 端口占用 `netstat -ano | findstr ":80 "`；运行 `-VerifyIcs` 检查共享绑定与网关 |
| Office 文档转换失败 | Resource 管理页查看失败原因并重试；确认 LibreOffice 已安装、soffice 路径正确；详见 `data/resource/resource.log` |
| AI 问答报无法连接 | 确认管理中心已配置 API Key 且教师机可访问开放平台 |
| 公式显示为代码 | Assistant 管理页点"公式渲染自检"，按输出提示为服务所用解释器安装 ziamath |
| OCR 无文本 | 确认已安装 winrt OCR 系列包且系统含中文语言包；无文本文件仅按文件名检索 |
| 词典解析失败 | 查看 `data/dictionary/last_extract_*.html` 与 `dict.log` |
| 天气无数据 | 确认教师机可访问 open-meteo 域名，Weather 管理页点"立即拉取测试" |
| 承载网络启动失败 | 脚本会提示原因；网卡不支持、无线电被关闭、或系统为 Windows 11 24H2 及以上 |
| 热点频繁掉线 | 看门狗每 15 分钟自动自愈；确认 `RelayHostedWatchdog` 计划任务已创建 |

## 目录结构

```
relay_main.py           主程序：门户 / DNS / 管理中心 / 会话保持 / 模块加载
assistant.py            AI 问答模块
resource.py             课件资源模块
remoteclasswork.py      班级作业模块
dictionary.py           词典模块
weather.py              天气模块
relay_apps.json         模块注册表
hostednet.bat           承载网络一键配置脚本
hostednet_ics.ps1       ICS 自动配置脚本（多模式）
watchdog.bat            看门狗（开机任务与周期自愈的执行体）
setup.bat               服务部署脚本（hostednet.bat 服务自检依赖）
dependency.txt          依赖清单
courseware/             默认课件目录（自动创建）
data/
  common/               账号库、AI 配置、relay.log
  assistant/            问答库、QA 记录、日志
  resource/             索引库、渲染缓存、日志
  remoteclasswork/      KV 配置、离线队列、缓存
  dictionary/           词典库、dictsource/、日志
  weather/              城市与缓存
  music/                预留目录
```

## 模块扩展

编辑 `relay_apps.json` 即可增删门户模块。每个条目包含 `key`（路由前缀）、`module`（模块文件名）、`title`、`desc`、`admin_url`、`admin_desc` 字段。模块需暴露 `init(m, ast=None)` 与 Flask 蓝图 `bp`，可选实现 `start_background()`。模块自动获得主程序注入的 API（数据库、日志、样式、登录、Hold 心跳、AI 调用等），各模块路由前缀会自动纳入会话保持范围。

## 安全建议

- 部署后立即修改默认管理密码 `admin123` 与热点密码。
- 本系统面向课堂教学内网设计，请勿将门户端口直接暴露到公网。
- AI API Key 存储于教师机本地数据库，请做好教师机的物理与系统安全。
- 建议仅在授课时段开启热点，课后关闭承载网络。
- 接入数量受网卡驱动上限约束，满班负载前建议先用 `-CheckClients` 与实机测试验证稳定性。

## 许可证

MIT
