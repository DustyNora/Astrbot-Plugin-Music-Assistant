from __future__ import annotations

"""音源平台 / 音质可用性检测。

探测流程：对当前生效音源的每个平台，先用插件自带的搜索适配器找一首真实歌曲，
再让音源的解析通道按音质从高到低逐档解析；哪一档能拿到播放地址、用了哪条
通道、耗时多少，都会记录下来。结果缓存到 ``<data_dir>/lx_probe.json``，
控制台直接读缓存，手动触发时才重新探测。

探测使用独立的超时与健康状态，不影响正式点歌时的通道冷却。
"""

import asyncio
import json
import time
from pathlib import Path
from typing import Any

from astrbot.api import logger

from .lx_channels import RESOLVERS, ChannelContext, channels_for
from .quality import QUALITY_ORDER as ALL_QUALITY_ORDER, describe_quality, quality_rank

PROBE_KEYWORD = "晴天 周杰伦"
QUALITY_ORDER: tuple[str, ...] = ALL_QUALITY_ORDER
PLATFORM_LABELS: dict[str, str] = {
    "wy": "网易云",
    "tx": "QQ音乐",
    "kg": "酷狗",
    "kw": "酷我",
    "mg": "咪咕",
    "qs": "汽水",
}


def _quality_label(code: str) -> str:
    """探测结果里用的音质短标签（保留旧四档的中文简写）。"""
    legacy = {"flac24bit": "24bit", "flac": "无损", "320k": "320k", "128k": "128k"}
    return legacy.get(code) or describe_quality(code).short


QUALITY_LABELS: dict[str, str] = {
    code: _quality_label(code) for code in QUALITY_ORDER
}
MAX_CHANNELS_PER_QUALITY = 3
PROBE_TIMEOUT = 8.0


class SourceProbe:
    """Run and cache platform/quality availability checks for the LX source."""

    STALE_AFTER = 6 * 60 * 60

    def __init__(self, data_dir: Path | None):
        self.cache_path = Path(data_dir) / "lx_probe.json" if data_dir else None

    # ---------- cache ----------

    def cached(self) -> dict[str, Any] | None:
        """Return the last probe result, flagged stale after six hours."""
        if self.cache_path is None:
            return None
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        data = dict(data)
        age = max(0, int(time.time() - int(data.get("probed_at") or 0)))
        data["age"] = age
        data["stale"] = age > self.STALE_AFTER
        return data

    def _save(self, result: dict[str, Any]) -> None:
        if self.cache_path is None:
            return
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.cache_path.with_suffix(".tmp")
            temp.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            temp.replace(self.cache_path)
        except OSError as exc:
            logger.warning(f"LX probe result could not be saved: {exc}")

    @staticmethod
    def pick_best_source(result: dict[str, Any]) -> str | None:
        """从自动匹配结果里选出一个覆盖最广、音质最高的内置音源。

        评分：每个平台按能解析的最高音质打分（按统一 rank 顺序，越高越占优），
        取各音源所有平台得分之和，最高者胜出；并列时优先覆盖平台更多的那一个。
        """
        if not result or not result.get("auto"):
            return None
        quality_score = {
            code: len(QUALITY_ORDER) - index
            for index, code in enumerate(QUALITY_ORDER)
        }
        scores: dict[str, tuple[int, int]] = {}
        for source_id, detail in (result.get("sources") or {}).items():
            total = 0
            covered = 0
            for platform_info in (detail.get("platforms") or {}).values():
                best = 0
                for quality, entry in (platform_info.get("qualities") or {}).items():
                    if entry.get("ok"):
                        best = max(
                            best,
                            quality_score.get(quality) or quality_rank(quality),
                        )
                total += best
                if best:
                    covered += 1
            scores[source_id] = (total, covered)
        if not scores:
            return None
        # 按（总分，覆盖平台数）降序，取第一
        return max(scores, key=lambda key: scores[key])

    # ---------- probe ----------

    async def run(self, player, source_id: str | None = None) -> dict[str, Any]:
        """Probe every platform of a source.

        Args:
            player: The LX adapter (for search adapters and the request client).
            source_id: ``None`` probes the active source; a built-in source id
                probes that specific profile; ``"auto"`` probes every built-in
                source and returns a per-platform best-source summary.
        """
        if source_id == "auto":
            return await self._run_all_builtin(player)

        source = await self._resolve_source(player, source_id)
        if source is None:
            result: dict[str, Any] = {
                "probed_at": int(time.time()),
                "source": str(source_id or "?"),
                "error": "未知音源",
                "platforms": {},
            }
            self._save(result)
            return result
        return await self._probe_source(player, source, persist=True)

    async def _resolve_source(self, player, source_id: str | None) -> dict | None:
        """Return the source dict for the active source or a named built-in."""
        if not source_id:
            return await player._ensure_subscription()
        options_getter = getattr(player, "builtin_options", None)
        options = options_getter() if callable(options_getter) else []
        if not any(item.get("id") == source_id for item in options):
            return None

        # Use the canonical loader so legacy JS profiles retain their own API
        # endpoint, card key, and declared quality matrix during auto probing.
        loader = getattr(player, "_load_builtin", None)
        source = loader(source_id) if callable(loader) else None
        if not isinstance(source, dict):
            return None
        return dict(source)

    async def _run_all_builtin(self, player) -> dict[str, Any]:
        """Probe every built-in source and pick the best one per platform."""
        options_getter = getattr(player, "builtin_options", None)
        options = options_getter() if callable(options_getter) else []
        results: dict[str, Any] = {}
        for item in options:
            source = await self._resolve_source(player, item["id"])
            if source is None:
                continue
            results[item["id"]] = await self._probe_source(
                player, source, persist=False, stop_on_success=True
            )

        # 汇总：每个平台选出可解析最高音质的音源
        best_by_platform: dict[str, dict[str, Any]] = {}
        for source_id, result in results.items():
            for platform, detail in (result.get("platforms") or {}).items():
                for quality in QUALITY_ORDER:
                    entry = (detail.get("qualities") or {}).get(quality)
                    if entry and entry.get("ok"):
                        current = best_by_platform.get(platform)
                        if current is None or QUALITY_ORDER.index(quality) < QUALITY_ORDER.index(
                            current["quality"]
                        ):
                            best_by_platform[platform] = {
                                "source_id": source_id,
                                "source": result.get("source"),
                                "quality": quality,
                                "channel": entry.get("channel"),
                            }
                        break  # 该音源该平台只取最高可用档

        summary: dict[str, Any] = {
            "probed_at": int(time.time()),
            "source": "自动匹配",
            "auto": True,
            "sources": results,
            "best": best_by_platform,
            "platforms": {
                platform: {
                    "ok": True,
                    "name": PLATFORM_LABELS.get(platform, platform),
                    "reason": f"{info['source']} · {QUALITY_LABELS.get(info['quality'], info['quality'])}",
                    "qualities": {
                        quality: (
                            {"ok": True, "channel": info["channel"]}
                            if quality == info["quality"]
                            else {"ok": False}
                        )
                        for quality in QUALITY_ORDER
                    },
                    "best_source": info["source_id"],
                }
                for platform, info in best_by_platform.items()
            },
        }
        summary["ok"] = bool(best_by_platform)
        summary["bestSource"] = self.pick_best_source(summary)
        self._save(summary)
        return summary

    async def _probe_source(
        self,
        player,
        source: dict,
        persist: bool,
        *,
        stop_on_success: bool = False,
    ) -> dict[str, Any]:
        """Probe one source's platforms; optionally stop after its best level."""
        channels = [str(item).strip().lower() for item in source.get("channels") or ["toside"]]
        platforms = [
            str(platform)
            for platform in source.get("platforms") or ()
            if str(platform) in player.SOURCE_BACKENDS
        ]
        allowed_qualities = {
            str(key): [str(value).strip().lower() for value in values]
            for key, values in (source.get("qualities") or {}).items()
            if isinstance(values, (list, tuple))
        }

        result: dict[str, Any] = {
            "probed_at": int(time.time()),
            "source": str(source.get("name") or ""),
            "channels": channels,
            "platforms": {},
        }
        if not platforms:
            result["error"] = "当前音源没有可用平台"
            if persist:
                self._save(result)
            return result

        semaphore = asyncio.Semaphore(3)

        async def guarded(platform: str):
            async with semaphore:
                try:
                    return platform, await self._probe_platform(
                        player,
                        platform,
                        channels,
                        allowed_qualities,
                        source,
                        stop_on_success=stop_on_success,
                    )
                except Exception as exc:  # noqa: BLE001 - 单平台失败不影响整体
                    logger.debug(f"LX probe {platform} crashed: {exc}")
                    return platform, {
                        "ok": False,
                        "reason": f"探测异常：{type(exc).__name__}",
                        "qualities": {},
                    }

        outcomes = await asyncio.gather(*(guarded(platform) for platform in platforms))
        for platform, detail in outcomes:
            result["platforms"][platform] = detail
        result["ok"] = bool(any(detail.get("ok") for _, detail in outcomes))
        if persist:
            self._save(result)
        return result

    async def _probe_platform(
        self,
        player,
        platform: str,
        channels: list[str],
        allowed_qualities: dict[str, list[str]],
        source: dict,
        *,
        stop_on_success: bool = False,
    ) -> dict[str, Any]:
        """Probe one platform: search, then resolve and validate each quality."""
        songs = await player._search_sub_source(PROBE_KEYWORD, 1, platform)
        song = songs[0] if songs else None
        detail: dict[str, Any] = {"ok": False, "qualities": {}, "name": PLATFORM_LABELS.get(platform, platform)}
        if song is None:
            detail["reason"] = "搜索无结果"
            return detail
        params = player._song_params(song)
        if not params:
            detail["reason"] = "歌曲缺少平台标识"
            return detail

        detail["song"] = " - ".join(part for part in (song.name, song.artists) if part)
        api_base = str(source.get("api_base") or "").strip().rstrip("/")
        card_key = str(source.get("card_key") or "").strip()
        if not api_base:
            api_base = player._api_base()
        if not card_key:
            card_key = player._card_key()
        ctx = ChannelContext(
            request=player._request,
            api_base=api_base,
            card_key=card_key,
            keyword=f"{song.name or ''} {song.artists or ''}".strip(),
            timeout=PROBE_TIMEOUT,
        )
        ids = dict(params)
        runtime_script: str | None = None
        if str(source.get("runtime") or "").strip().lower() == "node":
            loader = getattr(player, "_runtime_script", None)
            runtime_obj = getattr(player, "_runtime", None)
            runtime_http = getattr(player, "_runtime_http_request", None)
            if callable(loader) and runtime_obj is not None and callable(runtime_http):
                try:
                    runtime_script = await loader(source)
                except Exception as exc:  # noqa: BLE001 - 探测失败按无链接处理
                    logger.debug(f"LX probe runtime script load failed: {exc}")
                if runtime_script:
                    async def _runtime_hook(
                        rt_platform: str,
                        rt_quality: str,
                        rt_ids: dict[str, Any],
                        music_info: dict[str, Any],
                    ) -> str | None:
                        resolve_ex = getattr(runtime_obj, "resolve_ex", None)
                        if not callable(resolve_ex):
                            return None
                        result = await resolve_ex(
                            runtime_script,
                            source=rt_platform,
                            quality=rt_quality,
                            music_info=music_info,
                            request_handler=runtime_http,
                        )
                        if isinstance(result, dict):
                            return str(result.get("url") or "") or None
                        return str(result or "") or None

                    ctx.runtime = _runtime_hook

        allowed = (
            allowed_qualities.get(platform)
            or player.QUALITY_LIMITS.get(platform, player.supported_audio_qualities)
        )
        proven: set[str] = set()
        for quality in QUALITY_ORDER:
            if quality not in allowed:
                continue
            if ctx.runtime is not None:
                info_builder = getattr(player, "_runtime_music_info", None)
                if callable(info_builder):
                    try:
                        ctx.runtime_music_info = info_builder(
                            song, platform, quality, ids
                        )
                    except Exception:  # noqa: BLE001 - 探测时字段不全不影响重试
                        ctx.runtime_music_info = {}
            candidates = channels_for(platform, quality, channels)
            # 已经验证过能出链接的通道优先，省掉重复撞墙
            candidates.sort(key=lambda name: 0 if name in proven else 1)
            entry: dict[str, Any] = {"ok": False}
            for name in candidates[:MAX_CHANNELS_PER_QUALITY]:
                resolver = RESOLVERS.get(name)
                if resolver is None:
                    continue
                started = time.monotonic()
                try:
                    payload = await resolver(ctx, platform, quality, ids)
                except Exception as exc:  # noqa: BLE001
                    entry["error"] = f"{name}: {type(exc).__name__}"
                    logger.debug(f"LX probe {platform}/{quality} via {name}: {exc}")
                    continue
                latency = int((time.monotonic() - started) * 1000)
                if payload:
                    playable = True
                    reason = ""
                    check = getattr(player, "probe_audio_url", None)
                    if callable(check):
                        playable, reason = await check(payload)
                    if not playable:
                        entry["error"] = f"{name}: {reason or '音频头校验失败'}"
                        continue
                    entry.update({"ok": True, "channel": name, "latency_ms": latency})
                    entry.pop("error", None)
                    proven.add(name)
                    detail["ok"] = True
                    break
                entry["error"] = f"{name}: 无链接"
            detail["qualities"][quality] = entry
            if stop_on_success and entry.get("ok"):
                # 自动全量扫描只需记录每个音源的最高可播放档位，避免
                # 每个 source × platform 再把所有较低音质重复探测一遍。
                for lower in QUALITY_ORDER[QUALITY_ORDER.index(quality) + 1 :]:
                    if lower in allowed:
                        detail["qualities"][lower] = {
                            "ok": False,
                            "skipped": True,
                            "reason": "已找到最高可用音质，低占用模式跳过",
                        }
                break
        return detail


__all__ = ["SourceProbe", "PLATFORM_LABELS", "QUALITY_LABELS", "PROBE_KEYWORD"]
