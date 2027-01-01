"""Central-bank macro report generator and live cross-border transmission chain monitor."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from ia_desktop.sources.cache import fetch_all_central_banks, load_cached_central_banks


def build_central_bank_analysis_report(cb_data: dict[str, Any] | None = None) -> str:
    """生成五大央行及 BIS/IMF/Eurostat 全维度宏观、货币、通胀、就业、地产与金融稳定深度分析报告"""
    data = cb_data or fetch_all_central_banks(force=False)
    m_raw = data.get("metrics_by_id") or data.get("metrics") or {}
    m = {x.get("id"): x for x in m_raw if isinstance(x, dict)} if isinstance(m_raw, list) else m_raw
    updated = data.get("updated_at", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

    def _v(mid: str, digits: int = 2) -> str:
        item = m.get(mid)
        if not item or item.get("value") is None:
            return "—"
        val = float(item["value"])
        chg = item.get("change")
        unit = item.get("unit", "")
        chg_s = f" ({chg:+.{digits}f})" if isinstance(chg, (int, float)) else ""
        return f"{val:,.{digits}f} {unit}{chg_s} [{item.get('date', '')}]"

    lines = [
        "# 🏦 五大央行与国际组织全维度宏观投研报告 (HKMA · BOJ · Fed · ECB · BIS · IMF · Eurostat)",
        f"> 数据快照更新时间: **{updated}** | 实时覆盖指标总数: **{len(m)} 项** (政策利率 · 收益率曲线 · 央行资产负债表 · 货币供应 · 通胀 CPI/PCE/HICP · 实际 GDP · 就业 · 工业与零售 · 房地产与按揭 · 跨国信贷杠杆率与偿债率)",
        "",
        "## 一、 全球五大央行政策利率、收益率曲线与跨国利差定价",
        f"- **Federal Reserve (美联储)**: EFFR 有效联邦基金利率 = **{_v('FED_EFFR')}** | SOFR 隔夜融资利率 = **{_v('FED_SOFR')}** | 美债 2Y = **{_v('FED_UST_2Y')}** | 美债 10Y = **{_v('FED_UST_10Y')}** | 10Y-2Y 期限利差 = **{_v('FED_CURVE_10Y2Y')}** | 10Y TIPS 实际利率 = **{_v('FED_TIPS_10Y')}**",
        f"- **ECB (欧洲央行)**: DFR 存款便利利率 = **{_v('ECB_DFR_RATE')}** | MRO 主要再融资利率 = **{_v('ECB_MRO_RATE')}** | 欧元区 10Y 公债收益率 = **{_v('ECB_LONG_YIELD')}** | EUR/USD 汇率 = **{_v('ECB_EURUSD', 4)}**",
        f"- **BOJ (日本央行 & 财务省)**: TONA 无担保隔夜拆借利率 = **{_v('BOJ_CALL_RATE', 3)}** | JGB 2Y = **{_v('BOJ_JGB_2Y', 3)}** | JGB 10Y = **{_v('BOJ_JGB_10Y', 3)}** | JGB 30Y = **{_v('BOJ_JGB_30Y', 3)}** | USD/JPY 汇率 = **{_v('BOJ_USDJPY', 2)}**",
        f"- **HKMA (香港金管局)**: 贴现窗基本利率 = **{_v('HKMA_BASE_RATE')}** | 隔夜 HIBOR = **{_v('HKMA_HIBOR_ON')}** | 1M HIBOR = **{_v('HKMA_HIBOR_1M')}** | 3M HIBOR = **{_v('HKMA_HIBOR_3M')}** | USD/HKD 汇率 = **{_v('HKMA_USDHKD', 4)}** | CNY/HKD 汇率 = **{_v('HKMA_CNYHKD', 4)}**",
        f"- **BIS 全球政策利率对标 (WS_CBPOL)**: 美国 **{_v('BIS_CBPOL_US')}** | 欧元区 **{_v('BIS_CBPOL_XM')}** | 日本 **{_v('BIS_CBPOL_JP')}** | 中国 **{_v('BIS_CBPOL_CN')}** | 中国香港 **{_v('BIS_CBPOL_HK')}**",
        "",
        "## 二、 央行资产负债表、货币供应量与银行体系流动性条件",
        f"- **美联储 H.4.1 资产负债表与美元流动性**: 总资产 (WALCL) = **{_v('FED_WALCL', 0)}** | 隔夜逆回购 (ON RRP) = **{_v('FED_RRP', 2)}** | 财政部 TGA 账户 = **{_v('FED_TGA', 0)}** | 银行准备金 (WRESBAL) = **{_v('FED_RESERVES', 0)}** | 美国 M2 = **{_v('FED_M2_SL', 1)}**",
        f"- **欧洲央行欧元体系流动性**: 欧元体系合并总资产 = **{_v('ECB_TOTAL_ASSETS', 0)}** | 欧元区 M3 广义货币 = **{_v('ECB_M3_SUPPLY', 0)}**",
        f"- **日本央行资产负债表**: BOJ 总资产规模 = **{_v('BOJ_TOTAL_ASSETS', 0)}**",
        f"- **香港金管局总结余与银行存贷体系**: 银行体系总结余 = **{_v('HKMA_AGGR_BAL', 0)}** | 货币基础总额 = **{_v('HKMA_MONETARY_BASE', 0)}** | 外汇基金票据及债券 = **{_v('HKMA_EFBN_OUTSTANDING', 0)}** | 认可机构客户存款总额 = **{_v('HKMA_DEPOSITS_TOTAL', 0)}** (港元存款 **{_v('HKMA_DEPOSITS_HKD', 0)}** / 外币存款 **{_v('HKMA_DEPOSITS_FC', 0)}**)",
        "",
        "## 三、 全球通胀轨迹 (CPI / 核心 PCE / 欧元区 HICP) 与盈亏平衡通胀预期",
        f"- **美国通胀锚 (美联储双目标之一)**: 核心 PCE 物价指数 = **{_v('FED_CORE_PCE', 2)}** | 总 PCE = **{_v('FED_PCE', 2)}** | 美国 CPI = **{_v('FED_CPI', 2)}** | 核心 CPI = **{_v('FED_CORE_CPI', 2)}** | 10Y 盈亏平衡通胀预期 (BEI) = **{_v('FED_BEI_10Y', 2)}**",
        f"- **欧元区通胀 (ECB & Eurostat)**: 欧元区 HICP 同比通胀率 = **{_v('EUROSTAT_HICP_YOY', 2)}** | 欧元区 HICP 物价指数 = **{_v('ECB_HICP_INDEX', 2)}**",
        f"- **日本通胀 (BOJ)**: 日本全国 CPI 物价指数 = **{_v('BOJ_CPI_INDEX', 2)}**",
        "",
        "## 四、 实体经济增长 (GDP / 工业生产 / 零售 / TANKAN) 与劳动力市场",
        f"- **美国实体经济与就业**: 实际 GDP (年化) = **{_v('FED_REAL_GDP', 1)}** | 失业率 (U-3) = **{_v('FED_UNRATE', 2)}** | 非农就业人数 (NFP) = **{_v('FED_NFP', 0)}** | 当周初请失业金 (ICSA) = **{_v('FED_ICSA', 0)}** | 工业生产指数 = **{_v('FED_INDPRO', 2)}** | 零售销售额 = **{_v('FED_RSAFS', 0)}**",
        f"- **欧元区实体经济与就业**: 欧元区实际 GDP = **{_v('ECB_REAL_GDP', 0)}** | 欧元区失业率 = **{_v('ECB_UNRATE', 2)}** | 工业生产同比 = **{_v('ECB_INDPRO', 2)}**",
        f"- **日本实体经济与短观景气**: 日本实际 GDP = **{_v('BOJ_REAL_GDP', 1)}** | TANKAN 企业景气信心指数 = **{_v('BOJ_TANKAN_BCI', 2)}** | 日本失业率 = **{_v('BOJ_UNEMPLOYMENT', 2)}** | 日本工业生产指数 = **{_v('BOJ_IND_PROD', 2)}** | 日本商品出口 = **{_v('BOJ_EXPORTS', 0)}**",
        f"- **IMF 全球实际 GDP 增长率预测 (WEO)**: 美国 **{_v('IMF_GDP_GROWTH_US', 2)}** | 中国 **{_v('IMF_GDP_GROWTH_CN', 2)}** | 日本 **{_v('IMF_GDP_GROWTH_JP', 2)}** | 欧元区核心(德国) **{_v('IMF_GDP_GROWTH_EA', 2)}** | 中国香港 **{_v('IMF_GDP_GROWTH_HK', 2)}**",
        "",
        "## 五、 全球房地产周期、居民按揭、宏观杠杆率与金融稳定 (BIS · Fed · HKMA)",
        f"- **美国信用与地产**: 高收益债利差 (HY OAS) = **{_v('FED_HY_OAS', 2)}** | 投资级利差 (IG OAS) = **{_v('FED_IG_OAS', 2)}** | 芝加哥联储金融条件 (NFCI) = **{_v('FED_NFCI', 3)}** | VIX 指数 = **{_v('FED_VIX', 2)}** | Case-Shiller 房价指数 = **{_v('FED_CASE_SHILLER', 2)}** | 新屋开工 = **{_v('FED_HOUST', 0)}**",
        f"- **香港住宅按揭调查 (HKMA)**: 未偿还住宅按揭贷款总额 = **{_v('HKMA_MORTGAGE_OUTSTANDING', 0)}** | 当月新批出按揭额 = **{_v('HKMA_MORTGAGE_NEW_APPROVED', 0)}** | 按揭拖欠比率 = **{_v('HKMA_MORTGAGE_DELINQUENCY', 2)}**",
        f"- **BIS 实际住宅房地产价格指数 (WS_SPP)**: 美国 **{_v('BIS_PROP_US', 1)}** | 欧元区 **{_v('BIS_PROP_XM', 1)}** | 日本 **{_v('BIS_PROP_JP', 1)}** | 中国 **{_v('BIS_PROP_CN', 1)}** | 中国香港 **{_v('BIS_PROP_HK', 1)}**",
        f"- **BIS 非金融私营部门信贷/GDP 杠杆率 (WS_TC)**: 美国 **{_v('BIS_CREDIT_GDP_US', 1)}** | 欧元区 **{_v('BIS_CREDIT_GDP_XM', 1)}** | 日本 **{_v('BIS_CREDIT_GDP_JP', 1)}** | 中国 **{_v('BIS_CREDIT_GDP_CN', 1)}** | 中国香港 **{_v('BIS_CREDIT_GDP_HK', 1)}**",
        f"- **BIS 私营非金融部门偿债率 (WS_DSR)**: 美国 **{_v('BIS_DSR_US', 1)}** | 日本 **{_v('BIS_DSR_JP', 1)}** | 中国 **{_v('BIS_DSR_CN', 1)}** | 中国香港 **{_v('BIS_DSR_HK', 1)}**",
        f"- **BIS 实际有效汇率指数 (WS_EER REER)**: 美元 **{_v('BIS_REER_US', 2)}** | 欧元 **{_v('BIS_REER_XM', 2)}** | 日元 **{_v('BIS_REER_JP', 2)}** | 人民币 **{_v('BIS_REER_CN', 2)}** | 港元 **{_v('BIS_REER_HK', 2)}** (港汇 EERI = **{_v('HKMA_EERI', 2)}**)",
        "",
        "## 六、 跨国央行政策利差与套息交易传导实时诊断",
    ]
    effr = (m.get("FED_EFFR") or {}).get("value")
    hibor_on = (m.get("HKMA_HIBOR_ON") or {}).get("value")
    hibor_1m = (m.get("HKMA_HIBOR_1M") or {}).get("value")
    usdhkd = (m.get("HKMA_USDHKD") or {}).get("value")
    aggr_bal = (m.get("HKMA_AGGR_BAL") or {}).get("value")
    boj_rate = (m.get("BOJ_CALL_RATE") or {}).get("value")
    ecb_dfr = (m.get("ECB_DFR_RATE") or {}).get("value")
    ust10 = (m.get("FED_UST_10Y") or {}).get("value")
    jgb10 = (m.get("BOJ_JGB_10Y") or {}).get("value")

    if effr is not None and hibor_1m is not None:
        hibor_on_s = f"{hibor_on}%" if hibor_on is not None else "—"
        lines.append(
            f"- **美港短端政策利差 (Fed EFFR - 1M HIBOR)**: **{float(effr) - float(hibor_1m):+.2f} 个百分点** (EFFR={effr}%, 1M HIBOR={hibor_1m}%, 隔夜 HIBOR={hibor_on_s})"
        )
    if usdhkd is not None and aggr_bal is not None:
        band_pos = round((float(usdhkd) - 7.75) / (7.85 - 7.75) * 100, 1)
        lines.append(
            f"- **港元联系汇率兑换保证区间位置 (7.75~7.85)**: 当前 USD/HKD=**{usdhkd}** (处于弱方兑换保证区间 **{band_pos}%** 分位)，香港银行体系总结余=**{aggr_bal:,.0f} 百万港元**"
        )
    if effr is not None and boj_rate is not None:
        spread_10y_s = f"{float(ust10) - float(jgb10):+.2f} 个百分点" if (ust10 is not None and jgb10 is not None) else "—"
        lines.append(
            f"- **美日政策利差 (Fed EFFR - BOJ Call Rate)**: **{float(effr) - float(boj_rate):+.2f} 个百分点** | **10Y 美日国债利差 (UST 10Y - JGB 10Y)**: **{spread_10y_s}**"
        )
    if effr is not None and ecb_dfr is not None:
        lines.append(f"- **美欧政策利差 (Fed EFFR - ECB DFR)**: **{float(effr) - float(ecb_dfr):+.2f} 个百分点**")
    return "\n".join(lines)


def build_live_transmission_chains(cb_data: dict[str, Any] | None = None) -> list[dict[str, str]]:
    """构建全球金融传导地图 (Page 3) 的五大央行实时传导链监控表"""
    data = cb_data or load_cached_central_banks()
    m_raw = data.get("metrics_by_id") or data.get("metrics") or {}
    m = {x.get("id"): x for x in m_raw if isinstance(x, dict)} if isinstance(m_raw, list) else m_raw

    def _s(mid: str) -> str:
        it = m.get(mid)
        if not it or it.get("value") is None:
            return "—"
        return f"{it['value']}{it.get('unit', '')}"

    return [
        {
            "pair": "Fed EFFR -> 1M HIBOR -> USD/HKD -> HKMA 总结余 -> 香港按揭与存款",
            "channel": f"联系汇率套息传导 | EFFR={_s('FED_EFFR')} → 1M HIBOR={_s('HKMA_HIBOR_1M')} → USD/HKD={_s('HKMA_USDHKD')} → 总结余={_s('HKMA_AGGR_BAL')}",
            "r": "E1 制度锚定",
            "n": "实时",
            "window": "日频/月频",
            "qb_source": "Fed + HKMA 香港金管局",
            "evidence_level": "E1 强实证支持",
        },
        {
            "pair": "BOJ TONA & JGB 10Y -> 美日10Y利差 -> USD/JPY -> 日本出口与TANKAN短观",
            "channel": f"日元套息与YCC传导 | TONA={_s('BOJ_CALL_RATE')} / JGB10Y={_s('BOJ_JGB_10Y')} → USD/JPY={_s('BOJ_USDJPY')} → TANKAN={_s('BOJ_TANKAN_BCI')}",
            "r": "E1 强相关",
            "n": "实时",
            "window": "日频/季频",
            "qb_source": "BOJ 日本央行 + MOF + Fed",
            "evidence_level": "E1 强实证支持",
        },
        {
            "pair": "Fed WALCL & TGA & ON RRP -> 银行准备金 WRESBAL -> HY/IG OAS & NFCI",
            "channel": f"美元准备金与信用利差传导 | WALCL={_s('FED_WALCL')} / TGA={_s('FED_TGA')} → 准备金={_s('FED_RESERVES')} → HY OAS={_s('FED_HY_OAS')}",
            "r": "E1 流动性主锚",
            "n": "实时",
            "window": "周频/日频",
            "qb_source": "Federal Reserve H.4.1",
            "evidence_level": "E1 强实证支持",
        },
        {
            "pair": "美国核心 PCE / 欧元区 HICP -> 10Y TIPS 实际利率 & ECB DFR -> 房地产与工业产出",
            "channel": f"通胀—实际利率—实体传导 | 核心PCE={_s('FED_CORE_PCE')} / 欧元区HICP={_s('EUROSTAT_HICP_YOY')} → 10Y TIPS={_s('FED_TIPS_10Y')} / ECB DFR={_s('ECB_DFR_RATE')}",
            "r": "E1 宏观主线",
            "n": "实时",
            "window": "月频/日频",
            "qb_source": "Fed + ECB + Eurostat",
            "evidence_level": "E1 强实证支持",
        },
        {
            "pair": "BIS 全球政策利率 (WS_CBPOL) -> 私营部门偿债率 (WS_DSR) -> 实际住宅房价 (WS_SPP)",
            "channel": f"全球金融周期与债务传导 | 偿债率: 美={_s('BIS_DSR_US')}/中={_s('BIS_DSR_CN')}/港={_s('BIS_DSR_HK')} → 房价指数: 美={_s('BIS_PROP_US')}/港={_s('BIS_PROP_HK')}",
            "r": "E1 跨国周期",
            "n": "实时",
            "window": "季频",
            "qb_source": "BIS 国际清算银行 SDMX",
            "evidence_level": "E1 强实证支持",
        },
    ]
