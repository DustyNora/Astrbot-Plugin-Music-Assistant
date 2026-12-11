export const bridge = window.AstrBotPluginView;

// Plugin iframes can have an opaque origin that disallows browser storage.
export const storage = {
  get(key) {
    try {
      return localStorage.getItem(key);
    } catch {
      return null;
    }
  },
  set(key, value) {
    try {
      if (value === null) localStorage.removeItem(key);
      else localStorage.setItem(key, value);
    } catch {
      // Storage availability must never affect playback.
    }
  },
};

export function songPayload(item) {
  return item.song_id ? { stored_song_id: item.song_id } : { song: item.song || item };
}
