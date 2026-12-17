import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { transformWithOxc } from "vite";
import { applyCanvasSnapshot, createCanvasSnapshotPoller } from "../src/canvasSnapshots.ts";

function snapshot(version, ids = [], canvasId = "a") {
  return {
    canvas_id: canvasId, version,
    nodes: Object.fromEntries(ids.map((id) => [id, {
      id, type: "image", x: 0, y: 0, width: 100, height: 100, content: "",
    }])),
  };
}

// React can defer functional state updaters until after several responses, or
// even a canvas switch. Keep the queue separate from the synchronous refs.
function canvasHarness(initial = snapshot(166, ["existing"])) {
  let state = initial;
  const activeCanvas = { current: initial?.canvas_id ?? null };
  const version = { current: initial?.version ?? -1 };
  const updates = [];
  return {
    activeCanvas, version,
    get state() { return state; },
    get queued() { return updates.length; },
    apply(next) {
      return applyCanvasSnapshot(next, activeCanvas, version, (update) => updates.push(update));
    },
    flush() {
      for (const update of updates.splice(0)) state = update(state);
      return state;
    },
    switchTo(next) {
      activeCanvas.current = next.canvas_id;
      version.current = next.version;
      updates.push(() => next);
    },
  };
}

function deferred() {
  let resolve, reject;
  const promise = new Promise((ok, fail) => { resolve = ok; reject = fail; });
  return { promise, resolve, reject };
}

test("166 -> 174 -> 173 cannot remove uploads or generated nodes, even before React renders", () => {
  const canvas = canvasHarness();
  const committed = snapshot(174, ["existing", "upload", "manual-generation", "agent-generation"]);
  assert.equal(canvas.apply(committed), true);
  assert.equal(canvas.version.current, 174);
  assert.equal(canvas.apply(snapshot(173, ["existing", "agent-generation"])), false);
  assert.equal(canvas.queued, 1);
  assert.equal(canvas.flush(), committed);
});

test("equal-version SSE done/replay or polling snapshots cannot overwrite accepted nodes", () => {
  const canvas = canvasHarness();
  const committed = snapshot(174, ["existing", "upload"]);
  canvas.apply(committed);
  assert.equal(canvas.apply(snapshot(174, ["existing"])), false);
  canvas.flush();
  assert.equal(canvas.apply(snapshot(174, [])), false);
  assert.equal(canvas.state, committed);
});

test("all response arrival permutations finish at the unique newest commit", () => {
  const commits = [
    snapshot(172, ["existing", "upload"]),
    snapshot(173, ["existing", "upload", "manual-generation"]),
    snapshot(174, ["existing", "upload", "manual-generation", "agent-generation"]),
  ];
  for (const [a, b, c] of [[0, 1, 2], [0, 2, 1], [1, 0, 2], [1, 2, 0], [2, 0, 1], [2, 1, 0]]) {
    const canvas = canvasHarness();
    for (const index of [a, b, c]) canvas.apply(commits[index]);
    assert.equal(canvas.flush(), commits[2]);
  }
});

test("higher-version deletion, undo and redo replace full snapshots without resurrecting nodes", () => {
  const canvas = canvasHarness(snapshot(174, ["existing", "upload"]));
  const deleted = snapshot(175, ["existing"]);
  canvas.apply(deleted);
  assert.equal(canvas.flush(), deleted);
  // Historical content is restored under a new commit version.
  const undo = snapshot(176, ["existing", "upload"]);
  canvas.apply(undo);
  assert.equal(canvas.flush(), undo);
  assert.equal(canvas.apply(deleted), false);
  const redo = snapshot(177, ["existing"]);
  canvas.apply(redo);
  assert.equal(canvas.flush(), redo);
});

test("callbacks from another canvas cannot poison the active canvas watermark", () => {
  const canvas = canvasHarness();
  assert.equal(canvas.apply(snapshot(999, [], "b")), false);
  assert.equal(canvas.version.current, 166);
  assert.equal(canvas.queued, 0);
  canvas.switchTo(snapshot(2, ["b-node"], "b"));
  assert.equal(canvas.apply(snapshot(1000, [], "a")), false);
  const next = snapshot(3, ["b-node", "b-upload"], "b");
  assert.equal(canvas.apply(next), true);
  assert.equal(canvas.flush(), next);
});

test("a queued state updater checks canvas identity again after navigation", () => {
  // Simulate a higher-priority navigation render before React replays the old
  // updater against its new state.
  let delayed;
  const activeCanvas = { current: "a" };
  const version = { current: 166 };
  applyCanvasSnapshot(snapshot(174, ["late-a"]), activeCanvas, version, (update) => { delayed = update; });
  activeCanvas.current = "b";
  const current = snapshot(2, ["b-node"], "b");
  assert.equal(delayed(current), current);
});

test("the functional updater also protects a newer rendered state if its ref lags", () => {
  const current = snapshot(174, ["upload"]);
  const version = { current: 166 };
  let update;
  applyCanvasSnapshot(snapshot(173, []), { current: "a" }, version, (fn) => { update = fn; });
  assert.equal(update(current), current);
  assert.equal(update(snapshot(173, ["equal-version-upload"])).nodes["equal-version-upload"].id, "equal-version-upload");
});

test("unselected canvases and invalid versions never initialize or poison state", () => {
  const canvas = canvasHarness(null);
  assert.equal(canvas.apply(snapshot(1)), false);
  canvas.activeCanvas.current = "a";
  for (const invalid of [NaN, Infinity, -Infinity, undefined, "174"]) {
    assert.equal(canvas.apply(snapshot(invalid)), false);
  }
  assert.equal(canvas.version.current, -1);
  const first = snapshot(0, ["first"]);
  assert.equal(canvas.apply(first), true);
  assert.equal(canvas.flush(), first);
});

test("polling accepts Agent/upload commits while a manual generation is still unresolved", async () => {
  const manual = deferred();
  const canvas = canvasHarness();
  const completed = manual.promise.then((state) => canvas.apply(state));
  let syncs = 0;
  const poller = createCanvasSnapshotPoller("a", async () => snapshot(174, ["existing", "upload", "agent-generation"]), (state) => {
    if (canvas.apply(state)) syncs++;
  });
  await poller.poll();
  assert.equal(canvas.flush().version, 174);
  assert.equal(syncs, 1);
  await poller.poll();
  assert.equal(syncs, 1); // Equal-version polls do not refresh chat history.
  manual.resolve(snapshot(173, ["existing", "manual-generation"]));
  await completed;
  assert.equal(canvas.flush().version, 174);
  poller.cancel();
});

test("slow polls never overlap, and an older response cannot undo an intervening SSE update", async () => {
  const response = deferred();
  const canvas = canvasHarness();
  let requests = 0, syncs = 0;
  const poller = createCanvasSnapshotPoller("a", () => { requests++; return response.promise; }, (state) => {
    if (canvas.apply(state)) syncs++;
  });
  const pending = poller.poll();
  await poller.poll();
  assert.equal(requests, 1);
  const newest = snapshot(174, ["existing", "upload", "agent-generation"]);
  canvas.apply(newest);
  response.resolve(snapshot(173, ["existing"]));
  await pending;
  assert.equal(canvas.flush(), newest);
  assert.equal(syncs, 0);
  poller.cancel();
});

test("switch/HMR cleanup discards in-flight polls even after switching back to the same canvas", async () => {
  const response = deferred();
  const received = [];
  let requests = 0;
  const poller = createCanvasSnapshotPoller("a", () => { requests++; return response.promise; }, (state) => received.push(state));
  const pending = poller.poll();
  poller.cancel();
  response.resolve(snapshot(174, ["late"]));
  await pending;
  await poller.poll();
  assert.deepEqual(received, []);
  assert.equal(requests, 1);
});

test("polling retries failed requests and ignores snapshots from a different canvas", async () => {
  const canvas = canvasHarness();
  const response = deferred();
  let requests = 0;
  const poller = createCanvasSnapshotPoller("a", async () => {
    requests++;
    if (requests === 1) return response.promise;
    if (requests === 2) return snapshot(999, [], "b");
    return snapshot(174, ["existing", "upload"]);
  }, (state) => canvas.apply(state));
  const failed = poller.poll();
  response.reject(new Error("backend restarting"));
  await failed;
  await poller.poll();
  assert.equal(canvas.version.current, 166);
  await poller.poll();
  assert.equal(canvas.flush().version, 174);
  assert.equal(requests, 3);
  poller.cancel();
});

// Freeze the signatures from before this hot patch. Changing hook order during
// this repair would reset App/ChatPanel (and the mounted canvas) on Fast Refresh.
for (const [file, signatures] of [
  ["src/App.tsx", ["iwNd24wHESKEM+0l2g6wwF6YcbY="]],
  ["src/components/ChatPanel.tsx", [
    "3ps7nJHSkjegeT5y0YDomp27kys=", "9zDPFNUqBTe/Ryk20Nl2n7hyIm8=",
    "HrLKr201DyPJs9h2tuZzj2vZ/vU=", "HrLKr201DyPJs9h2tuZzj2vZ/vU=",
  ]],
]) {
  test(`${file} preserves its pre-patch Fast Refresh state signatures`, async () => {
    const source = await readFile(new URL(`../${file}`, import.meta.url), "utf8");
    const { code } = await transformWithOxc(source, file, { jsx: { development: true, refresh: true } });
    assert.deepEqual([...code.matchAll(/"([A-Za-z0-9+/]{27}=)"/g)].map((match) => match[1]), signatures);
  });
}
