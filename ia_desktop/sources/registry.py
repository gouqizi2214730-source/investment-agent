"""Data source metadata, collector groups, and indicator-to-source registry mapping."""
from __future__ import annotations

from typing import Any

from ia_desktop.core import config as cfg_mod
from ia_desktop.core.paths import metric_registry_path
from ia_desktop.core.storage import read_json_file

COLLECTOR_GROUPS: dict[str, dict[str, Any]] = {
    "all": {"label": "全部数据源 (五大央行全维度 + 全球/A股港股/美欧日宏观)"},
    "central_banks": {"label": "五大央行与国际组织实时全量数据 (HKMA/BOJ/Fed/ECB/BIS/IMF/Eurostat)"},
    "us_macro": {"label": "美国美联储与实体经济 (macro_collector + rate_expectations)"},
    "cn_hk": {"label": "中国A股/港股与香港金管局 (china_market_collector + HKMA)"},
    "jp_ea": {"label": "日本央行/财务省与欧洲央行/欧盟统计局 (japan + jp + ea)"},
    "global": {"label": "全球跨资产市场与 Shiller 估值 (global + shiller)"},
}

CENTRAL_BANK_INDICATOR_CATALOG: list[dict[str, str]] = [
    # HKMA 香港金管局 (14项)
    {"id": "HKMA_BASE_RATE", "name": "香港金管局贴现窗基本利率 (Base Rate)", "region": "HK", "primary": "HKMA 香港金管局 API", "fallback": "daily-figures-interbank-liquidity", "status": "active"},
    {"id": "HKMA_HIBOR_ON", "name": "香港隔夜 HIBOR 定盘利率", "region": "HK", "primary": "HKMA 香港金管局 API", "fallback": "er-ir/hk-interbank-ir-daily", "status": "active"},
    {"id": "HKMA_HIBOR_1M", "name": "香港 1 个月 HIBOR 定盘利率", "region": "HK", "primary": "HKMA 香港金管局 API", "fallback": "er-ir/hk-interbank-ir-daily", "status": "active"},
    {"id": "HKMA_HIBOR_3M", "name": "香港 3 个月 HIBOR 定盘利率", "region": "HK", "primary": "HKMA 香港金管局 API", "fallback": "er-ir/hk-interbank-ir-daily", "status": "active"},
    {"id": "HKMA_HIBOR_12M", "name": "香港 12 个月 HIBOR 定盘利率", "region": "HK", "primary": "HKMA 香港金管局 API", "fallback": "er-ir/hk-interbank-ir-daily", "status": "active"},
    {"id": "HKMA_USDHKD", "name": "美元兑港元汇率 (USD/HKD)", "region": "HK", "primary": "HKMA 香港金管局 API", "fallback": "er-ir/er-eeri-daily", "status": "active"},
    {"id": "HKMA_CNYHKD", "name": "人民币兑港元汇率 (CNY/HKD)", "region": "HK", "primary": "HKMA 香港金管局 API", "fallback": "er-ir/er-eeri-daily", "status": "active"},
    {"id": "HKMA_EERI", "name": "香港港汇贸易加权名义有效汇率指数 (EERI)", "region": "HK", "primary": "HKMA 香港金管局 API", "fallback": "er-ir/er-eeri-daily", "status": "active"},
    {"id": "HKMA_AGGR_BAL", "name": "香港银行体系总结余 (Aggregate Balance)", "region": "HK", "primary": "HKMA 香港金管局 API", "fallback": "daily-figures-monetary-base", "status": "active"},
    {"id": "HKMA_MONETARY_BASE", "name": "香港港元货币基础总额 (Monetary Base)", "region": "HK", "primary": "HKMA 香港金管局 API", "fallback": "daily-figures-monetary-base", "status": "active"},
    {"id": "HKMA_EFBN_OUTSTANDING", "name": "香港未偿还外汇基金票据及债券总额", "region": "HK", "primary": "HKMA 香港金管局 API", "fallback": "daily-figures-monetary-base", "status": "active"},
    {"id": "HKMA_DEPOSITS_TOTAL", "name": "香港认可机构客户存款总额 (港元+外币)", "region": "HK", "primary": "HKMA 香港金管局 API", "fallback": "customer-deposits-by-type-hkd-fc", "status": "active"},
    {"id": "HKMA_MORTGAGE_OUTSTANDING", "name": "香港未偿还住宅按揭贷款总额", "region": "HK", "primary": "HKMA 香港金管局 API", "fallback": "residential-mortgage-survey", "status": "active"},
    {"id": "HKMA_MORTGAGE_DELINQUENCY", "name": "香港住宅按揭贷款拖欠比率", "region": "HK", "primary": "HKMA 香港金管局 API", "fallback": "residential-mortgage-survey", "status": "active"},
    # BOJ 日本央行 & 财务省 (12项)
    {"id": "BOJ_CALL_RATE", "name": "日本央行无担保隔夜拆借利率 (TONA)", "region": "JP", "primary": "BOJ 日本央行 API", "fallback": "IRSTCI01JPM156N", "status": "active"},
    {"id": "BOJ_JGB_2Y", "name": "日本 2 年期国债收益率 (JGB 2Y)", "region": "JP", "primary": "BOJ / 日本财务省 MOF", "fallback": "jgbcme.csv (2Y)", "status": "active"},
    {"id": "BOJ_JGB_10Y", "name": "日本 10 年期国债收益率 (JGB 10Y)", "region": "JP", "primary": "BOJ / 日本财务省 MOF", "fallback": "jgbcme.csv (10Y)", "status": "active"},
    {"id": "BOJ_JGB_30Y", "name": "日本 30 年期国债收益率 (JGB 30Y)", "region": "JP", "primary": "BOJ / 日本财务省 MOF", "fallback": "jgbcme.csv (30Y)", "status": "active"},
    {"id": "BOJ_TOTAL_ASSETS", "name": "日本央行总资产 / 货币基础规模", "region": "JP", "primary": "BOJ 日本央行 API", "fallback": "JPNASSETS", "status": "active"},
    {"id": "BOJ_TANKAN_BCI", "name": "日本企业短观景气信心指数 (TANKAN/BCI)", "region": "JP", "primary": "BOJ 日本央行 / OECD", "fallback": "CSCICP03JPM665S", "status": "active"},
    {"id": "BOJ_USDJPY", "name": "美元兑日元即期汇率 (USD/JPY)", "region": "JP", "primary": "BOJ 日本央行", "fallback": "DEXJPUS", "status": "active"},
    {"id": "BOJ_REAL_GDP", "name": "日本实际国内生产总值 (Real GDP)", "region": "JP", "primary": "BOJ / 日本内阁府", "fallback": "JPNRGDPEXP", "status": "active"},
    {"id": "BOJ_CPI_INDEX", "name": "日本全国消费者物价指数 (CPI)", "region": "JP", "primary": "BOJ / 日本总务省统计局", "fallback": "JPNCPIALLMINMEI", "status": "active"},
    {"id": "BOJ_UNEMPLOYMENT", "name": "日本全国失业率", "region": "JP", "primary": "BOJ / 日本统计局", "fallback": "LRUN64TTJPM156S", "status": "active"},
    {"id": "BOJ_IND_PROD", "name": "日本工业生产总指数", "region": "JP", "primary": "BOJ / 经产省", "fallback": "JPNPROINDMISMEI", "status": "active"},
    {"id": "BOJ_EXPORTS", "name": "日本商品出口总额", "region": "JP", "primary": "BOJ / 财务省贸易统计", "fallback": "XTEXVA01JPM667S", "status": "active"},
    # Federal Reserve 美国美联储 (22项)
    {"id": "FED_EFFR", "name": "美联储有效联邦基金利率 (EFFR)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "DFF", "status": "active"},
    {"id": "FED_SOFR", "name": "美国担保隔夜融资利率 (SOFR)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "SOFR", "status": "active"},
    {"id": "FED_UST_2Y", "name": "美国 2 年期国债收益率 (UST 2Y)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "DGS2", "status": "active"},
    {"id": "FED_UST_10Y", "name": "美国 10 年期国债收益率 (UST 10Y)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "DGS10", "status": "active"},
    {"id": "FED_UST_30Y", "name": "美国 30 年期国债收益率 (UST 30Y)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "DGS30", "status": "active"},
    {"id": "FED_CURVE_10Y2Y", "name": "美债 10Y-2Y 收益率曲线斜率", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "T10Y2Y", "status": "active"},
    {"id": "FED_TIPS_10Y", "name": "美国 10 年期实际利率 (TIPS 10Y)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "DFII10", "status": "active"},
    {"id": "FED_BEI_10Y", "name": "美国 10 年期盈亏平衡通胀率 (BEI 10Y)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "T10YIE", "status": "active"},
    {"id": "FED_M2_SL", "name": "美国 M2 广义货币供应量", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "M2SL", "status": "active"},
    {"id": "FED_WALCL", "name": "美联储资产负债表总资产 (H.4.1 WALCL)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "WALCL", "status": "active"},
    {"id": "FED_RRP", "name": "美联储隔夜逆回购规模 (ON RRP)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "RRPONTSYD", "status": "active"},
    {"id": "FED_TGA", "name": "美国财政部一般账户余额 (TGA)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "WTREGEN", "status": "active"},
    {"id": "FED_RESERVES", "name": "美国银行体系准备金总额 (WRESBAL)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "WRESBAL", "status": "active"},
    {"id": "FED_HY_OAS", "name": "美国高收益债信用利差 (HY OAS)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "BAMLH0A0HYM2", "status": "active"},
    {"id": "FED_IG_OAS", "name": "美国投资级企业债信用利差 (IG OAS)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "BAMLC0A0CM", "status": "active"},
    {"id": "FED_NFCI", "name": "芝加哥联储国家金融条件指数 (NFCI)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "NFCI", "status": "active"},
    {"id": "FED_CORE_PCE", "name": "美国核心 PCE 物价指数 (美联储首选通胀锚)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "PCEPILFE", "status": "active"},
    {"id": "FED_CPI", "name": "美国全城市消费者物价指数 (CPI)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "CPIAUCSL", "status": "active"},
    {"id": "FED_REAL_GDP", "name": "美国实际国内生产总值 (Real GDP)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "GDPC1", "status": "active"},
    {"id": "FED_UNRATE", "name": "美国全国失业率 (U-3)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "UNRATE", "status": "active"},
    {"id": "FED_NFP", "name": "美国非农就业总人数 (NFP)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "PAYEMS", "status": "active"},
    {"id": "FED_CASE_SHILLER", "name": "标普 Case-Shiller 全美房价指数", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "CSUSHPINSA", "status": "active"},
    # ECB 欧洲央行 & Eurostat (11项)
    {"id": "ECB_DFR_RATE", "name": "欧洲央行存款便利利率 (DFR)", "region": "EA", "primary": "ECB 欧洲央行 API", "fallback": "ECBDFR", "status": "active"},
    {"id": "ECB_MRO_RATE", "name": "欧洲央行主要再融资利率 (MRO)", "region": "EA", "primary": "ECB 欧洲央行 API", "fallback": "ECBMRRFR", "status": "active"},
    {"id": "ECB_LONG_YIELD", "name": "欧元区 10 年期公债基准收益率", "region": "EA", "primary": "ECB 欧洲央行 API", "fallback": "IRLTLT01EZM156N", "status": "active"},
    {"id": "ECB_EURUSD", "name": "欧元兑美元汇率 (EUR/USD)", "region": "EA", "primary": "ECB 欧洲央行 API", "fallback": "DEXUSEU", "status": "active"},
    {"id": "ECB_M3_SUPPLY", "name": "欧元区 M3 广义货币供应量", "region": "EA", "primary": "ECB 欧洲央行 API", "fallback": "MABMM301EZM189S", "status": "active"},
    {"id": "ECB_TOTAL_ASSETS", "name": "欧元体系合并资产负债表总额", "region": "EA", "primary": "ECB 欧洲央行 API", "fallback": "ECBASSETSW", "status": "active"},
    {"id": "EUROSTAT_HICP_YOY", "name": "欧元区 HICP 调和CPI同比通胀率", "region": "EA", "primary": "Eurostat 欧盟统计局 API", "fallback": "prc_hicp_manr", "status": "active"},
    {"id": "ECB_HICP_INDEX", "name": "欧元区 HICP 调和消费者物价总指数", "region": "EA", "primary": "ECB 欧洲央行 API", "fallback": "CP0000EZ19M086NEST", "status": "active"},
    {"id": "ECB_REAL_GDP", "name": "欧元区实际国内生产总值 (Real GDP)", "region": "EA", "primary": "ECB 欧洲央行 API", "fallback": "CLVMNACSCAB1GQEA19", "status": "active"},
    {"id": "ECB_UNRATE", "name": "欧元区调和失业率", "region": "EA", "primary": "ECB 欧洲央行 API", "fallback": "LRHUTTTTEZM156S", "status": "active"},
    {"id": "ECB_INDPRO", "name": "欧元区工业生产指数同比增速", "region": "EA", "primary": "ECB 欧洲央行 API", "fallback": "EA19PRINTO01GYSAM", "status": "active"},
    # BIS 国际清算银行 & IMF (18项)
    {"id": "BIS_CBPOL_US", "name": "BIS 美国央行政策利率", "region": "US", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_CBPOL (M.US)", "status": "active"},
    {"id": "BIS_CBPOL_XM", "name": "BIS 欧元区央行政策利率", "region": "EA", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_CBPOL (M.XM)", "status": "active"},
    {"id": "BIS_CBPOL_JP", "name": "BIS 日本央行政策利率", "region": "JP", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_CBPOL (M.JP)", "status": "active"},
    {"id": "BIS_CBPOL_CN", "name": "BIS 中国央行政策利率", "region": "CN", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_CBPOL (M.CN)", "status": "active"},
    {"id": "BIS_REER_US", "name": "BIS 美元实际有效汇率指数 (REER)", "region": "US", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_EER (M.R.B.US)", "status": "active"},
    {"id": "BIS_REER_XM", "name": "BIS 欧元实际有效汇率指数 (REER)", "region": "EA", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_EER (M.R.B.XM)", "status": "active"},
    {"id": "BIS_REER_JP", "name": "BIS 日元实际有效汇率指数 (REER)", "region": "JP", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_EER (M.R.B.JP)", "status": "active"},
    {"id": "BIS_REER_CN", "name": "BIS 人民币实际有效汇率指数 (REER)", "region": "CN", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_EER (M.R.B.CN)", "status": "active"},
    {"id": "BIS_REER_HK", "name": "BIS 港元实际有效汇率指数 (REER)", "region": "HK", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_EER (M.R.B.HK)", "status": "active"},
    {"id": "BIS_CREDIT_GDP_US", "name": "BIS 美国私营部门总信贷/GDP 比率", "region": "US", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_TC (Q.US.P)", "status": "active"},
    {"id": "BIS_CREDIT_GDP_CN", "name": "BIS 中国私营部门总信贷/GDP 比率", "region": "CN", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_TC (Q.CN.P)", "status": "active"},
    {"id": "BIS_CREDIT_GDP_HK", "name": "BIS 中国香港私营部门总信贷/GDP 比率", "region": "HK", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_TC (Q.HK.P)", "status": "active"},
    {"id": "BIS_PROP_US", "name": "BIS 美国实际住宅房地产价格指数", "region": "US", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_SPP (Q.US.R.628)", "status": "active"},
    {"id": "BIS_PROP_CN", "name": "BIS 中国实际住宅房地产价格指数", "region": "CN", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_SPP (Q.CN.R.628)", "status": "active"},
    {"id": "BIS_PROP_HK", "name": "BIS 中国香港实际住宅房地产价格指数", "region": "HK", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_SPP (Q.HK.R.628)", "status": "active"},
    {"id": "BIS_DSR_US", "name": "BIS 美国私营非金融部门偿债率 (DSR)", "region": "US", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_DSR (Q.US.P)", "status": "active"},
    {"id": "BIS_DSR_CN", "name": "BIS 中国私营非金融部门偿债率 (DSR)", "region": "CN", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_DSR (Q.CN.P)", "status": "active"},
    {"id": "BIS_DSR_HK", "name": "BIS 中国香港私营非金融部门偿债率 (DSR)", "region": "HK", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_DSR (Q.HK.P)", "status": "active"},
]


def list_data_sources() -> list[dict[str, Any]]:
    """Return metadata for supported desktop data sources."""
    cfg = cfg_mod.load_data_source_config()
    return [
        {"id": "hkma", "name": "HKMA 香港金管局 (港元利率/汇率/总结余/存款/按揭)", "configured": True, "base_url": cfg.get("HKMA_ENDPOINT")},
        {"id": "boj", "name": "BOJ 日本央行 (日元利率/JGB曲线/总资产/TANKAN/GDP/CPI)", "configured": True, "base_url": cfg.get("BOJ_ENDPOINT")},
        {"id": "boj_estat", "name": "日本财务省 MOF / 统计局 (JGB实时国债收益率曲线)", "configured": True, "base_url": cfg.get("BOJ_ESTAT_ENDPOINT")},
        {"id": "fed", "name": "Federal Reserve 美国美联储 (利率/M2/H.4.1/通胀/就业/GDP)", "configured": True, "base_url": cfg.get("FED_ENDPOINT")},
        {"id": "fred", "name": "FRED 宏观数据库 (支持免Key公开通道 + API Key双模式)", "configured": True, "base_url": cfg.get("FRED_BASE_URL")},
        {"id": "ecb", "name": "European Central Bank 欧洲央行 (欧元利率/M3/总资产/HICP/GDP)", "configured": True, "base_url": cfg.get("ECB_EUROSTAT_ENDPOINT")},
        {"id": "eurostat", "name": "Eurostat 欧盟统计局 (欧元区 HICP 通胀与宏观统计 JSON-stat)", "configured": True, "base_url": cfg.get("EUROSTAT_BASE_URL")},
        {"id": "bis", "name": "BIS 国际清算银行 (政策利率/REER/信贷杠杆率/房价指数/偿债率)", "configured": True, "base_url": cfg.get("BIS_ENDPOINT")},
        {"id": "imf", "name": "IMF 国际货币基金组织 (WEO DataMapper 全球宏观增长预测)", "configured": True, "base_url": cfg.get("IMF_BASE_URL")},
        {"id": "worldbank", "name": "World Bank 世界银行 (全球主要经济体宏观增长与结构指标)", "configured": True, "base_url": cfg.get("WORLDBANK_BASE_URL")},
        {"id": "akshare", "name": "AkShare (中国央行LPR/SHIBOR/社融/A股/港股免密钥通道)", "configured": str(cfg.get("AKSHARE_ENABLED", "true")).lower() == "true", "base_url": "akshare://cn-hk-macro"},
        {"id": "fuyao", "name": "同花顺扶摇 API (1次批量拉齐6大A股指数与成交额，单Key免换票)", "configured": bool(cfg.get("FUYAO_API_KEY")), "base_url": cfg.get("EP_FUYAO_BASE") or "https://fuyao.aicubes.cn"},
        {"id": "yfinance", "name": "Yahoo Finance (全球股指/大宗商品/跨市场汇率/美债期货)", "configured": str(cfg.get("YFINANCE_ENABLED", "true")).lower() == "true", "base_url": "https://query1.finance.yahoo.com"},
        {"id": "tushare", "name": "Tushare Pro (中国金融终端，未配Token时自动由扶摇/同花顺/腾讯/东财承接)", "configured": bool(cfg.get("TUSHARE_TOKEN")), "base_url": "https://api.tushare.pro"},
        {"id": "finnhub", "name": "Finnhub Market API (可选美股与全球新闻增强)", "configured": bool(cfg.get("FINNHUB_API_KEY")), "base_url": "https://finnhub.io/api/v1"},
        {"id": "alphavantage", "name": "Alpha Vantage API (可选外汇与宏观高频增强)", "configured": bool(cfg.get("ALPHAVANTAGE_API_KEY")), "base_url": "https://www.alphavantage.co"},
    ]


def load_metric_registry_summary() -> list[dict[str, Any]]:
    """Combine core central-bank catalog with upstream ``config/metric_registry.json``."""
    rows: list[dict[str, Any]] = list(CENTRAL_BANK_INDICATOR_CATALOG)
    seen = {r["id"] for r in rows}
    reg_path = metric_registry_path(cfg_mod.BASE_DIR)
    data = read_json_file(reg_path, default=None)
    if data is None:
        return rows
    metrics = data.get("metrics", data) if isinstance(data, dict) else data
    if isinstance(metrics, dict):
        for mid, info in metrics.items():
            if mid in seen or not isinstance(info, dict):
                continue
            rows.append({
                "id": mid,
                "name": info.get("display_name") or info.get("name_cn") or info.get("label") or info.get("name") or mid,
                "region": info.get("region") or info.get("economy") or "GLOBAL",
                "primary": info.get("primary_source") or info.get("source") or "FRED/Yahoo",
                "fallback": info.get("fallback_source") or info.get("frequency") or "Cache / Secondary API",
                "status": info.get("status") or "active",
            })
    elif isinstance(metrics, list):
        for info in metrics:
            if not isinstance(info, dict):
                continue
            mid = str(info.get("metric_id") or info.get("id") or "")
            if not mid or mid in seen:
                continue
            seen.add(mid)
            rows.append({
                "id": mid,
                "name": info.get("display_name") or info.get("name_cn") or info.get("name") or mid,
                "region": info.get("economy") or info.get("region") or "GLOBAL",
                "primary": info.get("source") or info.get("primary_source") or "FRED/Yahoo",
                "fallback": info.get("frequency") or info.get("fallback_source") or "daily",
                "status": info.get("status") or "active",
            })
    return rows


def get_registry_source_mapping() -> list[dict[str, Any]]:
    """Return combined central-bank + upstream indicator source mapping for GUI & API."""
    return load_metric_registry_summary()
