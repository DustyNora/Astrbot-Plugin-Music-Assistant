"""LX 音源三级回退顺序的纯逻辑：音质 → 子平台 → 脚本。

三级含义（优先级从先到后）：
1. 降音质：同一脚本、同一子平台内按 flac24bit → flac → 320k → 128k 降级；
2. 跨平台：换下一个子平台（wy/tx/kg/kw/qs/mg），同样从高音质试起；
3. 跨脚本：所有子平台都不行时，换下一个内置 LX 脚本重来。

跨脚本与降级的先后顺序可选（``strategy``）：
- ``quality_first``（默认）：先把当前脚本的音质降到底，再跨平台，最后跨脚本；
- ``script_first``：保高音质，先在每个脚本上试当前音质，全失败了才降一档。

两项可配置：
- 跨平台顺序 ``platform_order``：逗号分隔的子平台 ID；
- 跨脚本顺序 ``script_order``：逗号分隔的内置脚本 ID，``all`` 表示全部已启用脚本。
另支持 ``platform_sources``：``平台=脚本`` 形式，为子平台指定优先脚本
（如 ``wy=huibi,tx=molan``），跨平台到该平台时先切到指定脚本再解析。

本模块只做字符串解析与计划生成，不碰网络，便于离线测试。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

# 默认子平台顺序（网易/QQ/酷狗/酷我/汽水/咪咕）
DEFAULT_PLATFORM_ORDER: tuple[str, ...] = ("wy", "tx", "kg", "kw", "qs", "mg")
KNOWN_PLATFORMS: frozenset[str] = frozenset(DEFAULT_PLATFORM_ORDER)

# 统一聚合音源的 ID：原先分散的多条聚合通道已合并为它，旧 ID 仅作兼容别名。
AGGREGATE_SOURCE_ID = "aggregate"
LEGACY_BUILTIN_ALIASES: dict[str, str] = {
    "qdy": AGGREGATE_SOURCE_ID,
    "xinghai": AGGREGATE_SOURCE_ID,
    "feichangdao": AGGREGATE_SOURCE_ID,
    "xinglan": AGGREGATE_SOURCE_ID,
    "jiexiang": AGGREGATE_SOURCE_ID,
    "qingliang": AGGREGATE_SOURCE_ID,
    "huibq": AGGREGATE_SOURCE_ID,
}


def canonical_builtin_id(value: str | None) -> str:
    """把内置音源 ID（含旧版聚合音源别名）归一成当前规范 ID。"""
    raw = str(value or "").strip().lower()
    return LEGACY_BUILTIN_ALIASES.get(raw, raw)

STRATEGY_QUALITY_FIRST = "quality_first"
"""同脚本先降级：当前脚本的音质全部试完，再跨平台、跨脚本。"""
STRATEGY_SCRIPT_FIRST = "script_first"
"""跨脚本保高音质：每个脚本先试当前音质，全都失败后才降一档。"""
STRATEGIES: tuple[str, ...] = (STRATEGY_QUALITY_FIRST, STRATEGY_SCRIPT_FIRST)

_STRATEGY_ALIASES: dict[str, str] = {
    "": STRATEGY_QUALITY_FIRST,
    "quality": STRATEGY_QUALITY_FIRST,
    "quality_first": STRATEGY_QUALITY_FIRST,
    "same_script": STRATEGY_QUALITY_FIRST,
    "script": STRATEGY_SCRIPT_FIRST,
    "script_first": STRATEGY_SCRIPT_FIRST,
    "high_quality": STRATEGY_SCRIPT_FIRST,
}


def parse_strategy(value: str | None) -> str:
    """解析「跨脚本 vs 降级」优先级，未知值回落到默认策略。"""
    return _STRATEGY_ALIASES.get(str(value or "").strip().lower(), STRATEGY_QUALITY_FIRST)



@dataclass(frozen=True, slots=True)
class ResolvePlan:
    """一次解析尝试：用哪个脚本、在哪个子平台、以什么音质。"""

    script: str
    """内置脚本 ID，空串表示沿用当前已加载的音源（订阅/本地/当前内置）。"""

    platform: str
    """LX 子平台 ID（wy/tx/...）。"""

    quality: str
    """本次尝试的音质档位。"""

    @property
    def switched_script(self) -> bool:
        return bool(self.script)


def _split_ids(value: str | None) -> list[str]:
    """解析逗号分隔的 ID 列表，去空去重保序。"""
    if not value:
        return []
    seen: set[str] = set()
    result: list[str] = []
    for raw in str(value).replace("，", ",").split(","):
        item = raw.strip().lower()
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result


def parse_platform_order(value: str | None) -> list[str]:
    """解析跨平台顺序；只保留已知子平台，未知项丢弃，为空则返回默认值。"""
    parsed = [p for p in _split_ids(value) if p in KNOWN_PLATFORMS]
    if not parsed:
        return list(DEFAULT_PLATFORM_ORDER)
    # 补上没写出来的平台，保证覆盖完整
    return parsed + [p for p in DEFAULT_PLATFORM_ORDER if p not in parsed]


def parse_script_order(value: str | None) -> list[str]:
    """解析跨脚本顺序；空串表示不额外切换脚本。"""
    return _split_ids(value)


def parse_platform_sources(value: str | None) -> dict[str, str]:
    """解析 ``平台=脚本`` 映射，如 ``wy=huibi,tx=molan``。

    非法片段忽略；脚本值填 none/auto 视为「不指定」。
    """
    result: dict[str, str] = {}
    if not value:
        return result
    for raw in str(value).replace("，", ",").split(","):
        if "=" not in raw:
            continue
        platform, _, script = raw.partition("=")
        platform = platform.strip().lower()
        script = script.strip().lower()
        if platform not in KNOWN_PLATFORMS or not script:
            continue
        if script in ("none", "auto", "current"):
            result.pop(platform, None)
        else:
            result[platform] = script
    return result


def build_fallback_plan(
    *,
    qualities: Iterable[str],
    platforms: Iterable[str] | None = None,
    scripts: Iterable[str] | None = None,
    platform_sources: dict[str, str] | None = None,
    origin_platform: str = "",
    current_script: str = "",
    strategy: str = STRATEGY_QUALITY_FIRST,
) -> list[ResolvePlan]:
    """生成三级回退计划；``strategy`` 决定「脚本」与「音质」谁在外层。

    Args:
        qualities: 音质降级序列（高→低），每个平台/脚本组合都会完整走一遍。
        platforms: 子平台尝试顺序，None 用默认。
        scripts: 跨脚本顺序，空序列表示只沿用当前音源。
        platform_sources: 子平台→指定脚本映射，指定者优先于通用脚本序列。
        origin_platform: 原曲所属子平台，排在最前（其余按 platforms 顺序）。
        current_script: 当前加载的脚本 ID；脚本序列里会跳过它（当前轮已试过）。
        strategy: ``quality_first`` 先降音质再跨脚本；``script_first`` 跨脚本
            保高音质，音质降级放在最外层。

    Returns:
        去重后的尝试计划列表。
    """
    quality_list = list(qualities)
    if not quality_list:
        return []

    platform_list = list(platforms) if platforms is not None else parse_platform_order(None)
    if origin_platform in platform_list:
        platform_list = [origin_platform] + [p for p in platform_list if p != origin_platform]

    sources = dict(platform_sources or {})
    script_list = list(scripts or [])

    # 先排「脚本 × 平台」组合对，音质稍后按策略决定放在哪一层。
    pairs: list[tuple[str, str]] = []
    seen_pairs: set[tuple[str, str]] = set()

    def add_pair(script: str, platform: str) -> None:
        key = (script, platform)
        if key in seen_pairs:
            return
        seen_pairs.add(key)
        pairs.append(key)

    # 第 1、2 级：当前音源下先跨平台（音质在更内层）。
    # 平台若指定了脚本且不同于当前脚本，则该平台改由指定脚本处理；
    # 但当前音源这一轮（含原曲）仍先用已加载的音源试，避免刚加载就切换。
    for platform in platform_list:
        add_pair("", platform)
        assigned = sources.get(platform, "")
        if assigned and assigned != current_script:
            add_pair(assigned, platform)

    # 第 3 级：跨脚本。按自定义顺序，每个脚本对所有子平台重来一遍。
    for script in script_list:
        if script == current_script:
            continue
        for platform in platform_list:
            add_pair(script, platform)

    plans: list[ResolvePlan] = []
    seen: set[tuple[str, str, str]] = set()

    def add(script: str, platform: str, quality: str) -> None:
        key = (script, platform, quality)
        if key in seen:
            return
        seen.add(key)
        plans.append(ResolvePlan(script=script, platform=platform, quality=quality))

    if strategy == STRATEGY_SCRIPT_FIRST:
        # 音质在最外层：每档音质把所有脚本/平台试一遍，才降下一档
        for quality in quality_list:
            for script, platform in pairs:
                add(script, platform, quality)
    else:
        # 默认：脚本/平台在外，音质在内，先把当前脚本的音质降到底
        for script, platform in pairs:
            for quality in quality_list:
                add(script, platform, quality)
    return plans
