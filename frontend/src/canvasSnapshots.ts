import type { CanvasState } from "./types/canvas";

type Ref<T> = { current: T };
type UpdateCanvas = (update: (current: CanvasState | null) => CanvasState | null) => void;

// Every producer (SSE, upload, generation, polling, undo) shares one monotonic
// watermark. Advance it before React renders, so batched responses cannot race.
export function applyCanvasSnapshot(
  next: CanvasState,
  activeCanvas: Ref<string | null>,
  version: Ref<number>,
  updateCanvas: UpdateCanvas,
): boolean {
  if (next.canvas_id !== activeCanvas.current || !Number.isFinite(next.version)
      || next.version <= version.current) return false;
  version.current = next.version;
  updateCanvas((current) => {
    // React may execute this updater after a canvas switch was queued.
    if (next.canvas_id !== activeCanvas.current) return current;
    if (current?.canvas_id === next.canvas_id && next.version <= current.version) return current;
    return next;
  });
  return true;
}

// One request at a time; cleanup also invalidates a response already in flight.
// Never pause for local work: an Agent/upload may commit during a long generation.
export function createCanvasSnapshotPoller(
  canvasId: string,
  loadCanvas: (id: string) => Promise<CanvasState>,
  onSnapshot: (state: CanvasState) => void,
) {
  let cancelled = false;
  let inFlight = false;
  return {
    async poll(): Promise<void> {
      if (cancelled || inFlight) return;
      inFlight = true;
      try {
        const state = await loadCanvas(canvasId);
        if (!cancelled && state.canvas_id === canvasId) onSnapshot(state);
      } catch {
        // Transient backend failures are retried on the next tick.
      } finally {
        inFlight = false;
      }
    },
    cancel() {
      cancelled = true;
    },
  };
}
