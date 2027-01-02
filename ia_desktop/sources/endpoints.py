"""Authoritative catalog of all editable desktop & upstream collector data endpoints, URL rewrites, and AkShare API bindings."""
from __future__ import annotations

import inspect
import os
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class EndpointSpec:
    """Metadata for a single user-editable data interface (HTTP URL, AkShare function, proxy, or API key)."""

    id: str
    group: str
    name: str
    kind: str  # "url" | "akshare" | "secret" | "proxy" | "switch"
    default_value: str
    upstream_target: str
    used_by: str
    note: str = ""
    test_source_id: str = ""


ENDPOINT_CATALOG: tuple[EndpointSpec, ...] = (
    # ── 1. 中国A股/港股/宏观 (AkShare 免费通道) ──
    EndpointSpec(
        id="AK_INDEX_DAILY_EM",
        group="中国A股/港股 (AkShare)",
        name="A股指数日K与成交额 (东财)",
        kind="akshare",
        default_value="index_zh_daily_em",
        upstream_target="stock_zh_index_daily_em",
        used_by="china_market_collector.py",
        note="AkShare 1.20.44+ 已由 stock_zh_index_daily_em 更名为 index_zh_daily_em；决定 SHCOMP/SZCI/SH_AMOUNT/CN_TOTAL_TURNOVER",
    ),
    EndpointSpec(
        id="AK_MACRO_LPR",
        group="中国A股/港股 (AkShare)",
        name="中国 LPR 1Y/5Y 贷款市场报价利率 (东财)",
        kind="akshare",
        default_value="interest_rate_lpr_em",
        upstream_target="macro_china_lpr",
        used_by="china_market_collector.py",
        note="AkShare 1.20.48+ 已由 macro_china_lpr 更名为 interest_rate_lpr_em，桌面兼容层自动桥接中英文列名",
    ),
    EndpointSpec(
        id="AK_HK_INDEX_SINA",
        group="中国A股/港股 (AkShare)",
        name="港股/AH 指数日K备源 (新浪)",
        kind="akshare",
        default_value="index_hk_daily_sina",
        upstream_target="stock_hk_index_daily_sina",
        used_by="china_market_collector.py",
        note="AkShare 1.20.44+ 已由 stock_hk_index_daily_sina 更名为 index_hk_daily_sina (需 py_mini_racer)",
    ),
    EndpointSpec(
        id="AK_HK_INDEX_EM",
        group="中国A股/港股 (AkShare)",
        name="港股/AH 指数日K备源 (东财)",
        kind="akshare",
        default_value="index_hk_daily_em",
        upstream_target="stock_hk_index_daily_em",
        used_by="china_market_collector.py",
        note="AkShare 1.20.44+ 已由 stock_hk_index_daily_em 更名为 index_hk_daily_em",
    ),
    EndpointSpec(
        id="AK_SOUTHBOUND_EM",
        group="中国A股/港股 (AkShare)",
        name="港股通南向资金流向 (东财)",
        kind="akshare",
        default_value="stock_hsgt_hist_em",
        upstream_target="stock_hsgt_hist_em",
        used_by="china_market_collector.py",
        note="免费东财港股通历史净买额接口",
    ),
    EndpointSpec(
        id="AK_MARGIN_SSE",
        group="中国A股/港股 (AkShare)",
        name="上交所融资融券余额",
        kind="akshare",
        default_value="stock_margin_sse",
        upstream_target="stock_margin_sse",
        used_by="china_market_collector.py",
        note="上交所两融汇总（1.20.49+ 亦可改为 stock_margin_sse_js）",
    ),
    EndpointSpec(
        id="AK_MARGIN_SZSE",
        group="中国A股/港股 (AkShare)",
        name="深交所融资融券余额",
        kind="akshare",
        default_value="stock_margin_szse",
        upstream_target="stock_margin_szse",
        used_by="china_market_collector.py",
        note="深交所两融单日汇总接口",
    ),
    EndpointSpec(
        id="AK_VALUATION_PE_LG",
        group="中国A股/港股 (AkShare)",
        name="上证指数 PE 估值备源 (乐咕)",
        kind="akshare",
        default_value="stock_market_pe_lg",
        upstream_target="stock_market_pe_lg",
        used_by="china_market_collector.py",
        note="依赖 py_mini_racer (mini_racer.dll) 解码乐咕页面",
    ),
    EndpointSpec(
        id="AK_MACRO_PMI",
        group="中国A股/港股 (AkShare)",
        name="中国官方制造业 PMI (东财)",
        kind="akshare",
        default_value="macro_china_pmi",
        upstream_target="macro_china_pmi",
        used_by="china_market_collector.py",
        note="中国制造业 PMI 月度序列",
    ),
    EndpointSpec(
        id="AK_MACRO_NEW_LOANS",
        group="中国A股/港股 (AkShare)",
        name="中国新增人民币贷款 (东财)",
        kind="akshare",
        default_value="macro_china_new_financial_credit",
        upstream_target="macro_china_new_financial_credit",
        used_by="china_market_collector.py",
        note="新增信贷月度序列",
    ),
    # ── 2. 中国直连与付费终端 ──
    EndpointSpec(
        id="EP_TENCENT_HK_KLINE",
        group="中国直连与终端",
        name="腾讯财经港股日K主通道 (HSI/HSCEI)",
        kind="url",
        default_value="https://ifzq.gtimg.cn/appstock/app/fqkline/get",
        upstream_target="https://ifzq.gtimg.cn/appstock/app/fqkline/get",
        used_by="china_market_collector.py",
        note="境内直连主通道，不走海外代理",
    ),
    EndpointSpec(
        id="EP_SINA_AH_PREMIUM",
        group="中国直连与终端",
        name="新浪财经 AH 溢价实时接口 (HSAHP)",
        kind="url",
        default_value="https://hq.sinajs.cn/list=rt_hkHSAHP",
        upstream_target="https://hq.sinajs.cn/list=rt_hkHSAHP",
        used_by="china_market_collector.py",
        note="恒生 AH 股溢价指数主通道",
    ),
    EndpointSpec(
        id="EP_MOFCOM_SHRZGM",
        group="中国直连与终端",
        name="商务部社会融资规模增量接口 (POST)",
        kind="url",
        default_value="https://data.mofcom.gov.cn/datamofcom/front/gnmy/shrzgmQuery",
        upstream_target="https://data.mofcom.gov.cn/datamofcom/front/gnmy/shrzgmQuery",
        used_by="china_market_collector.py",
        note="通过系统 curl 直连 POST 获取社融增量",
    ),
    EndpointSpec(
        id="CN_INDEX_SOURCE_ORDER",
        group="中国直连与终端",
        name="A股指数与成交额多源容灾顺序",
        kind="switch",
        default_value="fuyao,ths,tx,em,sina",
        upstream_target="",
        used_by="china_market_collector.py",
        note="逗号分隔优先级：fuyao(同花顺扶摇API) / ths(同花顺公开) / tx(腾讯证券双域名) / em(东财AkShare) / sina(新浪10年日K，不含成交额自动跳过上证/深证成指)",
        test_source_id="cn_index_order",
    ),
    EndpointSpec(
        id="EP_FUYAO_BASE",
        group="中国直连与终端",
        name="同花顺扶摇金融数据 API 根地址 (官方推荐)",
        kind="url",
        default_value="https://fuyao.aicubes.cn",
        upstream_target="",
        used_by="china_market_collector.py",
        note="配置 FUYAO_API_KEY 后 1 次 /api/a-share-index/prices/historical-batch 请求拉齐 6 大 A 股指数与成交额(元)，自动截断至近5年滚动窗口",
        test_source_id="fuyao",
    ),
    EndpointSpec(
        id="FUYAO_API_KEY",
        group="中国直连与终端",
        name="同花顺扶摇 API Key (X-api-key，推荐)",
        kind="secret",
        default_value="",
        upstream_target="",
        used_by="china_market_collector.py",
        note="用普通同花顺账号登录 https://fuyao.aicubes.cn/admin 签发；单 Key 无需换票，当前不限累计调用次数，留空自动跳过",
        test_source_id="fuyao",
    ),
    EndpointSpec(
        id="EP_THS_PUBLIC_LINE_BASE",
        group="中国直连与终端",
        name="同花顺公开行情 A股指数日K接口 (免Token)",
        kind="url",
        default_value="https://d.10jqka.com.cn/v4/line",
        upstream_target="",
        used_by="china_market_collector.py",
        note="免密钥同花顺指数日K与成交额(元)，自动映射 1A0001/399001/399006/1B0300/1B0905/1B0852，绕开东财 push2 IP 限流",
        test_source_id="ths_public",
    ),
    EndpointSpec(
        id="EP_TENCENT_CN_KLINE",
        group="中国直连与终端",
        name="腾讯证券 A股指数日K与成交额接口 (免Token)",
        kind="url",
        default_value="https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get",
        upstream_target="https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get",
        used_by="china_market_collector.py",
        note="免费境内直连 A股指数日K与成交额(自动万元→元换算)，主域名失败时自动切换 web.ifzq.gtimg.cn 纯 JSON 镜像",
        test_source_id="tencent_cn",
    ),
    EndpointSpec(
        id="EP_SINA_CN_KLINE",
        group="中国直连与终端",
        name="新浪财经 A股指数日K兜底接口 (免Token·无成交额)",
        kind="url",
        default_value="https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData",
        upstream_target="https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData",
        used_by="china_market_collector.py",
        note="单次请求可拉近10年(2500根)日K，不含成交额(amount)，路由器仅用于创业板/沪深300/中证500/中证1000，绝不伪造上证/深证成交额",
        test_source_id="sina_cn",
    ),
    EndpointSpec(
        id="EP_EM_DATACENTER_BASE",
        group="中国直连与终端",
        name="东方财富数据中心 JSON 接口 (两融容灾 / 南向与LPR极速通道)",
        kind="url",
        default_value="https://datacenter-web.eastmoney.com/api/data/v1/get",
        upstream_target="https://datacenter-web.eastmoney.com/api/data/v1/get",
        used_by="china_market_collector.py",
        note="免密钥直连 datacenter-web（绕开 push2 限流与深交所 10054 断连）：提供两融全市场汇总备源(RPTA_RZRQ_LSHJ / 中证金融)、南向与 LPR 单页极速拉取",
        test_source_id="em_datacenter",
    ),
    EndpointSpec(
        id="TUSHARE_TOKEN",
        group="中国直连与终端",
        name="Tushare Pro Token (可选，留空/限流自动切同花顺+腾讯)",
        kind="secret",
        default_value="",
        upstream_target="",
        used_by="china_market_collector.py",
        note="如遇『您的token不对』或『1次/小时频率超限』请清空 Token；清空后秒切同花顺/腾讯/东财多源容灾",
        test_source_id="tushare",
    ),
    # ── 3. 美国美联储与 FRED ──
    EndpointSpec(
        id="FED_ENDPOINT",
        group="美国美联储 / FRED",
        name="美联储 FRED 免密钥公开 CSV 通道",
        kind="url",
        default_value="https://fred.stlouisfed.org/graph/fredgraph.csv",
        upstream_target="https://fred.stlouisfed.org/graph/fredgraph.csv",
        used_by="central_banks.py / macro_collector.py / jp_market_collector.py",
        note="免 API Key 拉取全量美债/信用利差/通胀/就业/日本政策利率/日经",
        test_source_id="fed",
    ),
    EndpointSpec(
        id="FRED_BASE_URL",
        group="美国美联储 / FRED",
        name="FRED 官方 REST API 根地址",
        kind="url",
        default_value="https://api.stlouisfed.org/fred",
        upstream_target="https://api.stlouisfed.org/fred",
        used_by="macro_collector.py / rate_expectations.py",
        note="配置 FRED_API_KEY 后使用，未配置时自动降级至公开 CSV 通道",
        test_source_id="fred",
    ),
    EndpointSpec(
        id="FRED_API_KEY",
        group="美国美联储 / FRED",
        name="FRED API Key (可选)",
        kind="secret",
        default_value="",
        upstream_target="",
        used_by="macro_collector.py / rate_expectations.py",
        note="留空自动启用美联储免密钥公开 CSV 通道",
        test_source_id="fred",
    ),
    # ── 4. 全球行情与估值 ──
    EndpointSpec(
        id="EP_YAHOO_BASE",
        group="全球行情与估值",
        name="Yahoo Finance 行情主域名",
        kind="url",
        default_value="https://query1.finance.yahoo.com",
        upstream_target="https://query1.finance.yahoo.com",
        used_by="global_market_collector.py / rate_expectations.py / china_market_collector.py",
        note="34 项全球资产日K与联邦基金期货 (ZQ=F)",
        test_source_id="yfinance",
    ),
    EndpointSpec(
        id="EP_SHILLER_HOME",
        group="全球行情与估值",
        name="Shiller CAPE 估值主页 (主源)",
        kind="url",
        default_value="https://shillerdata.com/",
        upstream_target="https://shillerdata.com/",
        used_by="shiller_collector.py",
        note="解析标普 500 CAPE / EPS / PE_TTM 历史表",
    ),
    EndpointSpec(
        id="EP_SHILLER_YALE",
        group="全球行情与估值",
        name="Shiller CAPE 耶鲁大学回退镜像",
        kind="url",
        default_value="http://www.econ.yale.edu/~shiller/data/ie_data.xls",
        upstream_target="http://www.econ.yale.edu/~shiller/data/ie_data.xls",
        used_by="shiller_collector.py",
        note="shillerdata.com 不可达时的官方 XLS 回退源",
    ),
    EndpointSpec(
        id="EP_FINNHUB_BASE",
        group="全球行情与估值",
        name="Finnhub API 根地址",
        kind="url",
        default_value="https://finnhub.io/api/v1",
        upstream_target="https://finnhub.io/api/v1",
        used_by="news_collector.py / tester.py",
        note="Finnhub 新闻与行情增强根地址",
    ),
    EndpointSpec(
        id="FINNHUB_API_KEY",
        group="全球行情与估值",
        name="Finnhub API Key (可选)",
        kind="secret",
        default_value="",
        upstream_target="",
        used_by="news_collector.py",
        note="留空时新闻采集自动仅使用 CNBC/Bloomberg RSS",
        test_source_id="finnhub",
    ),
    EndpointSpec(
        id="ALPHAVANTAGE_API_KEY",
        group="全球行情与估值",
        name="Alpha Vantage API Key (可选)",
        kind="secret",
        default_value="",
        upstream_target="",
        used_by="tester.py",
        note="可选外汇与宏观增强源",
        test_source_id="alphavantage",
    ),
    # ── 5. 欧洲央行 / 德国央行 / 欧盟统计局 ──
    EndpointSpec(
        id="ECB_EUROSTAT_ENDPOINT",
        group="欧洲央行 / 德央行 / Eurostat",
        name="欧洲央行 ECB SDMX 数据根地址",
        kind="url",
        default_value="https://data-api.ecb.europa.eu/service/data",
        upstream_target="https://data-api.ecb.europa.eu/service/data",
        used_by="central_banks.py / ea_market_collector.py",
        note="欧元区政策利率/M3/总资产/HICP 统一根地址",
        test_source_id="ecb",
    ),
    EndpointSpec(
        id="EP_ECB_DFR_URL",
        group="欧洲央行 / 德央行 / Eurostat",
        name="ECB 存款便利利率 (DFR CSV)",
        kind="url",
        default_value="https://data-api.ecb.europa.eu/service/data/FM/B.U2.EUR.4F.KR.DFR.LEV?format=csvdata&startPeriod=1999-01-01",
        upstream_target="https://data-api.ecb.europa.eu/service/data/FM/B.U2.EUR.4F.KR.DFR.LEV?format=csvdata&startPeriod=1999-01-01",
        used_by="ea_market_collector.py",
        note="欧央行存款便利利率官方时间序列",
    ),
    EndpointSpec(
        id="EP_ECB_MRO_URL",
        group="欧洲央行 / 德央行 / Eurostat",
        name="ECB 主要再融资利率 (MRO CSV)",
        kind="url",
        default_value="https://data-api.ecb.europa.eu/service/data/FM/B.U2.EUR.4F.KR.MRR_FR.LEV?format=csvdata&startPeriod=1999-01-01",
        upstream_target="https://data-api.ecb.europa.eu/service/data/FM/B.U2.EUR.4F.KR.MRR_FR.LEV?format=csvdata&startPeriod=1999-01-01",
        used_by="ea_market_collector.py",
        note="欧央行主要再融资利率官方时间序列",
    ),
    EndpointSpec(
        id="EP_ECB_HICP_URL",
        group="欧洲央行 / 德央行 / Eurostat",
        name="欧元区 HICP 同比通胀 (ECB CSV)",
        kind="url",
        default_value="https://data-api.ecb.europa.eu/service/data/HICP/M.U2.N.000000.4D0.ANR?format=csvdata",
        upstream_target="https://data-api.ecb.europa.eu/service/data/ICP/M.U2.N.000000.4.ANR?format=csvdata",
        used_by="ea_market_collector.py",
        note="ECB 于 2026-02 停用旧 ICP 数据集并切换至 HICP(4D0)，桌面端已自动路由至新官方序列",
    ),
    EndpointSpec(
        id="EP_BBK_BUND_10Y",
        group="欧洲央行 / 德央行 / Eurostat",
        name="德国央行 10Y 德债收益率 (BBK WU3146)",
        kind="url",
        default_value="https://api.bundesbank.de/timeseries/rest/data/BBK01/WU3146?format=csv",
        upstream_target="https://api.bundesbank.de/timeseries/rest/data/BBK01/WU3146?format=csv",
        used_by="ea_market_collector.py",
        note="国内直连偶发 RemoteDisconnected，可配置代理或替换为镜像/自定义地址",
    ),
    EndpointSpec(
        id="EP_BBK_BUND_2Y",
        group="欧洲央行 / 德央行 / Eurostat",
        name="德国央行 2Y 德债收益率 (BBK WU3141 / R0102)",
        kind="url",
        default_value="https://api.bundesbank.de/timeseries/rest/data/BBK01/WU3141?format=csv",
        upstream_target="https://api.bundesbank.de/timeseries/rest/data/BBK01/WU3141?format=csv",
        used_by="ea_market_collector.py",
        note="运行时自动桥接至德国央行 SDMX 2.1 官方 1-2 年公债收益率 (BBSIS S13.B.A.R0102)",
    ),
    EndpointSpec(
        id="EUROSTAT_BASE_URL",
        group="欧洲央行 / 德央行 / Eurostat",
        name="欧盟统计局 Eurostat HICP JSON-stat",
        kind="url",
        default_value="https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/prc_hicp_manr?geo=EA&coicop=CP00&lastTimePeriod=12",
        upstream_target="https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/prc_hicp_manr?geo=EA&coicop=CP00&lastTimePeriod=12",
        used_by="central_banks.py",
        note="五大央行面板欧元区 HICP 实时通道",
        test_source_id="eurostat",
    ),
    # ── 6. 日本央行与财务省 ──
    EndpointSpec(
        id="BOJ_ESTAT_ENDPOINT",
        group="日本央行 / 财务省",
        name="日本财务省 MOF 国债收益率曲线 CSV",
        kind="url",
        default_value="https://www.mof.go.jp/english/policy/jgbs/reference/interest_rate/jgbcme.csv",
        upstream_target="https://www.mof.go.jp/english/policy/jgbs/reference/interest_rate/jgbcme.csv",
        used_by="central_banks.py / japan_rate_collector.py / jp_market_collector.py",
        note="JGB 2Y/5Y/10Y/30Y 每日官方国债曲线",
        test_source_id="boj_estat",
    ),
    EndpointSpec(
        id="EP_STAT_JP_TOKYO_CPI_CSV",
        group="日本央行 / 财务省",
        name="日本总务省 东京都区部 CPI 2025基准官方 CSV",
        kind="url",
        default_value="https://www.stat.go.jp/data/cpi/2025/csv/tmi2025aa.csv",
        upstream_target="https://www.stat.go.jp/data/cpi/2025/csv/tmi2025aa.csv",
        used_by="jp_market_collector.py / central_banks.py",
        note="总务省统计局公开 CSV（含生鲜食品综合 0001），用于计算 JP_CPI_TOKYO_YOY 官方同比",
    ),
    EndpointSpec(
        id="BOJ_ENDPOINT",
        group="日本央行 / 财务省",
        name="日本央行 BOJ 统计门户地址",
        kind="url",
        default_value="https://www.stat-search.boj.or.jp",
        upstream_target="https://www.stat-search.boj.or.jp",
        used_by="central_banks.py",
        note="日本央行指标与利率通道",
        test_source_id="boj",
    ),
    # ── 7. 香港金管局与国际组织 ──
    EndpointSpec(
        id="HKMA_ENDPOINT",
        group="香港金管局 / 国际组织",
        name="香港金管局 HKMA Open API 根地址",
        kind="url",
        default_value="https://api.hkma.gov.hk/public/market-data-and-statistics",
        upstream_target="https://api.hkma.gov.hk/public/market-data-and-statistics",
        used_by="central_banks.py",
        note="HIBOR/港元汇率/总结余/货币基础/存款/按揭 6 个子接口共用根地址",
        test_source_id="hkma",
    ),
    EndpointSpec(
        id="BIS_ENDPOINT",
        group="香港金管局 / 国际组织",
        name="国际清算银行 BIS SDMX API 根地址",
        kind="url",
        default_value="https://stats.bis.org/api/v1/data",
        upstream_target="https://stats.bis.org/api/v1/data",
        used_by="central_banks.py",
        note="全球政策利率/REER/信贷GDP/房价指数/偿债率",
        test_source_id="bis",
    ),
    EndpointSpec(
        id="IMF_BASE_URL",
        group="香港金管局 / 国际组织",
        name="国际货币基金组织 IMF WEO 增长预测 API",
        kind="url",
        default_value="https://www.imf.org/external/datamapper/api/v1/NGDP_RPCH/USA/CHN/JPN/DEU/HKG",
        upstream_target="https://www.imf.org/external/datamapper/api/v1/NGDP_RPCH/USA/CHN/JPN/DEU/HKG",
        used_by="central_banks.py / tester.py",
        note="主要经济体 GDP 增长预测",
        test_source_id="imf",
    ),
    EndpointSpec(
        id="WORLDBANK_BASE_URL",
        group="香港金管局 / 国际组织",
        name="世界银行 World Bank 宏观 GDP API",
        kind="url",
        default_value="https://api.worldbank.org/v2/country/US;CN;JP/indicator/NY.GDP.MKTP.KD.ZG?format=json&per_page=15",
        upstream_target="https://api.worldbank.org/v2/country/US;CN;JP/indicator/NY.GDP.MKTP.KD.ZG?format=json&per_page=15",
        used_by="central_banks.py / tester.py",
        note="世界银行宏观增速数据库",
        test_source_id="worldbank",
    ),
    # ── 8. 新闻 RSS 订阅源 ──
    EndpointSpec(
        id="EP_RSS_CNBC_ECONOMY",
        group="新闻 RSS 源",
        name="CNBC 宏观经济 RSS",
        kind="url",
        default_value="https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=20910258",
        upstream_target="https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=20910258",
        used_by="news_collector.py",
        note="新闻采集通道 1",
    ),
    EndpointSpec(
        id="EP_RSS_CNBC_MARKETS",
        group="新闻 RSS 源",
        name="CNBC 金融市场 RSS",
        kind="url",
        default_value="https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=10000664",
        upstream_target="https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=10000664",
        used_by="news_collector.py",
        note="新闻采集通道 2",
    ),
    EndpointSpec(
        id="EP_RSS_CNBC_WORLD",
        group="新闻 RSS 源",
        name="CNBC 全球要闻 RSS",
        kind="url",
        default_value="https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100727362",
        upstream_target="https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100727362",
        used_by="news_collector.py",
        note="新闻采集通道 3",
    ),
    EndpointSpec(
        id="EP_RSS_BLOOMBERG_MARKETS",
        group="新闻 RSS 源",
        name="Bloomberg 市场新闻 RSS",
        kind="url",
        default_value="https://feeds.bloomberg.com/markets/news.rss",
        upstream_target="https://feeds.bloomberg.com/markets/news.rss",
        used_by="news_collector.py",
        note="新闻采集通道 4",
    ),
    EndpointSpec(
        id="EP_RSS_BLOOMBERG_ECONOMY",
        group="新闻 RSS 源",
        name="Bloomberg 宏观经济 RSS",
        kind="url",
        default_value="https://feeds.bloomberg.com/economics/news.rss",
        upstream_target="https://feeds.bloomberg.com/economics/news.rss",
        used_by="news_collector.py",
        note="新闻采集通道 5",
    ),
    # ── 9. 网络代理与开关 ──
    EndpointSpec(
        id="GLOBAL_PROXY",
        group="网络代理与扩展",
        name="全局境外代理 (如 http://127.0.0.1:7890)",
        kind="proxy",
        default_value="",
        upstream_target="",
        used_by="全境外数据源 / 德央行 / Yahoo / FRED",
        note="留空自动探测本机端口/系统代理/直连；如本地代理已关请清空以提速",
        test_source_id="network",
    ),
    EndpointSpec(
        id="YAHOO_PROXY",
        group="网络代理与扩展",
        name="Yahoo Finance 专用代理 (可选)",
        kind="proxy",
        default_value="",
        upstream_target="",
        used_by="global_market_collector.py / rate_expectations.py",
        note="优先级高于全局代理",
        test_source_id="yfinance",
    ),
    EndpointSpec(
        id="AKSHARE_ENABLED",
        group="网络代理与扩展",
        name="AkShare 启用开关 (true/false)",
        kind="switch",
        default_value="true",
        upstream_target="",
        used_by="china_market_collector.py",
        note="是否启用 AkShare 免费数据源",
        test_source_id="akshare",
    ),
    EndpointSpec(
        id="CUSTOM_SOURCE_URL",
        group="网络代理与扩展",
        name="自定义扩展数据源 URL (可选)",
        kind="url",
        default_value="",
        upstream_target="",
        used_by="自定义扩展",
        note="用于测试和接入自定义数据接口",
        test_source_id="custom",
    ),
)

ENDPOINT_BY_ID: dict[str, EndpointSpec] = {ep.id: ep for ep in ENDPOINT_CATALOG}
ENDPOINT_DEFAULTS: dict[str, str] = {ep.id: ep.default_value for ep in ENDPOINT_CATALOG}
ENDPOINT_GROUPS: tuple[str, ...] = tuple(dict.fromkeys(ep.group for ep in ENDPOINT_CATALOG))


def _effective_value(spec: EndpointSpec, cfg: dict[str, Any] | None = None) -> str:
    if cfg is not None and spec.id in cfg:
        raw = cfg.get(spec.id)
        val = "" if raw is None else str(raw).strip()
    else:
        val = os.environ.get(spec.id, "").strip()
    if val:
        if spec.id == "EP_ECB_HICP_URL" and val.rstrip("/") == spec.upstream_target.rstrip("/"):
            return spec.default_value
        return val
    # Allow explicit empty for clearable keys (empty default)
    if spec.default_value == "":
        return ""
    return spec.default_value


def list_all_endpoints(cfg: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Return every editable endpoint with current effective value, defaults, and modification flag."""
    if cfg is None:
        from ia_desktop.core.config import load_data_source_config

        cfg = load_data_source_config()
    rows: list[dict[str, Any]] = []
    for spec in ENDPOINT_CATALOG:
        val = _effective_value(spec, cfg)
        rows.append({
            "id": spec.id,
            "group": spec.group,
            "name": spec.name,
            "kind": spec.kind,
            "value": val,
            "default_value": spec.default_value,
            "upstream_target": spec.upstream_target,
            "used_by": spec.used_by,
            "note": spec.note,
            "test_source_id": spec.test_source_id,
            "is_modified": val != spec.default_value,
        })
    return rows


def get_url_rewrite_rules(cfg: dict[str, Any] | None = None) -> list[tuple[str, str]]:
    """Return ``(upstream_url, override_url)`` pairs sorted longest-source-first for active HTTP URL overrides."""
    rules: list[tuple[str, str]] = []
    for spec in ENDPOINT_CATALOG:
        if spec.kind != "url" or not spec.upstream_target:
            continue
        val = _effective_value(spec, cfg)
        if not val or not val.lower().startswith(("http://", "https://")):
            continue
        src = spec.upstream_target.strip()
        dst = val.strip()
        if dst != src:
            rules.append((src, dst))
    rules.sort(key=lambda pair: len(pair[0]), reverse=True)
    return rules


def rewrite_endpoint_url(url: str, cfg: dict[str, Any] | None = None) -> str:
    """Rewrite an upstream HTTP(S) URL when the user customized that endpoint in the GUI/config."""
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return url
    rules = get_url_rewrite_rules(cfg)
    if not rules:
        return url
    for src, dst in rules:
        if url == src:
            return dst
        src_clean = src.rstrip("/")
        if url.startswith(src_clean + "/") or url.startswith(src_clean + "?"):
            return dst.rstrip("/") + url[len(src_clean):]
    return url


def get_akshare_function_map(cfg: dict[str, Any] | None = None) -> dict[str, str]:
    """Return ``{upstream_ak_name: target_ak_name}`` combining AkShare 1.20.x renames and user overrides."""
    mapping: dict[str, str] = {}
    for spec in ENDPOINT_CATALOG:
        if spec.kind != "akshare" or not spec.upstream_target:
            continue
        target = _effective_value(spec, cfg)
        if target:
            mapping[spec.upstream_target] = target
    return mapping


def test_single_endpoint(endpoint_id: str, value_override: str | None = None) -> dict[str, Any]:
    """Verify a single editable endpoint (URL probe, AkShare callable check, or specialized source tester)."""
    spec = ENDPOINT_BY_ID.get(endpoint_id)
    if spec is None:
        return {"id": endpoint_id, "ok": False, "status": 404, "message": f"未知接口 ID: {endpoint_id}"}

    from ia_desktop.core.config import load_data_source_config
    from ia_desktop.net import transport

    cfg = load_data_source_config()
    val = value_override.strip() if value_override is not None else _effective_value(spec, cfg)

    if spec.test_source_id in ("fuyao", "ths_public", "tencent_cn", "sina_cn", "em_datacenter"):
        eff_cfg = dict(cfg)
        if value_override is not None:
            eff_cfg[spec.id] = val
        if spec.test_source_id == "fuyao":
            from ia_desktop.sources.fuyao import test_fuyao

            return test_fuyao(eff_cfg)
        if spec.test_source_id == "ths_public":
            from ia_desktop.sources.cn_index_fallback import test_ths_public

            return test_ths_public(eff_cfg)
        if spec.test_source_id == "tencent_cn":
            from ia_desktop.sources.cn_index_fallback import test_tencent_cn_index

            return test_tencent_cn_index(eff_cfg)
        if spec.test_source_id == "sina_cn":
            from ia_desktop.sources.cn_index_fallback import test_sina_cn_index

            return test_sina_cn_index(eff_cfg)
        from ia_desktop.sources.cn_datacenter import test_em_datacenter

        return test_em_datacenter(eff_cfg)

    if spec.test_source_id and (
        spec.kind in ("secret", "proxy", "switch")
        or val == spec.default_value
    ):
        from ia_desktop.sources.tester import test_data_source

        return test_data_source(spec.test_source_id)

    if spec.kind == "akshare":
        if not val:
            return {"id": spec.id, "ok": False, "status": 400, "message": "AkShare 接口函数名不能为空"}
        from ia_desktop.core.compat import apply_akshare_compat, patch_pyarrow_compat

        patch_pyarrow_compat()
        try:
            import akshare as ak  # type: ignore

            apply_akshare_compat(ak)
            fn = getattr(ak, val, None)
            if not callable(fn):
                return {
                    "id": spec.id,
                    "ok": False,
                    "status": 404,
                    "message": f"AkShare ({getattr(ak, '__version__', '?')}) 中未找到可调用函数 ak.{val}",
                }
            sig = ""
            try:
                sig = str(inspect.signature(fn))
            except Exception:
                sig = "(...)"
            extra = ""
            if val in ("stock_market_pe_lg", "index_hk_daily_sina", "stock_hk_index_daily_sina"):
                try:
                    from py_mini_racer import MiniRacer  # type: ignore

                    if MiniRacer().eval("1+1") == 2:
                        extra = " | py_mini_racer V8 引擎就绪"
                except Exception as exc:
                    return {
                        "id": spec.id,
                        "ok": False,
                        "status": 500,
                        "message": f"ak.{val}{sig} 存在，但依赖 py_mini_racer 加载失败: {exc}",
                    }
            return {
                "id": spec.id,
                "ok": True,
                "status": 200,
                "message": f"OK — AkShare {getattr(ak, '__version__', '')} 已解析 ak.{val}{sig} (上游调用 {spec.upstream_target} 自动路由){extra}",
            }
        except Exception as exc:
            return {"id": spec.id, "ok": False, "status": 500, "message": f"AkShare 检测失败: {exc}"}

    if spec.kind == "url":
        if not val:
            return {"id": spec.id, "ok": True, "status": 200, "message": "未配置自定义 URL (可选)"}
        if not val.lower().startswith(("http://", "https://")):
            return {"id": spec.id, "ok": False, "status": 400, "message": f"URL 格式非法（需以 http:// 或 https:// 开头）: {val}"}
        probe_url = val
        if spec.id == "EP_YAHOO_BASE":
            probe_url = val.rstrip("/") + "/v8/finance/chart/%5EGSPC?interval=1d&range=5d"
        elif spec.id == "EP_TENCENT_HK_KLINE":
            probe_url = val + ("&" if "?" in val else "?") + "param=hkHSI,day,,,5,qfq"
        elif spec.id == "EP_FINNHUB_BASE":
            key = str(cfg.get("FINNHUB_API_KEY") or "").strip()
            if not key:
                return {"id": spec.id, "ok": True, "status": 200, "message": f"OK — 地址有效 ({val})，未配置 FINNHUB_API_KEY 时按可选增强源处理"}
            probe_url = val.rstrip("/") + f"/quote?symbol=SPY&token={key}"
        elif spec.id == "FED_ENDPOINT" and "id=" not in val:
            probe_url = val + ("&" if "?" in val else "?") + "id=DFF&cosd=2026-01-01"
        elif spec.id == "ECB_EUROSTAT_ENDPOINT" and "/FM/" not in val:
            probe_url = val.rstrip("/") + "/FM/B.U2.EUR.4F.KR.DFR.LEV?format=csvdata&lastNObservations=1"
        elif spec.id == "HKMA_ENDPOINT" and "/monthly-statistical-bulletin" not in val:
            probe_url = val.rstrip("/") + "/daily-monetary-statistics/daily-figures-interbank-liquidity?pagesize=1"
        elif spec.id == "BIS_ENDPOINT" and "/WS_" not in val:
            probe_url = val.rstrip("/") + "/WS_CBPOL/M.US?lastNObservations=1&format=csv"
        elif spec.id == "EP_MOFCOM_SHRZGM":
            ok, code, msg = transport.probe_http(probe_url, headers={"User-Agent": transport.APP_UA})
            if not ok and code == 405:
                return {"id": spec.id, "ok": True, "status": 200, "message": f"OK (POST 接口可达: {val})"}
            return {"id": spec.id, "ok": ok, "status": code, "message": msg}
        headers = {"User-Agent": transport.APP_UA}
        if "sinajs.cn" in probe_url:
            headers["Referer"] = "https://finance.sina.com.cn"
        ok, code, msg = transport.probe_http(probe_url, headers=headers)
        return {"id": spec.id, "ok": ok, "status": code, "message": f"{msg} | 目标: {val}"}

    return {"id": spec.id, "ok": True, "status": 200, "message": f"当前值: {val or '(空)'}"}
