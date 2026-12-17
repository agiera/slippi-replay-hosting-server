// Decisions made for each `stream_event` SSE frame, kept pure so they can be tested.

const PRESERVED_TERMINAL_STATUSES = new Set(["ended", "completed"]);

function trimmed(value) {
  return String(value || "").trim();
}

// When a stream finishes, its live row is kept on screen (as finalizing) until
// the replay list refresh brings in the completed file. Abandoned/incomplete/
// failed streams never produce a replay file, so don't keep them as finalizing.
export function getTerminalRowKey(payload) {
  if (!PRESERVED_TERMINAL_STATUSES.has(String(payload?.status || "").toLowerCase())) {
    return "";
  }
  const streamGameId = trimmed(payload?.stream_game_id);
  if (streamGameId) {
    return `stream:${streamGameId}`;
  }
  const sourceName = trimmed(payload?.source_name);
  return sourceName ? `source:${sourceName}` : "";
}

// True when a newer game just started on the source the viewer is following in
// Slippi, so the mirror deep link should be re-fired.
export function shouldAdvanceMirror(payload, { followSource, lastMirroredGameId }) {
  const streamGameId = trimmed(payload?.stream_game_id);
  return (
    String(payload?.status || "").toLowerCase() === "started" &&
    Boolean(followSource) &&
    trimmed(payload?.source_name) === followSource &&
    Boolean(streamGameId) &&
    streamGameId !== lastMirroredGameId
  );
}
