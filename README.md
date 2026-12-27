<img src="web/dream.svg" width="84" alt="美国梦图标">

# 美国梦 · 美股终端

在本机搜索美股和指数，查看日、周、月、季、年 K 线、成交量及均线。收盘后自动检查缺失的日线。界面为中文，服务只监听 `127.0.0.1`，浏览器直接绘图。项目没有接入券商或下单接口。

## 快速启动

使用 Python 3.12。在 Windows PowerShell 中进入项目目录，首次安装执行以下命令。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe init_data.py
.\.venv\Scripts\python.exe terminal.py
```

初始化默认尝试最近 3 个已收盘交易日，可加 `--days 5`。行情由本机从外部数据源获取，受发布时间和可用性影响。仓库不含行情库、账户凭据或用户偏好。已有 `data` 目录时跳过初始化，直接运行终端。需要构建较长历史时，参阅[历史数据与导出](使用说明.md)。

- 终端默认打开 [本地行情页](http://127.0.0.1:8765/)。可以用 `--port` 改端口，`--no-browser` 只启动服务。
- Windows 桌面版可运行 `.\创建桌面快捷方式.ps1`，之后双击「美国梦」。托盘图标支持双击打开、右键检查更新或退出。也可以直接运行 `启动美股终端.cmd`。
- macOS 和 Linux 使用 `python3.12 -m venv .venv`，再用 `.venv/bin/python` 运行上述安装、初始化和启动命令。系统托盘和快捷方式脚本仅用于 Windows。

## 查看行情

按 `/` 搜索代码、英文名或常用中文名。支持自选、最近浏览、按价格及涨跌幅排序、区间缩放、逐日查看和导出 PNG。

- 直接切换日 K、周 K、月 K、季 K 和年 K。以美东交易日期分组，周一为每周起点，月、季、年按自然周期。先合并全部日线，再选择画面范围。上市首期、数据截点和未结束的周期只使用已有交易日。
- 默认红涨绿跌。主图上方的涨跌相对上一根同周期 K 线的收盘价，K 线和量柱颜色由本周期开盘价与收盘价决定。自选列表与顶部行情条仍显示日涨跌。
- 主图支持 5、10、20、60、120 周期价格均线。成交量副图只有一条 MA20，按截至光标位置最近 20 根 K 线的成交量取算术平均。日 K 显示 20 日均量，周 K 显示 20 周均量。不足 20 根时显示「—」。
- 指数没有成交股数。搜索时可以用 `SPX`、`NDX`、`DJI` 等代码。
- 右上角「自动更新」可查看日期、股票与指数覆盖数、缺项和下次更新时间，也可手动检查。

证券代码可能被重新使用。[交易日期规则](listing_history.py)记录已核实的证券、最早可用日期和原始依据。在比较候选数据源、构建搜索目录、增量写入和查询时使用同一组规则。例如 [SpaceX 的发行文件](https://www.sec.gov/Archives/edgar/data/1181412/000162828026042466/spaceexplorationtechnologi.htm)将首个交易日列为 2026-06-12，早期同代码证券及发行定价日不会进入图表和均线。规则只覆盖已核实的个案。

## 收盘后增量更新

终端按纽约证券交易所交易日历，在收盘 30 分钟后启动检查。自动处理夏令时和提前收盘，休市日不生成新日线。程序运行期间才会联网。关机、休眠或退出后，下次启动或恢复时检查错过的交易日。

1. 从基础快照最后一个交易日开始，核对证券类型、代码和美东日期。已有日线直接跳过。
2. 全新交易日优先请求该日的市场文件。已有部分记录时只查询缺项。指数按交易日、文件尾部或文件版本检查。部分 Cboe 数据源只发布整份 CSV，服务器忽略分段请求时，新版本响应会包含旧行，程序仅提取缺失日期。
3. 新日线写入 `data/updates/daily.sqlite3`。唯一约束、事务和跨进程锁防止重复插入。原始 Parquet 及历史 ZIP 保持不变。网页和 `read_daily.py` 合并读取两个数据层。
4. 数据源延迟、无成交、停牌、已退市或格式异常可能导致缺行。系统不会用前一日收盘价编造行情。公开接口限速时，少量代码的核对可能延续到之后的交易日。

股票目录来自 [Nasdaq Trader](https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqtraded.txt)，排除 ETF 与测试代码，包含普通股、优先股、权证等。指数范围由 `init_data.py` 中的 39 个代码定义。日线来源包括 [MarketParquet](https://marketparquet.com/docs)、[Cboe](https://www.cboe.com/tradable-products/vix/vix-historical-data)、[Market History](https://getmarkethistory.com/docs/quickstart)、[Benjamin Po 的指数数据](https://www.kaggle.com/datasets/benjaminpo/finance-dataset-indices)、腾讯和钜亨。不同来源的复权、价格精度和成交量口径可能不同。请自行核对公司行动、换码、交易日和来源的使用条件。

## 开发与测试

```powershell
.\.venv\Scripts\python.exe -B -X utf8 -m unittest -v
node --test test_chart.cjs
```

更新测试使用临时数据库和模拟行情。依赖已有基础行情的接口测试在缺少本地文件时跳过。Node.js 只用于图表测试。

| 文件 | 用途 |
| --- | --- |
| `terminal.py`、`web/` | 本机 HTTP 服务、搜索和图表 |
| `daily_update.py` | 收盘调度、补查、限流与状态 |
| `daily_sources.py` | 按日期和代码获取并校验行情 |
| `daily_store.py` | 增量存储、锁与快照版本 |
| `listing_history.py` | 证券起始日期与原始依据 |
| `desktop.pyw`、`tray_windows.py` | Windows 窗口和托盘入口 |
| `read_daily.py` | 查询和导出单个证券的日线 |

操作细节见[终端使用说明](终端使用说明.md)。
