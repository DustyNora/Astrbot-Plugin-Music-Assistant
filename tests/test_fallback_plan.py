"""LX 三级回退顺序（音质→子平台→脚本）的离线单元测试。"""

from __future__ import annotations

from core.fallback_plan import (
    DEFAULT_PLATFORM_ORDER,
    ResolvePlan,
    STRATEGY_SCRIPT_FIRST,
    build_fallback_plan,
    parse_platform_order,
    parse_platform_sources,
    parse_script_order,
)


def test_parse_platform_order_default_and_custom() -> None:
    assert parse_platform_order(None) == list(DEFAULT_PLATFORM_ORDER)
    assert parse_platform_order("") == list(DEFAULT_PLATFORM_ORDER)
    # 自定义在前，未列出的平台补齐在后
    ordered = parse_platform_order("tx,wy")
    assert ordered[:2] == ["tx", "wy"]
    assert set(ordered) == set(DEFAULT_PLATFORM_ORDER)
    # 未知平台丢弃
    assert "xx" not in parse_platform_order("xx,wy")
    # 中文逗号也能解析
    assert parse_platform_order("kg，tx")[:2] == ["kg", "tx"]


def test_parse_script_order() -> None:
    assert parse_script_order(None) == []
    assert parse_script_order("huibi, molan,huibi") == ["huibi", "molan"]


def test_parse_platform_sources() -> None:
    sources = parse_platform_sources("wy=huibi,tx=molan,bad,kg=none")
    assert sources == {"wy": "huibi", "tx": "molan"}
    assert parse_platform_sources(None) == {}


def test_build_plan_nesting_quality_then_platform_then_script() -> None:
    """内层音质、中层平台、外层脚本：先降音质，再跨平台，最后跨脚本。"""
    plan = build_fallback_plan(
        qualities=["flac", "320k", "128k"],
        platforms=["wy", "tx"],
        scripts=["huibi"],
        origin_platform="wy",
        current_script="qdy",
    )
    assert plan
    # 第一轮当前脚本（script=""）：wy 的三级音质在前，然后 tx
    first_round = [p for p in plan if not p.switched_script]
    assert [(p.platform, p.quality) for p in first_round] == [
        ("wy", "flac"), ("wy", "320k"), ("wy", "128k"),
        ("tx", "flac"), ("tx", "320k"), ("tx", "128k"),
    ]
    # 第二轮跨脚本 huibi：同样先 wy 全音质再 tx
    second_round = [p for p in plan if p.script == "huibi"]
    assert [p.quality for p in second_round[:3]] == ["flac", "320k", "128k"]
    assert {p.platform for p in second_round} == {"wy", "tx"}


def test_script_first_keeps_high_quality_across_script_priority() -> None:
    plan = build_fallback_plan(
        qualities=["flac", "320k"],
        platforms=["wy"],
        scripts=["", "huibi"],
        current_script="qdy",
        strategy=STRATEGY_SCRIPT_FIRST,
    )
    assert [(item.script, item.quality) for item in plan] == [
        ("", "flac"),
        ("huibi", "flac"),
        ("", "320k"),
        ("huibi", "320k"),
    ]


def test_build_plan_platform_sources_adds_assigned_script() -> None:
    """各平台指定音源：指定脚本会加入该平台的尝试序列。"""
    plan = build_fallback_plan(
        qualities=["flac", "128k"],
        platforms=["wy", "tx"],
        scripts=[],
        platform_sources={"wy": "huibi"},
        origin_platform="wy",
        current_script="qdy",
    )
    assigned = [p for p in plan if p.script == "huibi" and p.platform == "wy"]
    assert [p.quality for p in assigned] == ["flac", "128k"]
    # tx 没有指定脚本，不应出现 huibi
    assert not [p for p in plan if p.script == "huibi" and p.platform == "tx"]


def test_build_plan_dedupes_and_skips_current_script() -> None:
    plan = build_fallback_plan(
        qualities=["flac"],
        platforms=["wy"],
        scripts=["qdy", "molan"],  # qdy 是当前脚本，应跳过
        origin_platform="wy",
        current_script="qdy",
    )
    assert not [p for p in plan if p.script == "qdy"]
    assert len(plan) == len(set((p.script, p.platform, p.quality) for p in plan))


def test_build_plan_empty_qualities() -> None:
    assert build_fallback_plan(qualities=[]) == []
