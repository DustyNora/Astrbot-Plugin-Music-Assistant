"""LX 音质档位、别名与降级链的统一规则。

栖弦等新版 LX 脚本声明了母带、全景声、沉浸环绕、Hi-Res 等十余档音质，
不同平台叫法还不一样（例如网易云 ``jymaster``、QQ 的 ``atmos_plus``、
脚本里的 ``flac24bit`` / ``hires``）。这里集中维护档位元数据、rank 和
别名，让解析链、运行时校验、探测与界面共用同一套排序，避免出现
“某档位只在某个模块认识”的割裂。
"""

from __future__ import annotations

from dataclasses import dataclass

FALLBACK_MODES: tuple[str, ...] = ("step_by_step", "direct_128k", "off")
DEFAULT_FALLBACK_MODE = "step_by_step"


@dataclass(frozen=True, slots=True)
class QualityInfo:
    """一档音质的展示信息与排序权重。"""

    id: str
    label: str
    short: str
    rank: int
    mime: str = "audio/mpeg"


QUALITY_META: dict[str, QualityInfo] = {
    "master": QualityInfo("master", "臻品母带（Master）", "Master", 1000, "audio/flac"),
    "jymaster": QualityInfo("jymaster", "超清母带", "超清母带", 990, "audio/flac"),
    "viper_tape": QualityInfo("viper_tape", "蝰蛇母带", "蝰蛇母带", 980, "audio/flac"),
    "atmos_plus": QualityInfo("atmos_plus", "臻品全景声", "Atmos+", 920, "audio/flac"),
    "atmos_2": QualityInfo("atmos_2", "臻品全景声 2.0", "Atmos 2.0", 910, "audio/flac"),
    "atmos": QualityInfo("atmos", "杜比全景声（Atmos）", "Atmos", 880, "audio/mp4"),
    "dolby": QualityInfo("dolby", "杜比全景声", "Dolby", 870, "audio/mp4"),
    "vivid": QualityInfo("vivid", "臻音全景声", "Vivid", 865, "audio/mp4"),
    "sky": QualityInfo("sky", "沉浸环绕声", "Sky", 860, "audio/flac"),
    "viper_atmos": QualityInfo("viper_atmos", "蝰蛇全景声", "蝰蛇全景", 850, "audio/flac"),
    "jyeffect": QualityInfo("jyeffect", "高清臻音", "臻音", 820, "audio/flac"),
    "viper_clear": QualityInfo("viper_clear", "蝰蛇超清", "蝰蛇超清", 810, "audio/flac"),
    "flac24bit": QualityInfo("flac24bit", "24bit 无损", "24Bit", 760, "audio/flac"),
    "hires": QualityInfo("hires", "Hi-Res 无损", "Hi-Res", 750, "audio/flac"),
    "flac": QualityInfo("flac", "无损（FLAC）", "FLAC", 600, "audio/flac"),
    "wav": QualityInfo("wav", "WAV 无损", "WAV", 590, "audio/wav"),
    "ape": QualityInfo("ape", "APE 无损", "APE", 580, "audio/ape"),
    "320k": QualityInfo("320k", "高音质（320kbps）", "320K", 400, "audio/mpeg"),
    "256k": QualityInfo("256k", "HQ 256k", "256K", 350, "audio/mpeg"),
    "192k": QualityInfo("192k", "HQ 192k", "192K", 300, "audio/mpeg"),
    "ogg": QualityInfo("ogg", "OGG 品质", "OGG", 260, "audio/ogg"),
    "aac": QualityInfo("aac", "AAC 品质", "AAC", 250, "audio/aac"),
    "m4a": QualityInfo("m4a", "M4A 品质", "M4A", 240, "audio/mp4"),
    "160k": QualityInfo("160k", "标准 160k", "160K", 230, "audio/mpeg"),
    "128k": QualityInfo("128k", "标准（128kbps）", "128K", 200, "audio/mpeg"),
    "96k": QualityInfo("96k", "省流量 96k", "96K", 150, "audio/mpeg"),
}

# 从高到低的全量排序（含小众/编解码档位，用于别名匹配与扫描）。
QUALITY_ORDER: tuple[str, ...] = tuple(
    item.id for item in sorted(QUALITY_META.values(), key=lambda info: -info.rank)
)

# 配置面板与界面暴露的常用档位（对齐栖弦脚本 sourceConfig 的并集）。
LX_QUALITY_CHOICES: tuple[str, ...] = (
    "master",
    "jymaster",
    "atmos_plus",
    "atmos",
    "sky",
    "jyeffect",
    "flac24bit",
    "hires",
    "flac",
    "320k",
    "128k",
)

# 用户/官方音源常用的单值别名 -> LX 档位代码。
QUALITY_ALIASES: dict[str, str] = {
    "standard": "128k",
    "128": "128k",
    "high": "320k",
    "320": "320k",
    "hq": "320k",
    "sq": "flac",
    "lossless": "flac",
    "无损": "flac",
    "hi-res": "hires",
    "hi_res": "hires",
    "24bit": "flac24bit",
    "24-bit": "flac24bit",
    "母带": "master",
    "超清母带": "jymaster",
    "surround": "atmos",
    "全景声": "atmos",
    "沉浸声": "sky",
    "标准": "128k",
    "高音质": "320k",
}

# 目标档位 -> 可接受的其他写法（按优先级排序，来自 LX 音源加载器）。
QUALITY_FALLBACK_ALIASES: dict[str, tuple[str, ...]] = {
    "master": ("master", "jymaster", "viper_tape"),
    "jymaster": ("jymaster", "master", "viper_tape"),
    "viper_tape": ("viper_tape", "master", "jymaster"),
    "atmos_plus": ("atmos_plus", "atmos_2", "atmos", "dolby", "sky", "viper_atmos"),
    "atmos_2": ("atmos_2", "atmos_plus", "atmos", "dolby"),
    "atmos": ("atmos", "dolby", "atmos_plus", "sky", "viper_atmos", "jyeffect"),
    "dolby": ("dolby", "atmos", "atmos_plus", "sky", "viper_atmos"),
    "sky": ("sky", "atmos", "dolby", "jyeffect", "viper_atmos"),
    "viper_atmos": ("viper_atmos", "atmos", "dolby", "sky"),
    "jyeffect": ("jyeffect", "viper_clear", "sky", "atmos"),
    "viper_clear": ("viper_clear", "jyeffect", "flac24bit", "hires"),
    "flac24bit": ("flac24bit", "hires"),
    "hires": ("hires", "flac24bit"),
    "flac": ("flac", "wav", "ape"),
    "320k": ("320k", "192k"),
    "192k": ("192k", "320k", "128k"),
    "128k": ("128k",),
}

# LX 子平台在不同脚本里的别名（网易云/QQ 等常见写法）。
SOURCE_ALIASES: dict[str, tuple[str, ...]] = {
    "wy": ("wy", "netease", "ncm", "wyy"),
    "netease": ("netease", "wy", "ncm", "wyy"),
    "wyy": ("wyy", "wy", "netease", "ncm"),
    "ncm": ("ncm", "wy", "netease", "wyy"),
    "tx": ("tx", "qq", "qqmusic", "tencent"),
    "qq": ("qq", "tx", "qqmusic", "tencent"),
    "qqmusic": ("qqmusic", "tx", "qq", "tencent"),
    "tencent": ("tencent", "tx", "qq", "qqmusic"),
    "kg": ("kg", "kugou"),
    "kugou": ("kugou", "kg"),
    "kw": ("kw", "kuwo"),
    "kuwo": ("kuwo", "kw"),
    "mg": ("mg", "migu"),
    "migu": ("migu", "mg"),
    "qs": ("qs", "sd", "qishui", "soda"),
    "sd": ("sd", "qs", "qishui", "soda"),
    "qishui": ("qishui", "qs", "sd", "soda"),
    "soda": ("soda", "qs", "sd", "qishui"),
    "bili": ("bili", "bilibili"),
    "bilibili": ("bilibili", "bili"),
}


def normalize_quality(quality: str | None) -> str:
    """把调用方写法归一成 LX 音质代码（未知值原样小写返回）。"""
    raw = str(quality or "").strip().lower()
    return QUALITY_ALIASES.get(raw, raw)


def describe_quality(code: str | None) -> QualityInfo:
    """返回档位元数据；未知代码按名字推断 rank，保证可比较。"""
    raw = str(code or "").strip()
    key = normalize_quality(raw)
    known = QUALITY_META.get(key)
    if known is not None:
        return QualityInfo(raw or key, known.label, known.short, known.rank, known.mime)
    lowered = key
    rank = 500
    mime = "audio/mpeg"
    if "master" in lowered:
        rank, mime = 950, "audio/flac"
    elif "atmos" in lowered or "dolby" in lowered:
        rank, mime = 840, "audio/mp4"
    elif "hires" in lowered or "24bit" in lowered:
        rank, mime = 740, "audio/flac"
    elif "flac" in lowered or "lossless" in lowered:
        rank, mime = 600, "audio/flac"
    elif "wav" in lowered:
        rank, mime = 590, "audio/wav"
    elif "320" in lowered:
        rank = 400
    elif "256" in lowered:
        rank = 350
    elif "192" in lowered:
        rank = 300
    elif "160" in lowered:
        rank = 230
    elif "128" in lowered:
        rank = 200
    elif lowered.endswith("k") and lowered[:-1].isdigit():
        rank = max(50, min(450, round(int(lowered[:-1]) * 1.25)))
    return QualityInfo(
        id=raw or key,
        label=(raw or key).upper() or "AUTO",
        short=(raw or key).upper() or "AUTO",
        rank=rank,
        mime=mime,
    )


def quality_rank(code: str | None) -> int:
    """档位排序值；未知/空值按 500 处理。"""
    return describe_quality(code).rank


def quality_label(code: str | None, *, short: bool = False) -> str:
    """档位中文标签；``short`` 返回适合徽章的短标签。"""
    info = describe_quality(code)
    if info.id in QUALITY_META or normalize_quality(info.id) in QUALITY_META:
        key = normalize_quality(info.id)
        known = QUALITY_META[key]
        return known.short if short else known.label
    return info.label


def resolve_declared_quality(target: str | None, declared: object) -> str | None:
    """在脚本声明的音质列表里找到目标档位（支持别名，不升档）。

    Returns:
        脚本声明的原始写法；没有匹配时返回 None。
    """
    if not isinstance(declared, (list, tuple)) or not declared:
        return None
    by_lower: dict[str, str] = {}
    for item in declared:
        text = str(item or "").strip()
        if text:
            by_lower[text.lower()] = text
    wanted = normalize_quality(target)
    if not wanted:
        return None
    target_rank = quality_rank(wanted)
    candidates = QUALITY_FALLBACK_ALIASES.get(wanted, (wanted,))
    for alias in candidates:
        found = by_lower.get(alias)
        if found and quality_rank(found) <= target_rank:
            return found
    found = by_lower.get(wanted)
    if found:
        return found
    return None


def align_quality(target: str | None, declared: object) -> str | None:
    """请求音质对齐到脚本声明：直接命中或别名命中，否则取不超过目标的最高档。

    与 :func:`build_quality_chain` 的区别是不生成完整链，适合单次查询。
    """
    matched = resolve_declared_quality(target, declared)
    if matched:
        return matched
    if not isinstance(declared, (list, tuple)) or not declared:
        return None
    target_rank = quality_rank(target)
    options = [
        str(item)
        for item in declared
        if str(item or "").strip() and quality_rank(item) <= target_rank
    ]
    if not options:
        return None
    options.sort(key=lambda item: -quality_rank(item))
    return options[0]


def build_quality_chain(
    requested: str | None,
    declared: object,
    fallback_mode: str | None = DEFAULT_FALLBACK_MODE,
) -> list[str]:
    """按脚本声明构造「只降不升」的音质尝试序列。

    规则对齐 LX 音源加载器：
    - 只在脚本确实声明的档位里选择，绝不请求脚本未声明的音质；
    - 任何候选的 rank 都不高于请求档位（不会拿 24bit 顶替 128k 请求）；
    - ``step_by_step`` 逐级降级；``direct_128k`` 失败后只再试 128k；
      ``off`` 只保留首个目标档位。
    """
    source = [str(item).strip().lower() for item in (declared or ()) if str(item).strip()]
    if not source:
        source = ["128k", "320k", "flac", "flac24bit"]
    seen: set[str] = set()
    supported: list[str] = []
    for item in source:
        key = normalize_quality(item)
        if key and key not in seen:
            seen.add(key)
            supported.append(key)
    supported.sort(key=lambda item: -quality_rank(item))

    target = normalize_quality(requested) or "flac"
    target_rank = quality_rank(target)
    direct = resolve_declared_quality(target, supported)
    if direct:
        direct = normalize_quality(direct)
    below_or_equal = [item for item in supported if quality_rank(item) <= target_rank]
    primary = direct or (below_or_equal[0] if below_or_equal else None)
    if not primary:
        return []

    mode = parse_fallback_mode(fallback_mode)
    if mode == "off":
        return [primary]

    if mode == "direct_128k":
        chain = [primary]
        if quality_rank(primary) > quality_rank("128k"):
            exact = next((item for item in supported if item == "128k"), None)
            if exact is None:
                lower = [item for item in supported if quality_rank(item) <= quality_rank("128k")]
                exact = lower[0] if lower else None
            if exact and exact != primary:
                chain.append(exact)
        return chain

    chain: list[str] = []
    for item in [primary, *below_or_equal]:
        if item not in chain:
            chain.append(item)
    return chain


def parse_fallback_mode(value: str | None) -> str:
    """解析音质降级模式，未知值回落到逐级降级。"""
    text = str(value or "").strip().lower()
    return text if text in FALLBACK_MODES else DEFAULT_FALLBACK_MODE


def source_aliases(source: str | None) -> tuple[str, ...]:
    """返回子平台标识的可接受写法（原写法排在最前）。"""
    raw = str(source or "").strip().lower()
    if not raw:
        return ()
    return SOURCE_ALIASES.get(raw, (raw,))


def resolve_source_key(sources: dict | None, source: str | None) -> str | None:
    """在脚本声明的 sources 字典里找到对应子平台的键。"""
    if not isinstance(sources, dict):
        return None
    for candidate in source_aliases(source):
        if candidate in sources:
            return candidate
    return None


__all__ = [
    "DEFAULT_FALLBACK_MODE",
    "FALLBACK_MODES",
    "LX_QUALITY_CHOICES",
    "QUALITY_ALIASES",
    "QUALITY_FALLBACK_ALIASES",
    "QUALITY_META",
    "QUALITY_ORDER",
    "SOURCE_ALIASES",
    "QualityInfo",
    "align_quality",
    "build_quality_chain",
    "describe_quality",
    "normalize_quality",
    "parse_fallback_mode",
    "quality_label",
    "quality_rank",
    "resolve_declared_quality",
    "resolve_source_key",
    "source_aliases",
]
