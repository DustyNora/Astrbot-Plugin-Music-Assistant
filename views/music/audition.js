import { bridge, songPayload } from "./api.js";
import { icon } from "./icons.js";

const formatTime = (seconds) => {
  const value = Math.max(0, Math.floor(Number(seconds) || 0));
  return `${Math.floor(value / 60)}:${String(value % 60).padStart(2, "0")}`;
};

function paint(button, name) {
  button.dataset.icon = name;
  button.innerHTML = icon(name);
}

/**
 * Build the compact audition bar used to verify that a source returns audio.
 * Playback here is a console tool, not a library: it holds one song at a time.
 */
export function createAudition({ audio, elements, toast }) {
  let current = null;
  let request = 0;

  const setPlaying = (playing) => paint(elements.toggle, playing ? "pause" : "play");

  const reset = () => {
    audio.pause();
    audio.removeAttribute("src");
    audio.load();
    elements.range.value = "0";
    elements.time.textContent = "0:00";
    elements.total.textContent = "0:00";
    elements.root.hidden = true;
    setPlaying(false);
    current = null;
  };

  const play = async (song) => {
    if (!song) return;
    const ticket = ++request;
    current = song;
    elements.root.hidden = false;
    elements.title.textContent = song.name || "";
    elements.artist.textContent = [song.artists, song.source].filter(Boolean).join(" · ");
    elements.art.style.backgroundImage = /^https?:/.test(song.cover_url || "")
      ? `url("${song.cover_url}")`
      : "";
    elements.toggle.disabled = true;
    try {
      const result = await bridge.apiPost("play", songPayload(song));
      if (ticket !== request) return;
      if (!result?.audio_url) throw new Error("audio is unavailable");
      current = result.song || song;
      audio.src = result.audio_url;
      await audio.play().catch(() => setPlaying(false));
    } catch (error) {
      if (ticket !== request) return;
      toast(`${song.name || "歌曲"}：${error?.message || "音频不可用"}`, true);
      reset();
    } finally {
      if (ticket === request) elements.toggle.disabled = false;
    }
  };

  elements.toggle.addEventListener("click", () => {
    if (!current) return;
    if (audio.paused) audio.play().catch(() => {});
    else audio.pause();
  });
  elements.close.addEventListener("click", reset);
  elements.range.addEventListener("input", () => {
    if (!Number.isFinite(audio.duration) || !audio.duration) return;
    audio.currentTime = (Number(elements.range.value) / 1000) * audio.duration;
  });
  audio.addEventListener("play", () => setPlaying(true));
  audio.addEventListener("pause", () => setPlaying(false));
  audio.addEventListener("ended", () => setPlaying(false));
  audio.addEventListener("loadedmetadata", () => {
    elements.total.textContent = formatTime(audio.duration);
  });
  audio.addEventListener("timeupdate", () => {
    elements.time.textContent = formatTime(audio.currentTime);
    if (Number.isFinite(audio.duration) && audio.duration) {
      elements.range.value = String(
        Math.round((audio.currentTime / audio.duration) * 1000),
      );
    }
  });

  setPlaying(false);
  return { play, reset };
}
