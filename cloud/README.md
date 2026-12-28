# 美国梦云端版

浏览器打开 Cloudflare 上的个人终端。登录通过后可以搜索股票和指数、切换 K 线、查看成交量和公司行动、按市值筛选结果。选股名单以发布时的核验状态为准。「云端日线」展示上次发布时间，悬停时间可查看对应的 Git 提交，点「退出登录」会撤销当前浏览器的会话。每个获准的 Google 账号有独立的自选和偏好。

## 运行一次更新

在存有完整项目的 Linux 工作目录中运行下列命令，用自己的终端域名替换示例地址。

```sh
.venv/bin/python cloud_release.py --url https://terminal.example.com
```

加 `--offline` 会跳过外部行情下载，仍会检查 GitHub、在需要时用已有数据选股并向 Cloudflare 发布。脚本完成后退出，不创建定时任务。网页的刷新按钮只重新读取最近发布的快照。若需要在不同收盘检查阶段执行，外部环境需要在对应的时间分别调用入口。

- GitHub 的 `main` 保存代码。发布器核对提交、快进关系、归档和 Python 依赖，在挂载私有行情库之前先对新版本运行测试。网络临时故障时只能复用已验证的版本。源代码验证失败或依赖变化时排查原因，保留上一份网页。
- Linux 工作区保存 Python 3.12 虚拟环境 `.venv/`、完整的 `data/`、`publish.key`、可选的 `company-names.local.json`、引导入口 `cloud_release.py` 和本地版本缓存。全新环境还要根据仓库的 `requirements.txt` 安装依赖，准备经过核验的原始行情库。在根目录更新引导入口前核对目标提交和文件摘要。
- Cloudflare Worker 读取同一个 SQLite Durable Object 中的已发布数据。网页、行情摘要、256 个历史分块和 16 个证券目录分块各自校验。新增日线按自然季度和代码分区压缩，每个季度最多 16 个分块。证券目录记录每个分块的内容摘要。发布时验证所有引用，整批切换，网页按版本读取行情和选股。上传中断时仍可读取上一份完整快照，重跑时复用内容相同的分块。网页快照不包含完整原始行情库、核验日志和历史运行状态，恢复时需要保留工作区副本。
- 从旧分块格式升级时，先更新兼容旧快照的 Worker，再执行云端发布。切换后禁止回退到旧格式。如需回滚前端，请用当前发布程序重新打包网页。
- GitHub 和网页均不保存发布密钥。发布进程有权替换行情和网页资源，须将其视为可信代码，限制主分支写权限。修改边缘端程序或登录页时还要单独更新 Worker。常规行情发布没有修改 Worker 或登录白名单的权限。

### 读取和发布的一致性

```mermaid
flowchart LR
    G[GitHub main] --> R[cloud_release.py 核验与测试]
    D[私有日线和选股规则] --> P[cloud_once.py 更新与选股]
    R --> P
    P -->|分块上传与提交| S[TerminalStore]
    S -->|回读已提交清单| P
    W[浏览器] --> E[Worker 校验请求]
    E -->|每次读取校验会话| S
    S --> M[PublishedMarket 按版本读取]
    M --> B[(SQLite 行情快照)]
    S --> A[(同库独立的账号资料)]
```

发布脚本和桌面终端共用 `market_snapshot.py`、`market_paths.py` 和 `price_basis.py`。云端任务独立启动，无需导入桌面服务器。一次发布在同一个 [Durable Object 的 SQLite 事务](https://developers.cloudflare.com/durable-objects/api/sqlite-storage-api/) 内切换活动清单并清理旧分块。

- **读取行情**　Worker 在一次远程调用内核验会话并读取指定资源。`PublishedMarket` 只保留当前清单和按需解析的分块索引。索引按原文字符数合计，超过 524,288 时优先淘汰最久未用的条目。每次仍从数据库读取指定的行情片段，按当前时间判断选股是否过期。账号资料、鉴权结果和行情正文均不进入这个缓存。
- **切换版本**　上传期间继续读取已提交的版本。事务成功后丢弃旧读取器，下一次访问从 SQLite 重建。事务回滚时继续使用旧快照。实例重启后也从库中恢复，缓存丢失不会改变生效版本。
- **确认发布**　同一 `revision` 重试时，分块清单 `active` 和发布信息 `info` 都应与已发布内容一致，否则返回 409。发布器直接回读这三项，包括代码来源 `info.source`。无改动时与先前读取的清单核对。核验失败会中止本次任务，需检查实际生效版本，已经提交的事务不会因回读失败自动撤销。

### 交易日和漏跑检查

云端运行需要私有的 `data/screening/strategy.tdx` 与 `strategy.json`。缺失时暂停发布。首次启用零成交复核时执行一次联网更新，以便补查已保存的争议记录。后续无行情变动的网页发布仍可使用 `--offline`。

发布内容包含后续交易日的收盘检查时间，按交易所日历处理节假日和提前收盘。Worker 在读取状态时按当前时间核对。错过中间核验超过 15 分钟时显示提醒。下一次日线应到仍无更新或开盘前终核逾时 15 分钟时，页面隐藏过期入选名单并停用导出，选股详情接口返回 409。原行情仍保留，最后交易日可查。提醒不会自行触发下载。

私有工作区的 `data/updates/cloud-progress.json` 记录最近一次成功批次，失败时记录阶段、时间和异常类型。检查任务运行记录和实际发布版本后，再使用原入口补跑。该文件不随网页打包。

离线发布时，“上次检查”显示该交易日最近一次有效检查的时间。发布器会核对日线补查记录、收盘核验记录和同一行情版本的成功检查记录。单独发布网页不会把发布时间算作行情检查时间。“下次收盘更新”按交易所日历计算。

## 配置边缘服务

使用自己的 HTTPS 域名。按 [Cloudflare 的 Worker 部署格式](https://developers.cloudflare.com/workers/configuration/multipart-upload-metadata/) 上传 `worker.mjs`、`access.mjs`、`google.mjs`、`profile.mjs`、`quote-feed.mjs`、`intraday.mjs`、`valuation.mjs`、`logos.mjs` 八个 ES 模块。再从同一提交上传三个 `text/plain` 文本模块。

| 仓库文件 | Worker 模块名 | 用途 |
| --- | --- | --- |
| `cloud/login.html` | `login.html` | 登录模板 |
| `web/clocks.js` | `clocks.txt` | 时钟与日夜主题 |
| `web/dream.svg` | `dream.svg` | 登录页和标签页内嵌的公牛标志 |

入口为 `worker.mjs`，使用兼容日期 `2026-12-27`。绑定 `STATE` 至导出的 `TerminalStore`。首次创建用 SQLite 迁移 `new_sqlite_classes: ["TerminalStore"]`，升级时保留原命名空间和同一个工作区标识。

先更新 Worker，再发布带图标引用的新快照。旧快照仍可访问。`/api/logo` 仅供已登录的浏览器按证券和版本读取。发布器将合资格的图标引用写入市值批次，原图不进入行情分块。Worker 仅请求预先核准的来源，验证摘要后返回图片。来源失效或审核未通过时，网页显示股票代码首字母。无需额外密钥。

先部署 Worker，再发布含分时页面和证券目录的新快照。只有已登录的用户能访问 `/api/intraday`。Worker 核对已发布的证券身份后，按需向固定的 Nasdaq 或 Yahoo Finance 行情接口请求股票代码。只传递行情参数，不转发浏览器凭据。分时响应按发布版本和证券短暂缓存在内存中，不写入持久行情库。浏览器按快照内的美东交易日历分段。源站可能限制请求或延迟报价，分时不可用时仍能查阅已发布的 K 线和选股。

估值同样先部署 Worker，再发布包含 `valuation.js` 的网页。未包含该脚本的旧快照仍可使用。登录后访问 `/api/valuation` 时，Worker 核对证券目录，分别从东方财富读取财报和 Nasdaq 读取季度预测。缓存按证券身份与快照隔离，财报最长 6 小时，预测最长 1 小时，失败短暂缓存 90 秒。只发出固定来源的公开查询，不转发账号或凭据。无需新增绑定，也不修改历史分块或选股结果。

| 绑定 | 配置 |
| --- | --- |
| `HOST` | 精确主机名，不含协议、端口、路径。 |
| `WORKSPACE` | 在该命名空间内稳定且唯一的私有工作区名称。换名会指向新的空实例。 |
| `GOOGLE_CLIENT_ID` | Google Identity Services 网页客户端 ID，把对应 HTTPS 来源填入 [Google 的授权来源设置](https://developers.google.com/identity/gsi/web/guides/get-google-api-clientid)。 |
| `GOOGLE_SUB_HASH`、`GOOGLE_EMAIL_HASH` | 以 Secret 绑定保存原站主账号的 Google subject 和已验证的小写邮箱各自的 SHA-256 小写十六进制摘要。两项必须同时匹配。不得用首次来访者自动登记。 |
| `GOOGLE_EXTRA_ACCOUNTS` | 可选 Secret，默认不设置。仅在站主明确授权并已发布支持账号资料的网页后配置。JSON 数组每项包含同一账号的 `subjectHash` 与 `emailHash`，摘要规则同上，最多 31 项。每个获准的账号都能查看本站行情和选股结果。 |
| `PUBLISH_HASH` | 以 Secret 绑定保存受信任发布端生成的随机密钥摘要。在独立工作区用 `python cloud_once.py --init-key` 生成。密钥文件仅保留在受信任的发布端。 |

登录页使用 [Google 官方按钮和 ID 令牌](https://developers.google.com/identity/gsi/web/guides/verify-google-id-token)。每次打开首页、`/login` 或 `/index.html` 都先登录。每个页面的验证信息相互独立。服务端校验签名、签发者、客户端、时效、一次性随机值和身份。验证成功后，`/market` 仅在 30 秒内允许当前会话打开一次行情页面。刷新整页、复制网址或恢复浏览器历史页都要重新登录。股票和指数代码留在网址片段中。

服务器存储会话摘要和过期时间。浏览器使用仅限会话的 HttpOnly Cookie，已打开页面读取行情的会话最长七天。「刷新网页行情」直接核对发布版本。退出登录会撤销当前会话和未使用的进入权限。关闭不需要的公开预览地址。更换 Google 客户端或账号白名单后，旧会话不能继续登录。切勿将身份或密钥写入代码、网页或仓库。

## 账号资料

Worker 用已验证的 [Google 用户标识 `sub`](https://developers.google.com/identity/gsi/web/guides/verify-google-id-token) 派生账号键。原有 `STATE` 的 SQLite 存储为每个键保留一份资料，包含自选和手动顺序、最近 30 个标的、显示与均线偏好、K 线周期和各周期范围、复权方式、选股市值范围。证券代码连同证券身份保存，代码被其他发行人复用时隐藏旧记录。定位开关按设备和账号隔离，坐标不进入资料。退出或会话过期保留资料。行情与选股快照、发布接口及 Git 仓库均不含账号资料。

每个已验证页面在首次进入时收到本账号的资料。后续 `/api/profile` 请求由当前会话决定账号，页面附带的随机标记仅用于核对。会话无效或换号时停止同步并退出旧页面。更改在 [SQLite 事务](https://developers.cloudflare.com/durable-objects/api/sqlite-storage-api/) 内按版本提交，冲突时先取新版本再合并本页操作。服务端保留最近 64 个请求编号用于重试去重。刷新行情不会替换已保存的资料。

首次使用新版时，仅原站主可从原浏览器补入云端缺失的字段，原浏览器保留旧记录。自选优先从电脑网页版迁移，仅有粗指针且不支持悬停的触屏浏览器跳过旧自选导入。云端已有的自选优先，空列表同样有效。主动修改仍双向同步。云端未保存过自选时，底部显示「默认自选」。

同一浏览器的页面只广播随机标记和版本。页面加载完证券目录、打开行情列表、切到自选、回到前台、恢复联网或手动刷新时立即核对，前台约每 10 秒检查一次。在途查询会复用。离线修改留在当前页面，显示「已同步」后再关闭。

Worker 把本次请求的有效 Cloudflare 时区名交给页面，在首屏绘制前结合设备时区选择主题。登录页通过带随机数的内联脚本使用同一份时钟代码。复查网络时只发无 Cookie 的 `HEAD /login`，响应无正文，仅在时区有效时带 `X-Dream-Time-Zone`，不会创建登录挑战。终端继续使用受保护的 `GET /api/timezone`。两者不缓存，不接受查询参数，不回传 IP、城市或坐标。修改 `web/clocks.js` 后先更新 Worker，再随网页快照同时提供 `clocks.js`、`zone-map.js` 和 `timezones.json`。

登录页不申请位置权限，只有登录后的终端页允许同源定位。进入终端后自动请求位置权限，前台页面获准后使用浏览器的位置监听。停用、撤权或切至后台时取消监听。坐标只在浏览器内用于查找时区，发布端和行情库不保存定位结果。已有快照仍可使用，无需新增绑定。

## 验收

在仓库根目录用 Node.js 24 测试登录、权限、会话、分块和原子发布。

```sh
node --test cloud/google.test.mjs cloud/worker.test.mjs cloud/intraday.test.mjs cloud/valuation.test.mjs cloud/logos.test.mjs
```

上线后用未登录的浏览器检查首页只显示登录页，直接请求 `/api/screen` 和 `/api/bars?id=s:SPCX` 应返回 401。再用指定账号登录，核对行情日期、上市首日和初选或正式标记。验证「刷新网页行情」保留当前行情页，另开首页、打开同一行情链接和刷新整页均先显示登录页。再次验证后仍能查看目标标的。退出后再检查接口已拒绝访问。实际容量受 [免费方案限额](https://developers.cloudflare.com/durable-objects/platform/pricing/) 约束。
