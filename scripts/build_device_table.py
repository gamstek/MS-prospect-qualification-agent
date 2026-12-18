#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从《「国仪量子」产品全册20260424.pdf》构建公司设备表 ``config/device_table/ciqtek_v2026_04.json``。

这是**文档抽取作业脚本**，不是运行时依赖：

1. 读取仓库根目录的产品册 PDF（86 页，版本 V-2026.04），用 pypdf 逐页 ``extract_text()``；
2. 按本文件内维护的「产品行整理规则表」（产品标题、页码、参数表人工整理结果）输出型号行；
3. 只写文档明示的能力/参数；接口、SDK 授权、数据部署、已验证联接等未披露项留空数组，
   并在 ``limitations`` 记「待核」，禁止按品牌或标准名补推；
4. 对页码、版本、锚点做校验，避免 PDF 换版后静默输出过期内容；
5. 输出不含时间戳等易变字段，重跑结果幂等（可用 ``--check`` 校验已提交文件）。

用法::

    python scripts/build_device_table.py            # 重新生成 JSON（幂等）
    python scripts/build_device_table.py --check    # 只校验已提交 JSON 与重新生成结果一致

pypdf 只允许出现在构建脚本中（见 docs/CONTRACTS.md §0）；优先使用仓库 ``.tools/pylibs``
内的 pypdf，缺失时回退到当前解释器已安装的 pypdf。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PDF_PATH = ROOT / "「国仪量子」产品全册20260424.pdf"
OUT_PATH = ROOT / "config" / "device_table" / "ciqtek_v2026_04.json"
PYLIBS = ROOT / ".tools" / "pylibs"

DOC_VERSION = "V-2026.04"
VENDOR = "国仪量子技术（合肥）股份有限公司"
SOURCE_DOCUMENT = "「国仪量子」产品全册20260424.pdf"
PUBLISHED_DATE = "2026-04-24"
EXPECTED_PAGE_COUNT = 86
# 产品册脚注页码（如“56”）= PDF 物理页序（如 59）- 3；见 docs/DEVICE_TABLE.md。
PRINTED_PAGE_OFFSET = 3

UNKNOWN_INTERFACE = "接口/授权/数据部署/已验证联接：文档未披露，待核（集成分 4/5 不可评）"
SDK_PARTIAL = "SDK 版本、授权方式、控制协议与数据部署：文档未披露，无已验证联接，待核（集成分 4/5 不可评）"

KNOWN_GAPS = [
    "产品册未披露任何产品的接口协议及版本、SDK 授权、数据驻留/部署方式与已验证联接记录；"
    "按技术设计 §6.1 与业务设计 §6 的门槛，集成可行性 4/5 档不可评，最多按客户侧证据评至 3 档。",
    "部分页面为图片版式，pypdf 未抽取到参数文本（如 TH-F120 p55、高压 NV 显微镜 p20-21、"
    "宽场 NV 核心指标、量子钻石单自旋谱仪核心指标、XRD5000 技术参数 p58、F-Sorb 2400CE、"
    "G-DenPyc 3900M、金刚石量子计算教学机、WSD001 等）；相关内容记「待核」，不补推。",
    "同系列多型号共用一张参数表时，只记录可明确归属到型号的数值；合并单元格对应关系未逐项"
    "核对者不写入 rows。",
    "产品册不包含售价、交付周期、售后条款、配件清单与软件版本；不得据此报价或承诺交付。",
]


# --------------------------------------------------------------------------- #
# 产品行整理规则表（人工整理；页码为产品册脚注页码）
#   每条规则的 anchors 必须能在对应 PDF 页抽取文本（去空白后）命中，否则构建失败。
# --------------------------------------------------------------------------- #
def _unknown_interface() -> list[str]:
    return [UNKNOWN_INTERFACE]


PRODUCT_ROWS: list[dict] = [
    # ------------------------------ 自旋共振系列 ------------------------------ #
    {
        "product_line": "自旋共振系列",
        "model": "CAN400/CAN600",
        "product_name": "新一代智能化液体核磁共振波谱仪",
        "printed_pages": (2, 4),
        "pdf_pages": (5, 7),
        "anchors": [
            "CAN 系列是国仪量子打造的新一代智能化液体核磁共振波谱仪",
            "Qspin 全功能核磁实验软件",
            "CAN600 磁场强度：14.09 T",
        ],
        "capabilities": [
            "覆盖 CAN400（400 MHz）与 CAN600（600 MHz）两个型号（文档明示）",
            "CAN400 磁场强度 9.39 T，CAN600 磁场强度 14.09 T；室温腔直径 54 mm（文档明示）",
            "标配 5 mm 液体双共振探头，宽带多核检测，支持高精度自动调谐，适配 54 mm 标准磁体并支持探头定制（文档明示）",
            "频率分辨率 ≤0.0001 Hz、时间分辨率 ≤4 ns、采样速度 ≥250 MS/s、最大采样谱宽 ≥20 MHz（文档明示）",
            "自动进样器 SampleCS72：72 位样品盘、秒级快速换样，支持实验过程中预置下一个样品（文档明示）",
            "实时监控液氮/液氦液位、样品及匀场线圈温度；支持自动进样器运行模式（文档明示）",
        ],
        "sample_forms": ["液体样品"],
        "carriers": ["72 位自动进样器样品盘（SampleCS72）"],
        "interfaces": [],
        "software": ["Qspin 全功能核磁实验软件", "移动端便捷管理系统", "AI-NMR 智能助手"],
        "deployment": [],
        "limitations": _unknown_interface() + ["探头型号、通道扩展与数据格式清单未逐项披露，待核"],
        "notes": "文档明示能力来自 p2-4；具体核磁管规格未单列，待核。",
    },
    {
        "product_line": "自旋共振系列",
        "model": "EPR200M",
        "product_name": "台式电子顺磁共振波谱仪",
        "printed_pages": (5, 6),
        "pdf_pages": (8, 9),
        "anchors": [
            "EPR200M 是一款紧凑的台式连续波电子顺磁共振波谱仪",
            "微波频段：9.2-9.9 GHz",
        ],
        "capabilities": [
            "台式连续波 EPR，适合自由基、过渡金属等物质实验室分析，也可用于啤酒保鲜期、食用油酸败检测等工业场景（文档明示）",
            "微波频段 9.2–9.9 GHz，微波功率 1 μW–100 mW（文档明示）",
            "磁场扫描范围 -1000–6500 Gauss，支持过零扫描；调制场频率 10/50/100 kHz，最大调制场幅度 10 G（文档明示）",
            "灵敏度示例：10 mW 微波功率、1 μM TEMPO 水溶液、无累加单次测试（文档明示）",
            "变温 93 K–573 K（液氮制冷，温度范围可扩展）（文档明示）",
            "支持 0°–360° 自动转角、原位/非原位光照（6 位滤光片电动切换）、原位电解（文档明示）",
            "原位样品池：扁平池（极性溶剂）、电解池、流通池与混合池（配蠕动泵）、组织池（文档明示）",
        ],
        "sample_forms": ["液体样品（极性溶剂体系）", "生物组织样品"],
        "carriers": ["扁平池", "电解池", "流通池", "混合池", "组织池"],
        "interfaces": [],
        "software": [],
        "deployment": [],
        "limitations": _unknown_interface() + ["光学窗口外径 5 mm（文档明示）；附件接口未披露，待核"],
        "notes": "产品亮点与参数来自 p5-6。",
    },
    {
        "product_line": "自旋共振系列",
        "model": "EPR200-Plus/EPR300",
        "product_name": "X 波段立式连续波顺磁共振谱仪",
        "printed_pages": (7, 8),
        "pdf_pages": (10, 11),
        "anchors": ["X 波段立式连续波顺磁共振谱仪", "无载 Q 值 ≥ 16000"],
        "capabilities": [
            "X 波段立式连续波 EPR；可选 0.7 T（EPR200-Plus）/1.5 T/1.8 T 磁体（文档明示）",
            "微波频段 9.2–9.9 GHz（X 波段），最大校平输出功率 200 mW，功率衰减 0–60 dB（文档明示）",
            "最大调制场幅度 20 Gauss，可检测 0°与 90°相位信号，调制场频率 0.5–120 kHz（文档明示）",
            "最大扫描点数 256000 points，磁场扫速 320 μs/点–5 s/点，支持过零扫描；磁场稳定性 ≤10 mG/小时（环境温度变化 ≤±1 ℃）（文档明示）",
            "高 Q 谐振腔 9.5–9.9 GHz、无载 Q 值 ≥16000（临界耦合）、支持自动调谐；双模谐振腔 9.6–10 GHz（垂直模式）/9.4–9.8 GHz（平行模式）（文档明示）",
            "支持液氮变温系统与液氦低温系统（文档明示）",
            "EPR300 额外优化微波桥、电流源等核心模块，支持整机扩展至 Q 波段，并可通过超高信噪比升级模块将信噪比从 3500:1 提升至 10000:1（文档明示）",
        ],
        "sample_forms": ["溶液样品（如 14N@C60 溶液）", "晶体样品（如 Cr3+ 掺杂晶体）"],
        "carriers": ["高 Q 谐振腔", "双模谐振腔"],
        "interfaces": [],
        "software": [],
        "deployment": [],
        "limitations": _unknown_interface() + ["变温/转角/光照附件的型号与接口未披露，待核"],
        "notes": "文档明示能力来自 p7-8；示例谱图对应样品仅作能力示例，不代表样品形态清单。",
    },
    {
        "product_line": "自旋共振系列",
        "model": "EPR100",
        "product_name": "X 波段立式脉冲电子顺磁共振谱仪",
        "printed_pages": (9, 10),
        "pdf_pages": (12, 13),
        "anchors": ["X 波段立式脉冲电子顺磁共振谱仪", "脉冲发生器时间分辨率"],
        "capabilities": [
            "X 波段立式脉冲 EPR，兼具连续波与脉冲功能；可选 ENDOR、DEER、TR-EPR、AWG 等配件（文档明示）",
            "微波频段 9.2–9.9 GHz，最大校平输出功率 200 mW，功率衰减 0–60 dB（文档明示）",
            "脉冲发生器时间分辨率 50 ps；4 路等幅度微波脉冲通道（相位依次相差 90°）支持相循环；最大脉冲数 20000/通道（文档明示）",
            "读出系统时间分辨率 1 ns；脉冲模式接收机带宽 20 MHz 与 200 MHz 两档可选（文档明示）",
            "选配固态功率放大器（SSPA）500 W；射频源 0.1–1000 MHz；射频放大器 150 W/0.1–100 MHz 或 175 W/0.1–400 MHz（文档明示）",
            "搭配变温系统可开展低温脉冲 EPR；脉冲介质谐振腔带宽可达 400 MHz，支持 T1、T2、ESEEM、HYSCORE 等测试（文档明示）",
        ],
        "sample_forms": [],
        "carriers": ["脉冲介质谐振腔"],
        "interfaces": [],
        "software": [],
        "deployment": [],
        "limitations": _unknown_interface() + ["样品形态与低温附件规格未单列，待核"],
        "notes": "文档明示能力来自 p9-10。",
    },
    {
        "product_line": "自旋共振系列",
        "model": "EPR-Q300/EPR-Q400",
        "product_name": "Q 波段电子顺磁共振波谱仪",
        "printed_pages": (11, 11),
        "pdf_pages": (14, 14),
        "anchors": ["Q 波段电子顺磁共振波谱仪", "EPR-Q300/EPR-Q400"],
        "capabilities": [
            "Q 波段高频 EPR：EPR-Q300 为连续波谱仪，EPR-Q400 兼容连续波与脉冲测试（文档明示）",
            "微波频段 33.7–34.4 GHz，最大输出功率 100 mW；固态功率放大器工作频率 33.7–34.4 GHz、输出功率 200 W（文档明示）",
            "可进行 4–300 K 变温实验；软件操作平台与 X 波段谱仪相同（文档明示）",
            "脉冲发生器时间分辨率 50 ps；4 路等幅度微波脉冲通道；最大脉冲数 20000/通道；读出系统时间分辨率 1 ns；接收机带宽 20 MHz/200 MHz 两档（文档明示）",
        ],
        "sample_forms": [],
        "carriers": [],
        "interfaces": [],
        "software": [],
        "deployment": [],
        "limitations": _unknown_interface() + ["低温/变温附件与样品形态未披露，待核"],
        "notes": "文档明示能力来自 p11。",
    },
    {
        "product_line": "自旋共振系列",
        "model": "EPR-W900",
        "product_name": "W 波段脉冲式电子顺磁共振谱仪",
        "printed_pages": (12, 13),
        "pdf_pages": (15, 16),
        "anchors": ["W 波段脉冲式电子顺磁共振谱仪", "谐振频率 93.7–94.4 GHz"],
        "capabilities": [
            "W 波段（94 GHz）高频 EPR，兼容连续波与脉冲测试，可进行 4–300 K 变温实验（文档明示）",
            "6 T 裂隙式超导磁体，额外配备 ±1000 Gauss 快速扫场线圈；无液氦干式低温系统维持磁体超导状态（文档明示）",
            "W 波段微波桥 93.5–94.5 GHz，最大微波功率 30 mW（连续波模式）/2 W（脉冲模式）（文档明示）",
            "W 波段谐振腔 93.7–94.4 GHz、无载 Q 值 ≥4000（临界耦合）；软件操作平台与 X 波段脉冲谱仪相同（文档明示）",
            "支持 W 波段 ENDOR 与 EDNMR 实验（文档明示）",
        ],
        "sample_forms": ["无序样品（如难以制备单晶的膜蛋白）", "单晶样品（如 LiF 单晶）"],
        "carriers": ["W 波段谐振腔"],
        "interfaces": [],
        "software": [],
        "deployment": [],
        "limitations": _unknown_interface() + ["低温系统规格与附件清单未逐项披露，待核"],
        "notes": "文档明示能力来自 p12-13。",
    },
    # ------------------------------ 量子传感系列 ------------------------------ #
    {
        "product_line": "量子传感系列",
        "model": "SNVM（扫描 NV 显微镜）",
        "product_name": "扫描 NV 显微镜 Scanning Nitrogen-Vacancy Microscope",
        "printed_pages": (14, 16),
        "pdf_pages": (17, 19),
        "anchors": ["扫描 NV 显微镜", "SNVM(室温版)"],
        "capabilities": [
            "结合金刚石 NV 色心光探测磁共振与原子力显微镜扫描成像的量子精密测量仪器（文档明示）",
            "SNVM 室温版：磁测量灵敏度 ≤2 μT/Hz^1/2，磁成像空间分辨率 10–30 nm，温度范围 300 K，磁体选件 0–50 mT（参数表 p14）",
            "SNVM 低温版：灵敏度 ≤5 μT/Hz^1/2，分辨率 10–30 nm，温度范围 2 K–300 K，磁体选件 1 T/0.1 T/0.1 T、9 T/0.1 T/0.1 T、9 T/1 T/1 T（参数表 p14）",
            "成像模式：ISO-B（等高线）、Dual-B（双等高线）、Full-B（定量）、Quenching（荧光）、AFM、MFM（低温版）、CFM（参数表 p14）",
            "扫描 NV 探针：单纳米柱与阵列纳米柱，对比度 ≥20%，荧光计数率 ≥300 kcps（文档明示）",
            "应用对象：自旋电子学、多铁性材料、二维磁性材料、超导材料等研究（文档明示）",
        ],
        "sample_forms": [],
        "carriers": [],
        "interfaces": [],
        "software": [],
        "deployment": [],
        "limitations": _unknown_interface() + ["探头型号、温控与磁体附件接口未披露，待核"],
        "notes": "文档明示能力来自 p14-16；参数表为文本可抽取内容。",
    },
    {
        "product_line": "量子传感系列",
        "model": "宽场 NV 显微镜（QDM）",
        "product_name": "宽场 NV 显微镜 Quantum Diamond Microscope",
        "printed_pages": (17, 19),
        "pdf_pages": (20, 22),
        "anchors": ["宽场 NV 显微镜", "Quantum Diamond Microscope"],
        "capabilities": [
            "基于 NV 色心光探测磁共振（ODMR）的宽场磁显微镜：空间分辨率高、视野范围大、可探测磁场动态范围大、成像速度快（文档明示）",
            "应用：细胞与组织磁成像（趋磁细菌磁小体、肿瘤组织磁成像）（文档明示）",
            "应用：芯片表征——集成电路与多层 PCB 的 2D/3D 电流分布检测、硬件木马检测（文档明示）",
            "应用：地质样品磁场成像（陨石剩余磁化、地幔橄榄岩等）（文档明示）",
        ],
        "sample_forms": ["细胞与组织样品", "芯片/PCB 样品", "地质样品"],
        "carriers": [],
        "interfaces": [],
        "software": [],
        "deployment": [],
        "limitations": _unknown_interface() + ["核心指标表为图片版式，pypdf 未抽取，待核"],
        "notes": "p17-19；核心指标与具体参数未以可抽取文本披露，不补推。",
    },
    {
        "product_line": "量子传感系列",
        "model": "高压 NV 显微镜（NV-DAC）",
        "product_name": "高压 NV 显微镜 NV-DAC Microscope",
        "printed_pages": (20, 21),
        "pdf_pages": (23, 24),
        "anchors": ["高压 NV 显微镜", "NV-DAC Microscope"],
        "capabilities": [
            "集成 NV 色心量子传感与 DAC（金刚石对顶砧）技术的极端环境磁场成像仪器（文档明示）",
            "兼容高压、低温、强磁场测试（文档明示）",
            "应用：高压超导相变、高压铁磁相变研究（文档明示）",
        ],
        "sample_forms": [],
        "carriers": [],
        "interfaces": [],
        "software": [],
        "deployment": [],
        "limitations": _unknown_interface() + ["产品参数与应用案例表为图片版式，pypdf 未抽取，待核"],
        "notes": "p20-21；DAC 具体压力范围与温度范围未以可抽取文本披露，不补推。",
    },
    {
        "product_line": "量子传感系列",
        "model": "量子钻石单自旋谱仪（QDSS）",
        "product_name": "量子钻石单自旋谱仪 Quantum Diamond Single Spin Spectrometer",
        "printed_pages": (22, 24),
        "pdf_pages": (25, 27),
        "anchors": ["量子钻石单自旋谱仪", "Quantum Diamond Single Spin Spectrometer"],
        "capabilities": [
            "基于金刚石 NV 色心自旋磁共振的综合量子精密测量平台，可对 NV 色心电子自旋量子态进行相干操控与高信噪比读出（文档明示）",
            "可对磁场、电场、温度、应力、压强的局域耦合进行高灵敏度、高空间分辨率、非侵入式定量表征与成像（文档明示）",
            "产品优势：金刚石离子注入与微纳加工工艺、高保真量子自旋态调控技术、自主 1 纳秒时间精度宽带高功率微波调制部件、智能化仪器控制与信号采集系统（文档明示）",
            "支持长时间无人值守实验（文档明示）",
            "应用方向：NV 色心荧光成像与相干性质（T1/T2/T2*）测量、HBT 实验与单光子源表征、单个顺磁性分子 Gd3+ 检测、α-Fe2O3 固有自旋输运探测（文档明示）",
        ],
        "sample_forms": [],
        "carriers": [],
        "interfaces": [],
        "software": [],
        "deployment": [],
        "limitations": _unknown_interface() + ["核心指标表为图片版式，pypdf 未抽取，待核"],
        "notes": "p22-24；核心指标数值未以可抽取文本披露，不补推。",
    },
    # ------------------------------ 量子传感器系列 ------------------------------ #
    {
        "product_line": "量子传感器系列",
        "model": "NVMag-Ⅰ",
        "product_name": "NV 色心量子磁力仪",
        "printed_pages": (25, 26),
        "pdf_pages": (28, 29),
        "anchors": ["NV色心量子磁力仪", "NVMag-Ⅰ"],
        "capabilities": [
            "基于系综 NV 色心光探测磁共振的量子磁力仪，灵敏度高、工作带宽大、可探测磁场动态范围大、功耗小（文档明示）",
            "灵敏度 1 nT/Hz^1/2，测量带宽 DC–1000 Hz，量程 50 mT，支持矢量磁场测量（参数表 p25）",
            "应用：无损探伤（金属裂纹/腐蚀）、地磁与矿藏勘测、电力电网电流测量与设备状态监测（文档明示）",
        ],
        "sample_forms": [],
        "carriers": [],
        "interfaces": [],
        "software": [],
        "deployment": [],
        "limitations": _unknown_interface() + ["探头尺寸、供电与数据输出规格未披露，待核"],
        "notes": "文档明示能力来自 p25-26。",
    },
    {
        "product_line": "量子传感器系列",
        "model": "SpinMag-Ⅰ（量子自旋磁力仪）",
        "product_name": "量子自旋磁力仪",
        "printed_pages": (27, 28),
        "pdf_pages": (30, 31),
        "anchors": ["量子自旋磁力仪", "SpinMag -Ⅰ"],
        "capabilities": [
            "基于碱金属原子自旋极化的量子磁力仪；Rb-87，灵敏度 <15 fT/Hz^1/2，带宽 1–100 Hz，动态范围 ±5 nT（参数表 p27）",
            "测量轴 Z/Y/Z&Y，模拟与数字信号输出，背景磁场 -100 nT~+100 nT，通道数可拓展至 256（参数表 p27）",
            "探头尺寸 50×20×20 mm，控制器 20×15×4.5 cm（参数表 p27）",
            "应用：心磁测量（已取得二类医疗证，临床案例超 5000 例）、脑磁测量、锂电池原材料磁杂检测（文档明示）",
            "磁杂检测：单一样品从称重到结果输出 <2 min，自动进样一次可测 20 组样品；50–150 g 样品可检出 ng 量级磁性异物信号；重复性 99.9%；无需化学预处理（文档明示）",
        ],
        "sample_forms": ["锂电池原材料（磁杂检测）"],
        "carriers": ["自动进样设备（一次 20 组样品）"],
        "interfaces": [],
        "software": [],
        "deployment": [],
        "limitations": _unknown_interface() + ["医疗/工业系统集成与数据输出协议未披露，待核"],
        "notes": "文档明示能力来自 p27-28；探头与控制器尺寸见参数表。",
    },
    {
        "product_line": "量子传感器系列",
        "model": "QuEM-II",
        "product_name": "量子微波场强仪",
        "printed_pages": (29, 30),
        "pdf_pages": (32, 33),
        "anchors": ["QuEM-II量子微波场强仪是一款基于高激发态里德堡原子的微波量子精密测量仪器"],
        "capabilities": [
            "基于里德堡原子的微波量子精密测量仪器，将微波电场溯源到普朗克常数与 SI 基本单位频率（文档明示）",
            "Rb-87，主机 700×680×600 mm，通道数支持扩展，三光子激发（全红外激光，国标 GB/T 43735-2024）（参数表 p29）",
            "频率范围 0.2 GHz–40 GHz（可扩展），幅度范围 1 μV/cm–0.1 V/cm，标准不确定度 S≤2%，探头 100×30×30 mm（参数表 p29）",
            "应用：微波计量、电磁兼容、频谱分析、电力电子（文档明示）",
        ],
        "sample_forms": [],
        "carriers": [],
        "interfaces": [],
        "software": [],
        "deployment": [],
        "limitations": _unknown_interface() + ["探头接口与数据输出协议未披露，待核"],
        "notes": "文档明示能力来自 p29-30。",
    },
    {
        "product_line": "量子传感器系列",
        "model": "DMG-1",
        "product_name": "磁浮微振重力仪",
        "printed_pages": (29, 30),
        "pdf_pages": (32, 33),
        "anchors": ["磁浮微振重力仪是一种高精度重力测量设备", "DMG-1"],
        "capabilities": [
            "基于抗磁悬浮微振子的高精度重力测量设备，将重力场微小波动转换为位移信号（文档明示）",
            "重力感应方式：悬浮磁振子；测量范围 7800 μGal；灵敏度 2 μGal/Hz^1/2；仪器漂移 20 μGal/day（参数表 p29）",
            "尺寸：探头 φ8×15 cm，机柜 40×60×16 cm（参数表 p29）",
            "应用：地质活动监测、矿产资源勘探、基本重力网维护（文档明示）",
        ],
        "sample_forms": [],
        "carriers": [],
        "interfaces": [],
        "software": [],
        "deployment": [],
        "limitations": _unknown_interface() + ["数据采集与输出接口未披露，待核"],
        "notes": "文档明示能力来自 p29-30。",
    },
    {
        "product_line": "量子传感器系列",
        "model": "QuEM-P",
        "product_name": "量子射频功率计",
        "printed_pages": (31, 32),
        "pdf_pages": (34, 35),
        "anchors": ["QuEM-P 量子射频功率计", "0.2 GHz ~6 GHz"],
        "capabilities": [
            "基于里德堡原子的量子射频功率计，将射频功率溯源至 SI 基本单位频率（文档明示）",
            "频率范围 0.2 GHz–6 GHz，功率范围 -45 dBm~+25 dBm，探头尺寸 390×200×62 mm（参数表 p31）",
            "支持本地时钟或 GNSS 远程高精频率溯源；低电磁扰动光纤耦合原子探头/微波腔增强型原子探头（文档明示）",
            "支持国标 GB/T 43735-2024 多模式里德堡原子制备泵浦光组合；内置减隔振结构、光机电一体化（文档明示）",
            "配套产品：光纤耦合原子探头、原子探头低扰动套件、软件测控平台、无线采集终端、激光稳频参考模块、电场增强型原子探头（文档明示）",
            "底层软件开放并带不确定度分析模块；支持定制硬件调试接口（文档明示）",
        ],
        "sample_forms": [],
        "carriers": [],
        "interfaces": ["光纤（文档明示）", "N 型同轴（文档明示）"],
        "software": ["软件测控平台（文档明示）", "底层软件开放、带不确定度分析模块（文档明示）"],
        "deployment": [],
        "limitations": ["硬件调试接口的协议/版本、SDK 授权与数据部署：文档未披露，无已验证联接，待核（集成分 4/5 不可评）"],
        "notes": "文档明示能力来自 p31-32；接口仅按参数表明示记录，未做接口验证。",
    },
    {
        "product_line": "量子传感器系列",
        "model": "QuEM-C（移动式微波暗室）",
        "product_name": "移动式微波暗室",
        "printed_pages": (33, 34),
        "pdf_pages": (36, 37),
        "anchors": ["移动式微波暗室", "QuEM-C"],
        "capabilities": [
            "移动式微波暗室，与量子微波场强仪组合用于微波测量仪器测量结果的现场溯源（文档明示）",
            "工作频率 8–40 GHz，电场幅度范围 1–10 V/m，静区尺寸 0.2×0.2×0.2 m（参数表 p33）",
            "幅度锥削 <1.5 dB、幅度波纹 +1 dB、相位波纹 ±10°、交叉极化比 >30 dB（参数表 p33）",
            "电磁屏蔽效能 ≥70 dB；输出功率精度 ≤+0.5 dB；输出功率平坦度 ≤1 dB；箱体尺寸 1.1×1×1.3 m（参数表 p33）",
            "具备灵活部署、即插即用特性（文档明示）",
        ],
        "sample_forms": [],
        "carriers": [],
        "interfaces": [],
        "software": [],
        "deployment": [],
        "limitations": _unknown_interface() + ["暗室与场强仪的连接/安装接口未披露，待核"],
        "notes": "文档明示能力来自 p33-34。",
    },
    # ------------------------------ 电子显微镜系列 ------------------------------ #
    {
        "product_line": "电子显微镜系列",
        "model": "SEM2100",
        "product_name": "钨灯丝扫描电镜",
        "printed_pages": (34, 38),
        "pdf_pages": (37, 41),
        "anchors": ["SEM2100 是一款对初级用户非常友好的低门槛立式钨灯丝扫描电镜"],
        "capabilities": [
            "低门槛立式钨灯丝扫描电镜；简化操作流程、符合行业标准与电镜用户习惯的软件设计（文档明示）",
            "完善的自动化功能、图片管理与编辑、测量和标记工具、光学导航（文档明示）",
            "分辨率 3 nm@30 kV(SE)、4 nm@30 kV(BSE)；加速电压 0.2–30 kV；放大倍率 1×–300,000×（参数表 p38）",
            "样品台：三轴 XYZ 真空电机驱动（参数表 p38）",
            "探测器：ETD 标配；BSED、EDS、EBSD、样品交换仓为选配（参数表 p38）",
            "操作软件：Windows 操作系统、中文 SEM 软件；自动亮度对比度/自动聚焦/自动像散（参数表 p38）",
        ],
        "sample_forms": [],
        "carriers": [],
        "interfaces": [],
        "software": ["Windows 中文 SEM 操作软件（文档明示）"],
        "deployment": [],
        "limitations": _unknown_interface() + ["灯丝与探测器具体型号未披露，待核",
                                                  "样品台行程等单元格在 p38 参数表中跨型号合并，具体归属待核"],
        "notes": "文档明示能力来自 p34-38。",
    },
    {
        "product_line": "电子显微镜系列",
        "model": "SEM3200",
        "product_name": "钨灯丝扫描电镜",
        "printed_pages": (35, 38),
        "pdf_pages": (38, 41),
        "anchors": ["SEM3200 是一款综合能力优秀的通用型立式钨灯丝扫"],
        "capabilities": [
            "通用型立式钨灯丝扫描电镜；电子枪双阳极结构，低压下分辨率提升 10%、信噪比提升 30%（文档明示）",
            "分辨率 3 nm@30 kV(SE)、7 nm@3 kV(SE)、4 nm@30 kV(BSE)、3 nm@30 kV(SE，30 Pa)（参数表 p38）",
            "低真空模式 5~1000 Pa（选配）；低真空分辨率保持 3 nm@30 kV；高真空下 LVD 可探测阴极荧光并可与 BSED 同时成像（文档明示）",
            "加速电压 0.2–30 kV；放大倍率 1×–300,000×（参数表 p38）",
            "探测器：ETD 标配；BSED、EDS、EBSD、样品交换仓选配（参数表 p38）",
        ],
        "sample_forms": [],
        "carriers": [],
        "interfaces": [],
        "software": ["Windows 中文 SEM 操作软件（文档明示）"],
        "deployment": [],
        "limitations": _unknown_interface() + ["样品交换仓与 EDS/EBSD 附件型号未披露，待核",
                                                  "样品台类型/行程单元格在 p38 参数表中跨型号合并，具体归属待核"],
        "notes": "文档明示能力来自 p35-38；示例样品为碳材料、高分子纤维等。",
    },
    {
        "product_line": "电子显微镜系列",
        "model": "SEM3300",
        "product_name": "钨灯丝扫描电镜",
        "printed_pages": (37, 38),
        "pdf_pages": (40, 41),
        "anchors": ["SEM3300 是全新一代钨灯丝扫描电镜"],
        "capabilities": [
            "新一代钨灯丝扫描电镜，将高压隧道技术（Super-Tunnel）、镜筒内电子探测器、静电电磁复合物镜应用于钨灯丝电镜（文档明示）",
            "分辨率 2.5 nm@15 kV(SE)、4 nm@3 kV(SE)、5 nm@1.0 kV(SE)（参数表 p38）",
            "加速电压 0.1–30 kV；放大倍率 1×–300,000×（参数表 p38）",
            "探测器：镜筒内电子探测器（Inlens）标配、ETD 标配；BSED、EDS、EBSD、样品交换仓选配（参数表 p38）",
        ],
        "sample_forms": [],
        "carriers": [],
        "interfaces": [],
        "software": ["Windows 中文 SEM 操作软件（文档明示）"],
        "deployment": [],
        "limitations": _unknown_interface() + ["样品交换仓与附件型号未披露，待核",
                                                  "样品台类型/行程单元格在 p38 参数表中跨型号合并，具体归属待核"],
        "notes": "文档明示能力来自 p37-38；示例样品为锂电池隔膜等。",
    },
    {
        "product_line": "电子显微镜系列",
        "model": "SEM4000X/SEM4000Pro/SEM5000Pro/SEM5000X",
        "product_name": "场发射扫描电镜",
        "printed_pages": (39, 45),
        "pdf_pages": (42, 48),
        "anchors": [
            "SEM4000X 是一款稳定通用，灵活高效的场发射扫描电镜",
            "参数 SEM4000X SEM4000Pro SEM5000Pro SEM5000X",
        ],
        "capabilities": [
            "肖特基场发射扫描电镜，四型号共用参数表 p45（文档明示）",
            "SEM4000X：0.9 nm@30 kV SE、1.0 nm@15 kV SE、1.8 nm@1 kV SE；可选超级减速技术，超级减速下 0.8 nm@15 kV、1.5 nm@1 kV；标配顶部 UD 与底部 LD 探测器（参数表 p45）",
            "SEM4000Pro：低真空模式最大 180 Pa；分辨率 0.9 nm@30 kV SE、2.5 nm@30 kV BSE(30 Pa)、1.5 nm@30 kV SE(30 Pa)；标配 ETD、LVD 与插入式 BSED（参数表 p45）",
            "SEM5000Pro：0.7 nm@15 kV SE、1.1 nm@1.0 kV SE；镜筒内电子探测器标配（参数表 p45）",
            "SEM5000X：0.6 nm@15 kV SE、1.0 nm@1.0 kV SE；双减速技术 Duo-Dec 选配；镜筒内电子探测器标配（参数表 p45）",
            "加速电压：SEM4000X/4000Pro 200 V–30 kV，SEM5000Pro/SEM5000X 20 V–30 kV；放大倍率分别 1–1,000,000× 与 1–2,500,000×（参数表 p45）",
            "样品台：XY 110 mm、Z 65 mm、T -10°~+70°、R 360°；双摄像头（光学导航+样品仓内监控）；可选 4 寸/8 寸样品交换仓；EDS/EBSD/STEM 选配（参数表 p45）",
            "SEM5000X 双减速技术（镜筒内减速+样品台减速）与 SEM4000X 超级减速技术为文档明示的选配能力（p43、p45）",
        ],
        "sample_forms": [],
        "carriers": [],
        "interfaces": [],
        "software": ["Windows 中文 SEM 操作软件（文档明示）"],
        "deployment": [],
        "limitations": _unknown_interface() + ["对中/减速等选配附件的型号与授权未披露，待核"],
        "notes": "文档明示能力来自 p39-45；同表多型号数值按参数表列归属整理。",
    },
    {
        "product_line": "电子显微镜系列",
        "model": "DB550",
        "product_name": "聚焦离子束电子束双束显微镜",
        "printed_pages": (46, 52),
        "pdf_pages": (49, 55),
        "anchors": ["DB550 是一款追求极致产出效能的纳米分析工具", "DB550X规格书"],
        "capabilities": [
            "聚焦离子束电子束双束显微镜：低电压高分辨电子镜筒+超级减速方案；新一代“承影2.0”离子镜筒（文档明示）",
            "电子束：高亮度肖特基场发射电子枪；分辨率 1.4 nm@1 kV、0.9 nm@15 kV；带 TD 时 1.3 nm@1 kV、1.2 nm@1.0 kV；束流 0–20 nA；加速电压 20 V–30 kV（规格书 p52）",
            "离子束：液态镓离子源；分辨率 2.5 nm@30 kV、100 nm@1 kV；加速电压 500 V–30 kV；离子源寿命 ≥1500 h；束流 1 pA–100 nA（规格书 p52）",
            "样品室：全自动控制、三摄像头、五轴机械优中心样品台（X/Y 110 mm、Z 65 mm、T -38°~70°、R 360°，可选 X/Y 150 mm）（规格书 p52）",
            "标配：镜筒内电子探测器、ETD、插入式 BSED、插入式 STEM、Inlens-BSE；选配：4D STEM、纳米机械手、气体注入器（Pt/C/W/XeF2）、样品交换仓、样品台减速、等离子清洗、EDS、EBSD、TOF SIMS、原位加热/拉伸、冷冻传输（规格书 p52）",
            "集成式纳米机械手与气体注入器为文档明示的选配项；另有快速换样仓（最大 8 寸）（p46、p52）",
        ],
        "sample_forms": [],
        "carriers": [],
        "interfaces": [],
        "software": ["中文/英文操作界面，Windows 操作系统（规格书 p52）"],
        "deployment": [],
        "limitations": _unknown_interface() + ["附件型号、离子源更换周期与接口授权未披露，待核"],
        "notes": "文档明示能力来自 p46-52（p48-51 为应用图片页）。",
    },
    {
        "product_line": "电子显微镜系列",
        "model": "DB550X",
        "product_name": "聚焦离子束电子束双束显微镜",
        "printed_pages": (47, 52),
        "pdf_pages": (50, 55),
        "anchors": ["DB550X 是一款集极限成像", "DB550X规格书"],
        "capabilities": [
            "旗舰级双束电镜；依托新一代“承影2.0”离子镜筒，深度集成双聚光镜技术与超级减速方案（文档明示）",
            "开放式拓展架构，可拓展集成多种分析模块（文档明示）",
            "电子枪类型：高亮度肖特基场发射电子枪（DB550X 规格书 p52）",
            "电子束分辨率 1.4 nm@1 kV、0.7 nm@15 kV；带 TD 时 1.2 nm@1 kV、1.1 nm@1 kV；电子束束流 0–50 nA（DB550X 规格书 p52）",
        ],
        "sample_forms": [],
        "carriers": [],
        "interfaces": [],
        "software": [],
        "deployment": [],
        "limitations": _unknown_interface()
        + ["DB550X 规格书仅单列电子束相关差异项，离子束/样品室/探测器/软件未单列，待核"],
        "notes": "文档明示能力来自 p47-52；未单列项不按 DB550 共用关系补推。",
    },
    {
        "product_line": "电子显微镜系列",
        "model": "HEM6000",
        "product_name": "高速扫描电镜",
        "printed_pages": (53, 54),
        "pdf_pages": (56, 57),
        "anchors": ["HEM6000是一款可实现跨尺度大规模样品成像的", "参数 HEM6000-Semi HEM6000-Bio HEM6000-Lite"],
        "capabilities": [
            "面向跨尺度大规模样品成像的高速扫描电镜；成像速度可达常规场发射扫描电镜的 5 倍以上（文档明示）",
            "高分辨大场模式：4 nm 像素点最大视场达 64×64 μm；驻点时间 10 ns/pixel，最快采集速度 2×100 M pixel/s（文档明示）",
            "三个版本：HEM6000-Semi（低压高分辨+高分辨大场模式）、HEM6000-Bio（生物领域自动化算法与三维重构）、HEM6000-Lite（简化操作）（文档明示）",
            "分辨率：Semi 1.5 nm@1 kV SE；Bio 1.8 nm@1 kV BSE；Lite 1.5 nm@15 kV BSE（规格书 p54）",
            "加速电压：Semi/Bio 100 V–6 kV（减速模式）、6–30 kV（非减速模式），Lite 6–30 kV；高亮度肖特基场发射电子枪、浸没式电磁复合物镜（规格书 p54）",
            "样品：最大直径 4 英寸、电机驱动 3 轴样品台（可选压电驱动）、XY 110 mm、Z 16 mm；全自动换样 <15 min；自动等离子清洗（规格书 p54）",
            "图像：16K×16K；样品仓监控水平摄像头、换样仓监控垂直摄像头；全自动无油真空系统（规格书 p54）",
        ],
        "sample_forms": [],
        "carriers": [],
        "interfaces": [],
        "software": ["电镜操作系统", "AutoMap 连续采图与拼接软件（文档明示）"],
        "deployment": [],
        "limitations": _unknown_interface() + ["三版本各自附件与算法授权差异未披露，待核"],
        "notes": "文档明示能力来自 p53-54。",
    },
    {
        "product_line": "电子显微镜系列",
        "model": "TH-F120",
        "product_name": "场发射透射电镜",
        "printed_pages": (55, 55),
        "pdf_pages": (58, 58),
        "anchors": ["场发射透射电镜", "TH-F120"],
        "capabilities": [
            "场发射透射电镜（产品册仅披露产品名称与版式，页面为图片）（文档明示）",
        ],
        "sample_forms": [],
        "carriers": [],
        "interfaces": [],
        "software": [],
        "deployment": [],
        "limitations": _unknown_interface() + ["p55 仅产品图，参数、样品形态、软件与功能均未以可抽取文本披露，待核"],
        "notes": "型号 TH-F120 取自产品标题；未披露内容不补推。",
    },
    # ------------------------------ X 射线衍射仪系列 ------------------------------ #
    {
        "product_line": "X 射线衍射仪系列",
        "model": "XRD5000 系列",
        "product_name": "多晶 X 射线衍射仪",
        "printed_pages": (56, 58),
        "pdf_pages": (59, 61),
        "anchors": ["XRD5000系列是自动化多晶X射线衍射仪"],
        "capabilities": [
            "自动化多晶 X 射线衍射仪，自研核心光源高压电源（文档明示）",
            "高精度、高重复性；可配备自动狭缝、Phi 轴自动旋转台等自动化功能（文档明示）",
            "标准化软件与人性化 UI，可稳定高效完成绝大多数多晶粉末样品的测试表征（文档明示）",
        ],
        "sample_forms": ["多晶粉末样品"],
        "carriers": [],
        "interfaces": [],
        "software": ["标准化 XRD 操作软件（文档明示）"],
        "deployment": [],
        "limitations": _unknown_interface() + ["p58 技术参数表与应用数据为图片版式，pypdf 未抽取，待核"],
        "notes": "文档明示能力来自 p56-58。",
    },
    # ------------------------------ 气体吸附分析系列 ------------------------------ #
    {
        "product_line": "气体吸附分析系列",
        "model": "Climber 系列",
        "product_name": "静态法比表面积及孔径分析仪",
        "printed_pages": (59, 59),
        "pdf_pages": (62, 62),
        "anchors": ["Climber 系列比表面积及孔径分析仪可实现快速、精准、稳定"],
        "capabilities": [
            "静态法比表面积及孔径分析仪，支持 4、6 站选配并行测试（参数表 p59）",
            "测试气体：N2、Ar、CO2、H2 及其他非腐蚀性气体（参数表 p59）",
            "比表面积 0.0005 m²/g 及以上；孔径 0.35–500 nm 精准分析；总孔体积 0.0001 cc/g 及以上（参数表 p59）",
            "比表面积重复性 (RSD) <0.5%（标准样品 BET 值）；最可几孔径重复偏差 ≤0.15 nm；P/P0 10^-5~0.999（参数表 p59）",
            "独立样品预处理设备：控温范围室温~400 ℃，控温精度 ±0.1 ℃（参数表 p59）",
            "分析模型：BET 比表面积、Langmuir 表面积、t-plot、BJH、HK、DR/DA、NLDFT 孔径分布（参数表 p59）",
        ],
        "sample_forms": [],
        "carriers": [],
        "interfaces": [],
        "software": [],
        "deployment": [],
        "limitations": _unknown_interface() + ["样品管/载具规格与数据导出格式未披露，待核"],
        "notes": "文档明示能力来自 p59。",
    },
    {
        "product_line": "气体吸附分析系列",
        "model": "SiCOPE 极埃系列",
        "product_name": "微孔分析仪",
        "printed_pages": (60, 60),
        "pdf_pages": (63, 63),
        "anchors": ["SiCOPE 系列微孔分析仪专为微孔材料精准表征而设计"],
        "capabilities": [
            "微孔分析仪，专为微孔材料精准表征设计；0.35–2 nm 孔径范围测量精准度达国际领先水平（文档明示）",
            "4 站并行测试；测试气体 N2/Ar/CO2/Kr/H2/O2/CH4/C2H6/C3H8/C4H10 及其他非腐蚀性气体（参数表 p60）",
            "比表面积 0.0005 m²/g 及以上；孔径 2–500 nm 精准分析、0.35–2 nm 常规分析；总孔体积 0.0001 cc/g 及以上（参数表 p60）",
            "比表面积重复性 (RSD) <0.5%；最可几孔径重复偏差 ≤0.02 nm；P/P0 分压范围 10^-8~0.999（参数表 p60）",
            "分析模型：BET、Langmuir、t-plot、BJH、HK、SF、DR/DA、NLDFT、QSDFT、HS-2D-NLDFT 等（参数表 p60）",
            "适用材料：分子筛、多孔碳、MOFs 等研究领域（文档明示）",
        ],
        "sample_forms": [],
        "carriers": [],
        "interfaces": [],
        "software": [],
        "deployment": [],
        "limitations": _unknown_interface() + ["样品管/载具规格与数据导出格式未披露，待核"],
        "notes": "文档明示能力来自 p60。",
    },
    {
        "product_line": "气体吸附分析系列",
        "model": "V-Sorb 系列",
        "product_name": "静态法比表面及孔径分析仪",
        "printed_pages": (61, 61),
        "pdf_pages": (64, 64),
        "anchors": ["V-Sorb 系列比表面积及孔径分析仪采用静态容量法测量原理"],
        "capabilities": [
            "静态容量法比表面积及孔径分析仪，最低可满足 0.35 nm 孔径精确分析（文档明示）",
            "型号 V-Sorb 2800 / V-Sorb 2800TP；测试气体 N2、CO2、Ar、Kr 等（参数表 p61）",
            "测试范围：比表面 0.0005 m²/g 及以上；V-Sorb 2800 孔径 0.35–500 nm；V-Sorb 2800TP 微孔 0.35–2 nm、介孔或大孔 2–500 nm（参数表 p61）",
            "比表面积重复性 (RSD) <0.5%；最可几孔径重复偏差 ≤0.02 nm；最长无人介入实验时长 72 小时以上（参数表 p61）",
            "P/P0 分压范围：V-Sorb 2800 10^-4~0.998，V-Sorb 2800TP 10^-7~0.998（参数表 p61）",
            "主机一体样品处理装置，可同时支持 2 个样品脱气；预处理温度常温–400 ℃；脱气口独立压力传感器，真空度可达 0.5 Pa（参数表 p61）",
            "压力传感器量程 0–3 Bar（0–2250 Torr），2800TP 另配 0–1 Torr、0–0.1 Torr；精度优于全量程 0.15%（参数表 p61）",
        ],
        "sample_forms": [],
        "carriers": [],
        "interfaces": [],
        "software": [],
        "deployment": [],
        "limitations": _unknown_interface() + ["样品管规格与数据导出格式未披露，待核"],
        "notes": "文档明示能力来自 p61。",
    },
    {
        "product_line": "气体吸附分析系列",
        "model": "H-Sorb 2600PCT Pro/H-Sorb 4600PCT Pro",
        "product_name": "高温高压气体吸附仪",
        "printed_pages": (62, 62),
        "pdf_pages": (65, 65),
        "anchors": ["PCT Pro 系列高压储氢吸附仪产品基于容量法原理设计", "H-Sorb 2600PCT Pro"],
        "capabilities": [
            "高温高压气体吸附仪，基于容量法原理；可实现全自动等温线（PCT）、动力学（Kinetics）、循环（Cycle）、程序升温吸附及脱附（TPA/TPD）测试（文档明示）",
            "型号 H-Sorb 2600PCT Pro / H-Sorb 4600PCT Pro；重复性误差小于 ±1%（参数表 p62）",
            "测试温度：标配常温~550 ℃控温；可选配 -196 ℃、-5~80 ℃、常温~1200 ℃控温系统（参数表 p62）",
            "压力读取范围 3×10^-5~200 bar；压力传感器精度 0.01% FS，长期稳定性 0.025% FS（参数表 p62）",
            "H-Sorb 2600PCT Pro：可实现 2 个样品等温线交替测试、独立 2 样品预处理站、6 支温度传感器（参数表 p62）",
            "H-Sorb 4600PCT Pro：双模组设计、模组间独立运行，每个模组均可实现 2 个样品等温线交替测试；10 支温度传感器；两模组均可实现同位预处理（参数表 p62）",
            "真空泵：双级真空泵（极限真空度 0.2 Pa），可选配扩展分子泵（极限真空度 10^-8 Pa）（参数表 p62）",
            "应用：固态储氢、气体分离、页岩煤层气及石油勘探；对象含 Mg 基储氢材料、Ti 系储氢合金、分子筛、MOFs、页岩、煤炭等（文档明示）",
        ],
        "sample_forms": [],
        "carriers": [],
        "interfaces": [],
        "software": [],
        "deployment": [],
        "limitations": _unknown_interface() + ["样品管规格、供气与数据导出接口未披露，待核"],
        "notes": "文档明示能力来自 p62。",
    },
    {
        "product_line": "气体吸附分析系列",
        "model": "F-Sorb 2400CE",
        "product_name": "动态法比表面积测试仪",
        "printed_pages": (63, 63),
        "pdf_pages": (66, 66),
        "anchors": ["F-Sorb 2400CE 比表面积测试仪具有测试效率高"],
        "capabilities": [
            "动态法比表面积测试仪，测试效率高、结果重复性好，适合工业生产线快速检测（文档明示）",
            "两种气体按需混合，实时调节 P/P0 在 0.02~0.34 范围内任意比例（文档明示）",
            "软件控制流量自动调节，定量管气体自动切换脱附，测试日志自动记录保存（文档明示）",
            "四通道同时运行（文档明示）",
            "应用示例：三元材料、石墨等电池正负极材料及医药辅料等样品的比表面积测试（文档明示）",
        ],
        "sample_forms": [],
        "carriers": [],
        "interfaces": [],
        "software": [],
        "deployment": [],
        "limitations": _unknown_interface() + ["具体技术参数表未以可抽取文本披露，待核"],
        "notes": "文档明示能力来自 p63。",
    },
    {
        "product_line": "气体吸附分析系列",
        "model": "G-DenPyc 3900M",
        "product_name": "真密度测定仪",
        "printed_pages": (64, 64),
        "pdf_pages": (67, 67),
        "anchors": ["G-DenPyc 3900M 是一款高集成度、体积小巧的真密度测定仪"],
        "capabilities": [
            "真密度测定仪，可高精度测量各种粉体、块状固体等多种材料的真密度（文档明示）",
            "三样品仓设计，提升测试效率（文档明示）",
            "软件可设置循环次数或标准偏差要求，自动执行实验直至条件满足（文档明示）",
            "卡榫式样品仓，省去繁琐安装步骤（文档明示）",
            "内嵌 13.3 寸电脑，支持 USB 外接键盘鼠标（文档明示）",
            "高精度气体密度计算模型、集装式管路系统、多重防抽飞技术（文档明示）",
        ],
        "sample_forms": ["粉体", "块状固体"],
        "carriers": ["三样品仓"],
        "interfaces": [],
        "software": ["内嵌 13.3 寸电脑配套操作软件（文档明示）"],
        "deployment": [],
        "limitations": _unknown_interface() + ["测量范围/精度等具体参数未以可抽取文本披露，待核"],
        "notes": "文档明示能力来自 p64；USB 仅用于外接键盘鼠标，不作为仪器数据接口证据。",
    },
    # ------------------------------ 微弱信号测量系列 ------------------------------ #
    {
        "product_line": "微弱信号测量系列",
        "model": "Melab",
        "product_name": "数字锁相放大器",
        "printed_pages": (65, 65),
        "pdf_pages": (68, 68),
        "anchors": ["Melab 是一款高性能、多功能数字锁相放大器"],
        "capabilities": [
            "数字锁相放大器，集可视化锁相放大器、虚拟示波器、参数扫描仪、信号发生器、数据采集、调频调幅、PID 控制器、阻抗测量于一体（文档明示）",
            "DC~1 MHz/5 MHz（需安装选件）解调频率；1 路差分电压输入端、1 路电流输入端（文档明示）",
            "4+4+4 应用模式（4 解调器+4 外参考+4 PID 控制器，需安装选件）（文档明示）",
            "输入电压噪声密度本底优于 2.4 nV/√Hz；输入电流噪声密度本底优于 15 fA/√Hz；动态储备最优大于 120 dB（文档明示）",
            "支持 Sine 与 TTL 参考信号输入输出；支持 1/1023~1023 次谐波检测（文档明示）",
            "提供 C++、Python、Labview、Matlab 语言 SDK 供二次开发（文档明示）",
        ],
        "sample_forms": [],
        "carriers": [],
        "interfaces": [],
        "software": ["图形化界面软件（文档明示）", "C++/Python/Labview/Matlab 语言 SDK（文档明示，未验证）"],
        "deployment": [],
        "limitations": [SDK_PARTIAL],
        "notes": "文档明示能力来自 p65。",
    },
    {
        "product_line": "微弱信号测量系列",
        "model": "Melab-50M",
        "product_name": "数字锁相放大器",
        "printed_pages": (66, 66),
        "pdf_pages": (69, 69),
        "anchors": ["Melab-50M 是一款高性能、多功能数字锁相放大器"],
        "capabilities": [
            "数字锁相放大器；DC~50 MHz 解调频率；2 路差分电压输入端（文档明示）",
            "4+2+4 应用模式（4 解调器+2 外参考+4 PID 控制器，需安装选件）（文档明示）",
            "动态储备最优大于 120 dB；支持 Sine 和 TTL 参考信号输入输出；支持 1/1023~1023 次谐波检测（文档明示）",
            "集锁相放大器、虚拟示波器、参数扫描仪、信号发生器、数据采集、调频调幅、PID 控制器等功能于一体；提供 SDK 便于系统集成（文档明示）",
        ],
        "sample_forms": [],
        "carriers": [],
        "interfaces": [],
        "software": ["图形化界面软件（文档明示）", "SDK（文档明示；语言与版本未单列，未验证）"],
        "deployment": [],
        "limitations": [SDK_PARTIAL],
        "notes": "文档明示能力来自 p66。",
    },
    {
        "product_line": "微弱信号测量系列",
        "model": "ASG8001",
        "product_name": "数字延时脉冲发生器",
        "printed_pages": (67, 67),
        "pdf_pages": (70, 70),
        "anchors": ["ASG8001 是一款高速、高时间分辨率、多通道数字延时脉冲发生"],
        "capabilities": [
            "数字延时脉冲发生器：8 个独立高精度时序脉冲发生通道，延时控制精度 10 ps（文档明示）",
            "方波前沿/后沿延时独立控制，控制精度 1 ns；单脉冲宽度设置范围最低 4 ns、最高 4096 s（文档明示）",
            "支持高精度自定义方波序列与连续方波发生；可产生周期方波并调节频率、占空比、延时（文档明示）",
            "应用：磁共振（EPR/NMR/ODMR）、量子计算、量子精密测量、超声波、雷达、医学成像等（文档明示）",
            "提供 Python SDK 供二次开发（文档明示）",
        ],
        "sample_forms": [],
        "carriers": [],
        "interfaces": [],
        "software": ["图形化界面软件（文档明示）", "Python SDK（文档明示，未验证）"],
        "deployment": [],
        "limitations": [SDK_PARTIAL],
        "notes": "文档明示能力来自 p67。",
    },
    {
        "product_line": "微弱信号测量系列",
        "model": "ASG8100",
        "product_name": "数字延时脉冲发生器",
        "printed_pages": (68, 68),
        "pdf_pages": (71, 71),
        "anchors": ["ASG8100 是一款高速、高时间分辨率、多通道数字延时"],
        "capabilities": [
            "数字延时脉冲发生器：8 个独立高精度时序脉冲发生通道，时序脉冲时间控制精度 1 ns（文档明示）",
            "单脉冲宽度设置范围最低 1 ns、最高 4.2 s；连续方波播放中可进行 52 ps 精度延迟调节（文档明示）",
            "支持外部可变时钟接入与分频（文档明示）",
            "提供 Python、C++ 语言 SDK 供二次开发（文档明示）",
        ],
        "sample_forms": [],
        "carriers": [],
        "interfaces": [],
        "software": ["图形化界面软件（文档明示）", "Python/C++ 语言 SDK（文档明示，未验证）"],
        "deployment": [],
        "limitations": [SDK_PARTIAL],
        "notes": "文档明示能力来自 p68。",
    },
    {
        "product_line": "微弱信号测量系列",
        "model": "ASG24100",
        "product_name": "数字延时脉冲发生器",
        "printed_pages": (69, 69),
        "pdf_pages": (72, 72),
        "anchors": ["ASG24100 是一款高速、高时间分辨率、多通道数字"],
        "capabilities": [
            "数字延时脉冲发生器：最高 24 个独立高精度时序脉冲发生通道，时间控制精度 1 ns（文档明示）",
            "每个通道提供 3.3 V 与 5 V 两种输出电平；单脉冲宽度设置范围 1 ns~4.2 s；连续方波播放中 52 ps 精度延迟调节（文档明示）",
            "支持外部可变时钟接入与分频；提供 Python、C++ 语言 SDK（文档明示）",
        ],
        "sample_forms": [],
        "carriers": [],
        "interfaces": [],
        "software": ["图形化界面软件（文档明示）", "Python/C++ 语言 SDK（文档明示，未验证）"],
        "deployment": [],
        "limitations": [SDK_PARTIAL],
        "notes": "文档明示能力来自 p69。",
    },
    {
        "product_line": "微弱信号测量系列",
        "model": "TDC0110/TDC0104",
        "product_name": "时间数字转换器",
        "printed_pages": (70, 70),
        "pdf_pages": (73, 73),
        "anchors": ["TDC0110/TDC0104 是一款紧凑高精度时间测量仪器"],
        "capabilities": [
            "紧凑高精度时间测量仪器，板卡式设计，适合时间相关单光子计数、时间间隔测量（文档明示）",
            "均方根抖动：<7 ps（TDC0104）、<17 ps（TDC0110）；死时间：5 ns（TDC0104）、14 ns（TDC0110）；时间分辨率：4 ps（TDC0104）、8 ps（TDC0110）（文档明示）",
            "1 个 Start 通道、1 个 Stop 通道；支持外触发与内触发模式，支持触发输出（文档明示）",
            "提供 C++、Python 语言 SDK（文档明示）",
        ],
        "sample_forms": [],
        "carriers": [],
        "interfaces": [],
        "software": ["图形化界面软件（文档明示）", "C++/Python 语言 SDK（文档明示，未验证）"],
        "deployment": [],
        "limitations": [SDK_PARTIAL],
        "notes": "文档明示能力来自 p70。",
    },
    {
        "product_line": "微弱信号测量系列",
        "model": "TDC0408",
        "product_name": "时间数字转换器",
        "printed_pages": (71, 71),
        "pdf_pages": (74, 74),
        "anchors": ["TDC0408 是一款具备 4 个测量通道的通用高精度时间"],
        "capabilities": [
            "4 个测量通道的通用高精度时间测量仪器；4 个 Stop 通道、1 个 Start 通道（文档明示）",
            "均方根抖动 <10 ps；死时间 <5 ns；时间分辨率 8 ps（文档明示）",
            "支持时间计数、符合计数、时间标记-时间分辨功能（文档明示）",
            "提供 Labview、Python、C++ 语言 SDK（文档明示）",
        ],
        "sample_forms": [],
        "carriers": [],
        "interfaces": [],
        "software": ["图形化界面软件（文档明示）", "Labview/Python/C++ 语言 SDK（文档明示，未验证）"],
        "deployment": [],
        "limitations": [SDK_PARTIAL],
        "notes": "文档明示能力来自 p71。",
    },
    {
        "product_line": "微弱信号测量系列",
        "model": "TDC1610",
        "product_name": "时间数字转换器",
        "printed_pages": (72, 72),
        "pdf_pages": (75, 75),
        "anchors": ["TDC1610 是一款具备 16 个测量通道的通用高精度时间"],
        "capabilities": [
            "16 个测量通道的通用高精度时间测量仪器；16 个 Stop 通道、1 个 Start 通道（文档明示）",
            "均方根抖动 <17 ps；死时间 <14 ns；时间分辨率 8 ps（文档明示）",
            "支持时间计数、符合计数、时间标记-时间分辨功能（文档明示）",
            "提供 Labview、Python、C++ 语言 SDK（文档明示）",
        ],
        "sample_forms": [],
        "carriers": [],
        "interfaces": [],
        "software": ["图形化界面软件（文档明示）", "Labview/Python/C++ 语言 SDK（文档明示，未验证）"],
        "deployment": [],
        "limitations": [SDK_PARTIAL],
        "notes": "文档明示能力来自 p72。",
    },
    {
        "product_line": "微弱信号测量系列",
        "model": "AWG4100",
        "product_name": "任意波形发生器",
        "printed_pages": (73, 73),
        "pdf_pages": (76, 76),
        "anchors": ["AWG4100 是一款多通道高性能任意波形发生器"],
        "capabilities": [
            "多通道高性能任意波形发生器：4 个独立波形输出通道（文档明示）",
            "每通道采样率 1.2 GSa/s、16 位垂直分辨率、最大 512 MSa 存储深度；模拟带宽 330 MHz（<1 Vpp）；最大输出幅度 5 Vpp（50 Ω 负载）（文档明示）",
            "每通道独立 Mark 输出与 Trigger 输入；支持函数发生、自定义波形与序列波形发生（文档明示）",
            "提供 Labview、Python、C++ 语言 SDK（文档明示）",
        ],
        "sample_forms": [],
        "carriers": [],
        "interfaces": [],
        "software": ["图形化界面软件（文档明示）", "Labview/Python/C++ 语言 SDK（文档明示，未验证）"],
        "deployment": [],
        "limitations": [SDK_PARTIAL],
        "notes": "文档明示能力来自 p73。",
    },
    # ------------------------------ 油气勘探系列 ------------------------------ #
    {
        "product_line": "油气勘探系列",
        "model": "随钻核磁共振测井仪",
        "product_name": "Nuclear Magnetic Resonance Logging While Drilling",
        "printed_pages": (74, 77),
        "pdf_pages": (77, 80),
        "anchors": ["随钻核磁共振测井仪是我公司在国内首创的自主产业化仪器"],
        "capabilities": [
            "用于油气田及可燃冰钻井过程地层地质评价，精确评估储层饱和度、孔隙度、渗透率（文档明示）",
            "孔隙度测量范围 0–100%，孔隙度测量精度 ±5%，T2 测量范围 0.5–5000 ms（文档明示）",
            "探测深度 356 mm（14 in），垂直分辨率 152 mm（6 in），数据存储时长 300 小时（文档明示）",
            "供电方式：涡轮发电机；仪器外径 6.75 英寸（172 mm）、内径 2.00 英寸（51 mm）、总长 36 ft（11 m）；最大工作温度 150 ℃、最大工作压力 20000 psi（140 MPa）（文档明示）",
            "业务范围含发电机/脉冲器等核心器件、随钻测量/通讯/供电技术、定制开发（文档明示）",
            "与中石油、中石化、中海油、中国石油大学（北京）等建立合作关系（文档明示）",
        ],
        "sample_forms": ["钻井过程地层（井下原位测量）"],
        "carriers": [],
        "interfaces": [],
        "software": [],
        "deployment": [],
        "limitations": _unknown_interface() + ["数据回传/解释软件格式与部署方式未披露，待核"],
        "notes": "文档明示能力来自 p74-77；部分页面页脚标注“版本号 V1.0(2020)”。",
    },
    # ------------------------------ 教学产品系列 ------------------------------ #
    {
        "product_line": "教学产品系列",
        "model": "金刚石量子计算教学机",
        "product_name": "金刚石量子计算教学机",
        "printed_pages": (78, 79),
        "pdf_pages": (81, 82),
        "anchors": ["金刚石量子计算教学机，是一台基于金刚石中 NV 色心和自旋磁共振为原理"],
        "capabilities": [
            "基于金刚石 NV 色心与自旋磁共振原理的量子计算教学仪器，通过激光、微波、磁场控制 NV 色心自旋（文档明示）",
            "室温大气条件运行，无需低温真空环境；桌面型设计（文档明示）",
            "由微波模块、光路模块、控制采集模块、电源模块组成，支持学生动手搭建和调试（文档明示）",
            "软件支持自定义脉冲序列编写；实验内容覆盖量子比特、量子逻辑门、量子退相干、量子算法、量子态演化、塞曼效应、电子自旋、磁共振/光探测磁共振教学、量子调控与量子精密测量教学（文档明示）",
        ],
        "sample_forms": [],
        "carriers": [],
        "interfaces": [],
        "software": ["支持自定义脉冲序列编写的教学软件（文档明示）"],
        "deployment": [],
        "limitations": _unknown_interface() + ["产品参数表为图片版式，pypdf 未抽取，待核"],
        "notes": "文档明示能力来自 p78-79。",
    },
    {
        "product_line": "教学产品系列",
        "model": "量子光学实验平台",
        "product_name": "Quantum Optics Experimental Platform",
        "printed_pages": (80, 80),
        "pdf_pages": (83, 83),
        "anchors": ["量子光学实验平台采用 BBO 参量下转换、单光子探测等技术"],
        "capabilities": [
            "采用 BBO 参量下转换、单光子探测技术，可开展量子纠缠源制备与验证、量子随机数产生等实验（文档明示）",
            "实验内容：认识基本量子光学器件、量子光学光路搭建与调试、单光子制备与探测、纠缠光子对符合计数、量子随机数（文档明示）",
            "选配实验：偏振纠缠关联、单光子符合计数、Bell 不等式验证（文档明示）",
            "实验原理示意含 CW 激光、BBO、光纤耦合器、APD、TDC1610（文档示意）",
        ],
        "sample_forms": [],
        "carriers": [],
        "interfaces": [],
        "software": [],
        "deployment": [],
        "limitations": _unknown_interface() + ["平台配置清单与交付边界未以可抽取文本单列，待核"],
        "notes": "文档明示能力来自 p80。",
    },
    {
        "product_line": "教学产品系列",
        "model": "WSD001",
        "product_name": "微弱信号检测教学实验箱",
        "printed_pages": (81, 81),
        "pdf_pages": (84, 84),
        "anchors": ["微弱信号检测教学实验箱是一款集成强噪声背景下检测微弱信号实验"],
        "capabilities": [
            "微弱信号检测教学实验箱，配合锁相放大器使用（文档明示）",
            "实验内容：强噪声背景下检测微弱信号、微小阻抗测量、变容二极管电容测量、微弱信号多谐波测量、电阻热噪声测量（文档明示）",
            "面向锁相放大器原理与应用、弱信号检测等实验教学（文档明示）",
        ],
        "sample_forms": [],
        "carriers": [],
        "interfaces": [],
        "software": [],
        "deployment": [],
        "limitations": _unknown_interface() + ["箱内模块清单、接口与供电规格未以可抽取文本披露，待核"],
        "notes": "文档明示能力来自 p81。",
    },
]


# --------------------------------------------------------------------------- #
# 抽取与构建
# --------------------------------------------------------------------------- #
def _load_pypdf():
    if PYLIBS.is_dir():
        sys.path.insert(0, str(PYLIBS))
    try:
        from pypdf import PdfReader  # type: ignore

        return PdfReader
    except ImportError:  # pragma: no cover - 构建环境异常时给出明确提示
        raise SystemExit(
            "缺少 pypdf：请确认 .tools/pylibs/pypdf 存在，或在构建环境安装 pypdf（仅构建期依赖）。"
        )


def _norm(text: str) -> str:
    """去除空白，用于文档锚点匹配（PDF 抽取常在字符间插入空格）。"""
    return re.sub(r"\s+", "", text or "")


def _extract_pages(pdf_path: Path) -> tuple[list[str], str]:
    PdfReader = _load_pypdf()
    reader = PdfReader(str(pdf_path))
    pages = [(page.extract_text() or "") for page in reader.pages]
    sha256 = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
    return pages, sha256


def _footer_page_number(text: str) -> int | None:
    """从页面文本末尾若干行解析产品册脚注页码（如 “56”）；解析不到返回 None。"""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    for line in reversed(lines[-6:]):
        if re.fullmatch(r"\d{1,3}", line):
            return int(line)
    return None


def _validate_pdf(pages: list[str]) -> None:
    if len(pages) != EXPECTED_PAGE_COUNT:
        raise SystemExit(
            f"产品册页数不符：期望 {EXPECTED_PAGE_COUNT} 页，实际 {len(pages)} 页；请确认 PDF 版本。"
        )
    first, last = _norm(pages[0]), _norm(pages[-1])
    if f"版本号{DOC_VERSION}" not in first or f"版本号{DOC_VERSION}" not in last:
        raise SystemExit(f"产品册版本号不符：期望封面/封底含 {DOC_VERSION}。")
    if _norm(VENDOR) not in first:
        raise SystemExit(f"产品册发行方不符：期望封面含 {VENDOR}。")
    if "产品手册" not in first:
        raise SystemExit("产品册封面缺少“产品手册”标识。")
    # 有脚注页码的页面必须满足“脚注页码 = 物理页序 - 3”
    checked = 0
    for idx, text in enumerate(pages, start=1):
        if idx == 1 or idx == EXPECTED_PAGE_COUNT:
            continue
        footer = _footer_page_number(text)
        if footer is None:
            continue
        expected = idx - PRINTED_PAGE_OFFSET
        if footer != expected:
            raise SystemExit(
                f"第 {idx} 页脚注页码为 {footer}，与约定偏移（物理页-{PRINTED_PAGE_OFFSET}={expected}）不符；"
                "PDF 版式或页码约定已变化，请复核。"
            )
        checked += 1
    if checked < EXPECTED_PAGE_COUNT - 10:
        raise SystemExit(f"仅 {checked} 页可解析脚注页码，页码约定无法确认。")


def _validate_rows(rows: list[dict], rules: list[dict], pages: list[str]) -> None:
    seen_models: set[str] = set()
    print_nos: set[int] = set()
    for index, (row, rule) in enumerate(zip(rows, rules), start=1):
        model = row["model"]
        if model in seen_models:
            raise SystemExit(f"型号重复：{model}")
        seen_models.add(model)
        p_start, p_end = rule["printed_pages"]
        if not (1 <= p_start <= p_end <= 84):
            raise SystemExit(f"{model}: 产品册页码范围非法 {p_start}-{p_end}")
        pdf_start, pdf_end = rule["pdf_pages"]
        if not (1 <= pdf_start <= pdf_end <= len(pages)):
            raise SystemExit(f"{model}: PDF 页序范围非法 {pdf_start}-{pdf_end}")
        expected_printed = (pdf_start - PRINTED_PAGE_OFFSET, pdf_end - PRINTED_PAGE_OFFSET)
        if expected_printed != (p_start, p_end):
            raise SystemExit(
                f"{model}: 产品册页码 {p_start}-{p_end} 与 PDF 页序 {pdf_start}-{pdf_end} 偏移不符。"
            )
        text = _norm("".join(pages[pdf_start - 1:pdf_end]))
        for anchor in rule["anchors"]:
            if _norm(anchor) not in text:
                raise SystemExit(
                    f"{model}: 在 PDF 第 {pdf_start}-{pdf_end} 页未找到锚点“{anchor}”；"
                    "PDF 内容或页码已变化，拒绝输出过期内容。"
                )
        page_label = f"{p_start}-{p_end}" if p_start != p_end else str(p_start)
        if not page_label:
            raise SystemExit(f"{model}: page 为空")
        row["page"] = page_label
        row["source_ref"] = f"产品全册 p{page_label}"
        if not row["source_ref"]:
            raise SystemExit(f"{model}: source_ref 为空")
        if row["interface_verified"]:
            raise SystemExit(f"{model}: interface_verified 必须为 false（无接口验证记录）")
        if not row["capabilities"]:
            raise SystemExit(f"{model}: capabilities 不得为空；未识别能力不写该行")
        print_nos.add(index)


def _build_object(pages: list[str], sha256: str) -> dict:
    rows: list[dict] = []
    for index, rule in enumerate(PRODUCT_ROWS, start=1):
        row = {
            "row_no": index,
            "product_line": rule["product_line"],
            "model": rule["model"],
            "product_name": rule["product_name"],
            "sample_forms": list(rule["sample_forms"]),
            "carriers": list(rule["carriers"]),
            "interfaces": list(rule["interfaces"]),
            "software": list(rule["software"]),
            "deployment": list(rule["deployment"]),
            "limitations": list(rule["limitations"]),
            "capabilities": list(rule["capabilities"]),
            "page": "",
            "source_ref": "",
            "verified_links": [],
            "interface_verified": False,
            "notes": rule["notes"],
        }
        rows.append(row)
    _validate_rows(rows, PRODUCT_ROWS, pages)
    row_nos = [row["row_no"] for row in rows]
    if row_nos != list(range(1, len(rows) + 1)):
        raise SystemExit("row_no 必须唯一且从 1 连续递增。")
    return {
        "version": DOC_VERSION,
        "vendor": VENDOR,
        "source_document": SOURCE_DOCUMENT,
        "published_date": PUBLISHED_DATE,
        "documented_only": True,
        "page_count": EXPECTED_PAGE_COUNT,
        "printed_page_offset": PRINTED_PAGE_OFFSET,
        "source_sha256": sha256,
        "extraction_method": (
            "pypdf 逐页 extract_text() 抽取；产品行按产品标题与参数表人工规则整理；"
            "仅写入文档明示的能力/参数，接口、授权、数据部署与已验证联接未披露项留空并记待核。"
        ),
        "known_gaps": list(KNOWN_GAPS),
        "notes": (
            "本表来自《「国仪量子」产品全册20260424》（V-2026.04）的文档抽取作业，只记录文档明示能力；"
            "接口与数据部署证据缺失，集成分 4/5 不可评。构建脚本 scripts/build_device_table.py 可重跑，输出幂等。"
        ),
        "rows": rows,
    }


def _dump(obj: dict) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建国仪量子产品册设备表（V-2026.04）")
    parser.add_argument("--check", action="store_true", help="只校验已提交 JSON 是否与重新生成结果一致")
    parser.add_argument("--pdf", default=str(PDF_PATH), help="产品册 PDF 路径（默认仓库根目录）")
    args = parser.parse_args(argv)

    pdf_path = Path(args.pdf)
    if not pdf_path.exists():
        raise SystemExit(f"未找到产品册 PDF：{pdf_path}")
    pages, sha256 = _extract_pages(pdf_path)
    _validate_pdf(pages)
    obj = _build_object(pages, sha256)
    rendered = _dump(obj)

    if args.check:
        if not OUT_PATH.exists():
            raise SystemExit(f"未找到已提交设备表：{OUT_PATH}")
        current = OUT_PATH.read_text(encoding="utf-8")
        if current != rendered:
            raise SystemExit(
                f"设备表与重新生成结果不一致：{OUT_PATH}；请运行 python scripts/build_device_table.py 更新。"
            )
        print(f"[check] {OUT_PATH.relative_to(ROOT)} 与重新生成结果一致（{len(obj['rows'])} 行）。")
        return 0

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(rendered, encoding="utf-8")
    lines = sorted({row["product_line"] for row in obj["rows"]})
    print(f"[write] {OUT_PATH.relative_to(ROOT)}")
    print(f"  version={obj['version']} rows={len(obj['rows'])} product_lines={len(lines)}")
    print(f"  product_lines={'; '.join(lines)}")
    for row in obj["rows"]:
        print(f"  {row['row_no']:>2} {row['model']}  p{row['page']}  capabilities={len(row['capabilities'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
