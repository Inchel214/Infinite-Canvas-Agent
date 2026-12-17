"""Concurrent canvas edits must commit deltas, not replace an old snapshot."""
from concurrent.futures import ThreadPoolExecutor
import threading

import pytest

from app.canvas.state import CanvasNode
from app.canvas.store import FileStore, InMemoryStore


def image(nid, index=None):
    return CanvasNode(id=nid, type="image", x=0, y=0, width=100, height=100,
                      image_url="/images/concurrency-fixture.png", index=index)


@pytest.fixture(params=["memory", "file"])
def store(request, tmp_path):
    return InMemoryStore() if request.param == "memory" else FileStore(str(tmp_path))


def test_agent_173_does_not_remove_generated_166_or_uploaded_174(store):
    cid = store.create_canvas("temporary concurrency reproduction").canvas_id
    agent = store.get_canvas(cid)
    generated = store.get_canvas(cid)
    generated.add_node(image("generated-166", 166))
    store.save_canvas(generated)
    upload = store.get_canvas(cid)
    upload.add_node(image("uploaded-174", 174))
    store.save_canvas(upload)
    before = upload.version
    agent.add_node(image("agent-173", 173))
    store.save_canvas(agent)
    assert set(agent.nodes) == {"generated-166", "uploaded-174", "agent-173"}
    assert agent.version > before
    assert set(store.get_canvas(cid).nodes) == set(agent.nodes)
    if isinstance(store, FileStore):
        assert FileStore(str(store._data_dir)).get_canvas(cid).to_dict() == agent.to_dict()


def test_parallel_commits_have_unique_versions_indices_and_no_aliases(store):
    cid = store.create_canvas("parallel").canvas_id
    barrier = threading.Barrier(12)
    def commit(i):
        state = store.get_canvas(cid)
        state.add_node(image(str(i)))
        barrier.wait(timeout=5)
        store.save_canvas(state)
        return state.version
    with ThreadPoolExecutor(max_workers=12) as pool:
        versions = list(pool.map(commit, range(12)))
    final = store.get_canvas(cid)
    assert len(final.nodes) == 12
    assert len(set(versions)) == 12
    indices = [n.index for n in final.nodes.values()]
    assert len(set(indices)) == 12
    assert final.next_index > max(indices)
    # A caller retaining a saved object must not mutate canonical memory.
    store.save_canvas(final)
    final.nodes.clear()
    assert len(store.get_canvas(cid).nodes) == 12


def test_stale_edit_merges_fields_and_does_not_resurrect_deleted_node(store):
    cid = store.create_canvas().canvas_id
    initial = store.get_canvas(cid)
    initial.add_node(image("keep"))
    initial.add_node(image("delete"))
    store.save_canvas(initial)
    agent = store.get_canvas(cid)
    manual = store.get_canvas(cid)
    manual.nodes["keep"].x = 700
    manual.remove_node("delete")
    store.save_canvas(manual)
    agent.nodes["keep"].content = "agent description"
    agent.nodes["delete"].y = 800
    agent.add_node(image("new"))
    store.save_canvas(agent)
    final = store.get_canvas(cid)
    assert final.nodes["keep"].x == 700
    assert final.nodes["keep"].content == "agent description"
    assert "delete" not in final.nodes
    assert "new" in final.nodes
    # Undo removes only this commit, keeping concurrent manual edits intact.
    undone = store.undo(cid)
    assert set(undone.nodes) == {"keep"}
    assert undone.nodes["keep"].x == 700
    assert set(store.redo(cid).nodes) == {"keep", "new"}


def test_saved_snapshot_can_be_reused_without_reverting_another_writer(store):
    cid = store.create_canvas().canvas_id
    agent = store.get_canvas(cid)
    agent.add_node(image("agent-first"))
    store.save_canvas(agent)
    manual = store.get_canvas(cid)
    manual.nodes["agent-first"].x = 400
    manual.add_node(image("manual"))
    store.save_canvas(manual)
    agent.add_node(image("agent-second"))
    store.save_canvas(agent)
    assert set(agent.nodes) == {"agent-first", "manual", "agent-second"}
    assert agent.nodes["agent-first"].x == 400


@pytest.mark.parametrize("image_count", [1, 2])
def test_agent_sse_with_concurrent_direct_generation_and_uploads(tmp_path, monkeypatch, image_count):
    """Exercise actual REST/SSE and tool paths with a blocked, offline generator."""
    import base64
    import io
    import json
    from types import SimpleNamespace
    from fastapi.testclient import TestClient
    from PIL import Image
    from app import deps
    from app.agent.dispatcher import CanvasDispatcher
    from app.agent.llm import BaseLLM, LLMResponse, ToolCall
    from app.agent.react_loop import ReActAgent
    from app.agent.sessions import ChatSessionStore
    from app.image import files
    from app.image.base import ImageResult
    from app.image.mock_generator import MockImageGenerator
    from app.main import app
    from app.tools import tasks
    from app.tools.base import ToolManager
    from app.tools.generate_image import GenerateImageTool

    raw = io.BytesIO()
    Image.new("RGB", (100, 100), "steelblue").save(raw, format="PNG")
    data_url = "data:image/png;base64," + base64.b64encode(raw.getvalue()).decode()
    monkeypatch.setattr(files, "IMAGES_DIR", tmp_path / "images")
    monkeypatch.setattr(tasks, "_state_path", lambda: tmp_path / "unread.json")
    monkeypatch.setattr(tasks, "_tasks", {})

    class ScriptedLLM(BaseLLM):
        def chat(self, messages, tools=None):
            if tools is None:
                return LLMResponse(content="Generate test images")
            if any(m["role"] == "tool" for m in messages):
                return LLMResponse(content="Complete")
            return LLMResponse(content="", tool_calls=[
                ToolCall(name="generate_image", args={"prompt": f"agent-{i}"})
                for i in range(image_count)
            ])

    class GatedGenerator(MockImageGenerator):
        def __init__(self):
            self.entered = threading.Event()
            self.release = threading.Event()
            self.lock = threading.Lock()
            self.started = 0
        def generate(self, prompt, width=300, height=300, size="2K"):
            if prompt.startswith("agent-"):
                with self.lock:
                    self.started += 1
                    if self.started == image_count:
                        self.entered.set()
                assert self.release.wait(10), "test must unblock Agent"
            return ImageResult(image_url=data_url, width=100, height=100, prompt=prompt)

    store = FileStore(str(tmp_path / "canvases"))
    generator = GatedGenerator()
    tm = ToolManager()
    tm.register(GenerateImageTool(generator))
    sessions = ChatSessionStore(str(tmp_path / "chats"))
    agent = ReActAgent(llm=ScriptedLLM(), tool_manager=tm, store=store, chat_sessions=sessions)
    monkeypatch.setattr(deps, "store", store)
    monkeypatch.setattr(deps, "tool_manager", tm)
    monkeypatch.setattr(deps, "manager", SimpleNamespace(generator=generator))
    monkeypatch.setattr(deps, "chat_sessions", sessions)
    monkeypatch.setattr(deps, "dispatcher", CanvasDispatcher(agent, sessions))
    monkeypatch.setattr(deps, "feedback_store", SimpleNamespace(record=lambda *a, **k: None))
    client = TestClient(app)
    cid = client.post("/api/canvas", json={"name": "temporary REST concurrency test"}).json()["canvas_id"]
    with ThreadPoolExecutor(max_workers=7) as pool:
        future = pool.submit(client.post, "/api/agent/chat/stream", json={"canvas_id": cid, "prompt": "test"})
        try:
            assert generator.entered.wait(5)
            generated = client.post(f"/api/canvas/{cid}/generate_stream", json={"op": "generate", "prompt": "manual-generation", "x": 0, "y": 0})
            assert generated.status_code == 200 and '"success": true' in generated.text
            def upload(i):
                response = client.post(f"/api/canvas/{cid}/upload_image", json={"image_url": data_url, "x": i * 100, "y": 300, "width": 100, "height": 100, "content": f"upload-{i}"})
                assert response.status_code == 200
                return response.json()
            uploads = list(pool.map(upload, range(6)))
            before = client.get(f"/api/canvas/{cid}").json()
            assert len(before["nodes"]) == 7
        finally:
            generator.release.set()
        response = future.result(timeout=10)
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    canvas_events = [e["canvas"] for e in events if e.get("canvas")]
    assert len(canvas_events) >= image_count + 1
    # Every Agent result must already include all images added during its work.
    for state in canvas_events:
        assert set(before["nodes"]) <= state["nodes"].keys()
        assert state["version"] > before["version"]
    final = client.get(f"/api/canvas/{cid}").json()
    assert len(final["nodes"]) == 7 + image_count
    indices = [n["index"] for n in final["nodes"].values()]
    assert len(set(indices)) == len(indices)
    reloaded = FileStore(str(tmp_path / "canvases")).get_canvas(cid)
    assert reloaded.to_dict() == final
    for node in reloaded.nodes.values():
        assert (files.IMAGES_DIR / node.image_url.removeprefix("/images/")).is_file()


def test_empty_history_and_explicit_restore(store):
    cid = store.create_canvas().canvas_id
    assert store.undo(cid) is None
    assert store.redo(cid) is None
    assert store.undo_to_round(cid, "unknown") is None
    state = store.get_canvas(cid)
    state.add_node(image("original"))
    store.save_canvas(state)
    snapshot = state.to_dict()
    state.add_node(image("later"))
    store.save_canvas(state)
    restored = store.restore_canvas(cid, snapshot)
    assert set(restored.nodes) == {"original"}
    assert restored.version > state.version
    assert restored.next_index >= state.next_index
    assert set(store.undo(cid).nodes) == {"original", "later"}


def test_completed_tool_does_not_recreate_deleted_canvas(store):
    cid = store.create_canvas().canvas_id
    stale = store.get_canvas(cid)
    store.delete_canvas(cid)
    stale.add_node(image("late-result"))
    with pytest.raises(ValueError, match="画布不存在"):
        store.save_canvas(stale)
