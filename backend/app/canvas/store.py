"""画布状态存储（内存 + 文件持久化，预留数据库扩展点）"""
from __future__ import annotations

import copy
import json
import logging
import os
import threading
import time
from abc import ABC, abstractmethod
from pathlib import Path

from app.canvas.state import CanvasState, create_canvas
from app.image.files import (
    IMAGES_DIR,
    _rel_from_url,
    is_local_image_url,
    materialize_state_images,
    normalize_state_image_sizes,
    relativize_state_images,
)

logger = logging.getLogger(__name__)

# 历史栈最大长度（避免无限制增长占用内存）
_MAX_HISTORY = 50


def _snapshot(state: CanvasState) -> str:
    """紧凑快照：用 JSON 字符串代替 dataclass 深拷贝。

    undo/redo 栈最多各存 50 份状态，深拷贝会保留完整的 Python 对象图
    （每个节点对象 + dict + 字符串对象都有固定开销）；序列化后的字符串
    只保留数据本身，大画布下内存占用明显更低，代价是撤销时多一次反序列化。
    """
    return json.dumps(state.to_dict(), ensure_ascii=False, separators=(",", ":"))


def _restore(snapshot: str) -> CanvasState:
    """从紧凑快照还原画布状态"""
    return CanvasState.from_dict(json.loads(snapshot))


class BaseStore(ABC):
    """存储抽象接口，后续可替换为 Postgres/Redis"""

    @abstractmethod
    def get_canvas(self, canvas_id: str) -> CanvasState:
        ...

    @abstractmethod
    def save_canvas(self, state: CanvasState) -> None:
        ...

    @abstractmethod
    def create_canvas(self, name: str = "") -> CanvasState:
        ...

    @abstractmethod
    def undo(self, canvas_id: str) -> CanvasState | None:
        """撤销最近一次 save_canvas，恢复到上一份快照。无历史可撤销时返回 None。"""
        ...

    @abstractmethod
    def redo(self, canvas_id: str) -> CanvasState | None:
        """重做最近一次 undo，恢复到撤销前的状态。无可重做时返回 None。"""
        ...

    @abstractmethod
    def list_canvases(self) -> list[dict]:
        """列出所有画布摘要：[{canvas_id, name, node_count, updated_at}]"""
        ...

    @abstractmethod
    def delete_canvas(self, canvas_id: str) -> None:
        """删除画布（内存 + 持久层）。不存在时抛 ValueError。"""
        ...


class InMemoryStore(BaseStore):
    """内存存储（带 undo 历史栈）"""

    def __init__(self):
        self._canvases: dict[str, CanvasState] = {}
        # 每个 canvas_id 对应一份快照栈（存 JSON 字符串，见 _snapshot），
        # 按时间顺序，最后入栈的是最近一次保存前的状态
        self._history: dict[str, list[str]] = {}
        # redo 栈：undo 时把当前状态压入，redo 时弹出
        self._redo: dict[str, list[str]] = {}
        # 轮次标记：{canvas_id: {round_id: history_length}}
        # 用于"撤回整轮 AI 操作"：记录对话开始时的 undo 栈深度
        self._round_markers: dict[str, dict[str, int]] = {}
        # 锁保护提交与落盘；get→长耗时工具→save 不能一直持锁，
        # 因此 save 还必须基于读取时的快照做三方合并，不能整张覆盖。
        self._lock = threading.RLock()

    def create_canvas(self, name: str = "") -> CanvasState:
        with self._lock:
            state = create_canvas(name)
            self._canvases[state.canvas_id] = state
            self._history[state.canvas_id] = []
            self._redo[state.canvas_id] = []
            return self._checkout(state)

    @staticmethod
    def _checkout(state: CanvasState) -> CanvasState:
        result = copy.deepcopy(state)
        result._store_base = _snapshot(state)
        return result

    def get_canvas(self, canvas_id: str) -> CanvasState:
        with self._lock:
            if canvas_id not in self._canvases:
                raise ValueError(f"画布不存在: {canvas_id}")
            # 返回深拷贝：调用方修改不影响内存中的"旧状态"，保证 undo 历史正确
            return self._checkout(self._canvases[canvas_id])

    def save_canvas(self, state: CanvasState) -> None:
        """Commit only changes since checkout, rebased onto the latest canvas.

        A missing node means deletion only when it existed in the caller's base.
        Unchanged fields from an old snapshot never overwrite newer edits. An
        update to a concurrently deleted node does not bring that node back.
        The caller receives the committed snapshot too, for API/SSE responses.
        """
        with self._lock:
            cid = state.canvas_id
            current = self._canvases.get(cid)
            base_json = state._store_base
            if current is None and base_json is not None:
                raise ValueError(f"画布不存在: {cid}")
            if current is not None and base_json is None:
                raise ValueError("保存画布需要 get_canvas 快照；整体恢复请使用 restore_canvas")
            if current is None:
                merged = copy.deepcopy(state)
                merged._store_base = None
            else:
                base = json.loads(base_json)
                merged = copy.deepcopy(current)
                for nid in base["nodes"].keys() - state.nodes.keys():
                    merged.nodes.pop(nid, None)
                # Keep reserved numbers and never reuse an already issued index.
                merged.next_index = max(merged.next_index, state.next_index)
                for nid, node in state.nodes.items():
                    before = base["nodes"].get(nid)
                    if before is None:
                        if nid not in merged.nodes:
                            merged.add_node(copy.deepcopy(node))
                    elif nid in merged.nodes:
                        target = merged.nodes[nid]
                        for key, value in node.to_dict().items():
                            # Identity/number assigned at commit remains stable.
                            if key not in ("id", "index") and value != before.get(key):
                                setattr(target, key, copy.deepcopy(value))
                if state.name != base["name"]:
                    merged.name = state.name
                hist = self._history.setdefault(cid, [])
                hist.append(_snapshot(current))
                if len(hist) > _MAX_HISTORY:
                    hist.pop(0)
            # Every commit has its own revision, even direct dict/field edits.
            merged.version = max(current.version if current else -1, state.version) + 1
            merged.updated_at = time.time()
            self._redo[cid] = []
            # Never retain an object still owned by a tool/request thread.
            self._canvases[cid] = merged
            committed = self._checkout(merged)
            state.__dict__.update(committed.__dict__)

    def undo(self, canvas_id: str) -> CanvasState | None:
        with self._lock:
            hist = self._history.get(canvas_id) or []
            if not hist:
                return None
            prev = _restore(hist.pop())
            # 版本号保持单调递增：前端用版本号丢弃过期状态，
            # 回退若让版本倒退会被误判为过期而不生效
            prev.version = self._canvases[canvas_id].version + 1
            # 把当前状态压入 redo 栈
            redo_stack = self._redo.setdefault(canvas_id, [])
            redo_stack.append(_snapshot(self._canvases[canvas_id]))
            if len(redo_stack) > _MAX_HISTORY:
                redo_stack.pop(0)
            # 恢复到内存（不重新入栈，否则无法重做/反复撤销）
            self._canvases[canvas_id] = prev
            return self._checkout(prev)

    def redo(self, canvas_id: str) -> CanvasState | None:
        with self._lock:
            redo_stack = self._redo.get(canvas_id) or []
            if not redo_stack:
                return None
            nxt = _restore(redo_stack.pop())
            nxt.version = self._canvases[canvas_id].version + 1
            # 把当前状态压回 undo 栈
            hist = self._history.setdefault(canvas_id, [])
            hist.append(_snapshot(self._canvases[canvas_id]))
            if len(hist) > _MAX_HISTORY:
                hist.pop(0)
            self._canvases[canvas_id] = nxt
            return self._checkout(nxt)

    def begin_round(self, canvas_id: str) -> str:
        """标记一轮对话的开始，记录当前 undo 栈深度。返回 round_id。"""
        import uuid
        with self._lock:
            round_id = str(uuid.uuid4())[:8]
            markers = self._round_markers.setdefault(canvas_id, {})
            markers[round_id] = len(self._history.get(canvas_id) or [])
            return round_id

    def undo_to_round(self, canvas_id: str, round_id: str) -> CanvasState | None:
        """撤销到指定轮次标记之前的状态。返回撤销后的状态，标记不存在返回 None。"""
        with self._lock:
            markers = self._round_markers.get(canvas_id) or {}
            if round_id not in markers:
                return None
            target_depth = markers[round_id]
            # 删除该轮及之后的标记
            to_remove = [rid for rid, depth in markers.items() if depth >= target_depth]
            for rid in to_remove:
                del markers[rid]
            # 逐步撤销到目标深度
            hist = self._history.get(canvas_id) or []
            current = self._canvases.get(canvas_id)
            if current is None:
                return None
            base_version = current.version
            undone = 0
            while len(hist) > target_depth:
                prev = _restore(hist.pop())
                redo_stack = self._redo.setdefault(canvas_id, [])
                redo_stack.append(_snapshot(current))
                if len(redo_stack) > _MAX_HISTORY:
                    redo_stack.pop(0)
                current = prev
                undone += 1
            self._canvases[canvas_id] = current
            # 与 undo/redo 一致：版本号不回退，避免前端把回退结果当成过期状态丢弃
            current.version = base_version + 1
            if undone == 0:
                return None
            return self._checkout(current)

    def restore_canvas(self, canvas_id: str, data: dict) -> CanvasState:
        """把画布整体恢复为指定快照（整轮回退的兜底路径）。

        后端重启会丢失内存 undo 栈与轮次标记，此时用随对话消息落盘的
        "本轮开始前快照"恢复。当前状态会先入 undo 栈，回退本身仍可撤销。
        """
        with self._lock:
            current = self.get_canvas(canvas_id)  # 深拷贝同时验证画布存在
            state = CanvasState.from_dict(data)
            state.canvas_id = canvas_id
            state.version = current.version
            state.next_index = max(state.next_index, current.next_index)
            state._store_base = _snapshot(current)
            self.save_canvas(state)
            return self._checkout(state)

    def list_canvases(self) -> list[dict]:
        with self._lock:
            summaries = [
                {
                    "canvas_id": cid,
                    "name": s.name or f"画布 {cid[:6]}",
                    "node_count": len(s.nodes),
                    "updated_at": s.updated_at,
                }
                for cid, s in self._canvases.items()
            ]
            summaries.sort(key=lambda x: x["updated_at"], reverse=True)
            return summaries

    def delete_canvas(self, canvas_id: str) -> None:
        with self._lock:
            if canvas_id not in self._canvases:
                raise ValueError(f"画布不存在: {canvas_id}")
            del self._canvases[canvas_id]
            self._history.pop(canvas_id, None)
            self._redo.pop(canvas_id, None)
            self._round_markers.pop(canvas_id, None)


class FileStore(InMemoryStore):
    """内存 + 文件持久化存储，后端重启后仍可恢复画布状态"""

    def __init__(self, data_dir: str | None = None):
        super().__init__()
        if data_dir is None:
            data_dir = os.getenv("CANVAS_DATA_DIR")
        if data_dir is None:
            # 默认放在 backend/data/canvases
            data_dir = str(Path(__file__).resolve().parent.parent.parent / "data" / "canvases")
        self._data_dir = Path(data_dir)
        self._data_dir.mkdir(parents=True, exist_ok=True)
        # image_url -> 画布显示尺寸：避免每次 GET 都重复解析图片文件
        self._image_size_cache: dict[str, tuple[int, int]] = {}

    def _canvas_path(self, canvas_id: str) -> Path:
        # 用 canvas_id 作为文件名（uuid，安全）
        return self._data_dir / f"{canvas_id}.json"

    def _load_from_disk(self, canvas_id: str) -> CanvasState | None:
        path = self._canvas_path(canvas_id)
        if not path.exists():
            return None
        try:
            with path.open("r", encoding="utf-8") as f:
                data = json.load(f)
            return CanvasState.from_dict(data)
        except (json.JSONDecodeError, KeyError, OSError) as e:
            logger.warning("画布文件读取失败（按不存在处理）: %s: %s", path.name, e)
            return None

    def create_canvas(self, name: str = "") -> CanvasState:
        with self._lock:
            # 不走 save_canvas（避免创建动作本身被入栈为可撤销点）
            state = create_canvas(name)
            self._canvases[state.canvas_id] = state
            self._history[state.canvas_id] = []
            self._redo[state.canvas_id] = []
            # 写入磁盘
            path = self._canvas_path(state.canvas_id)
            try:
                with path.open("w", encoding="utf-8") as f:
                    json.dump(state.to_dict(), f, ensure_ascii=False)
            except OSError as e:
                logger.warning("新建画布落盘失败（内存仍可用）: %s: %s", path.name, e)
            return self._checkout(state)

    def get_canvas(self, canvas_id: str) -> CanvasState:
        with self._lock:
            # 优先内存，其次磁盘（懒加载，支持后端重启后恢复）
            if canvas_id in self._canvases:
                state = self._canvases[canvas_id]
                changed = normalize_state_image_sizes(state, self._image_size_cache)
                if relativize_state_images(state):
                    changed = True
                if changed:
                    state.version += 1
                    self._write_canvas(state)
                # 返回深拷贝：调用方修改不影响内存中的"旧状态"，保证 undo 历史正确
                return self._checkout(state)
            state = self._load_from_disk(canvas_id)
            if state is None:
                raise ValueError(f"画布不存在: {canvas_id}")
            changed = normalize_state_image_sizes(state, self._image_size_cache)
            if relativize_state_images(state):
                changed = True
            if changed:
                state.version += 1
                self._write_canvas(state)
            self._canvases[canvas_id] = state
            return self._checkout(state)

    def _write_canvas(self, state: CanvasState) -> None:
        """写回画布快照；用于正常保存与无撤销点的数据迁移。

        原子写：先写 .tmp 再 os.replace 替换。直接覆写主文件时，
        并发的列表轮询（list_canvases glob 读同一文件）会读到写了一半的
        JSON 而把该画布从列表里静默剔除——表现为"画布管理里有时不显示画布"。
        """
        path = self._canvas_path(state.canvas_id)
        tmp = path.with_suffix(".json.tmp")
        try:
            with tmp.open("w", encoding="utf-8") as f:
                json.dump(state.to_dict(), f, ensure_ascii=False)
        except OSError as e:
            logger.error("画布快照写入临时文件失败（本次落盘放弃，内存仍为新版本）: %s: %s", tmp.name, e)
            return
        # Windows 下目标文件被并发读者瞬间占用会 PermissionError，短暂重试
        for _ in range(6):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                time.sleep(0.02)
        # 放弃本次落盘（内存仍是新版本，下次保存再写）；清理残留临时文件
        logger.error("画布落盘重试 6 次仍被占用，放弃本次写入: %s", path.name)
        try:
            tmp.unlink()
        except OSError as e:
            logger.warning("残留临时文件清理失败: %s: %s", tmp.name, e)

    def save_canvas(self, state: CanvasState) -> None:
        with self._lock:
            # base64 节点图片落盘为文件，画布 JSON 只存 http URL（KB 级）
            materialize_state_images(state)
            # 生成服务未返回可靠尺寸时，以最终图片真实比例为准
            normalize_state_image_sizes(state, self._image_size_cache)
            super().save_canvas(state)
            # 写入磁盘，确保刷新/重启后可恢复
            self._write_canvas(state)

    def undo(self, canvas_id: str) -> CanvasState | None:
        with self._lock:
            prev = super().undo(canvas_id)
            if prev is not None:
                # 历史快照可能含旧 base64，落盘前同样物化为文件
                materialize_state_images(prev)
                normalize_state_image_sizes(prev, self._image_size_cache)
                # 同步写回磁盘，保持内存/磁盘一致
                self._canvases[canvas_id] = _restore(_snapshot(prev))
                self._write_canvas(prev)
                prev = self._checkout(prev)
            return prev

    def undo_to_round(self, canvas_id: str, round_id: str) -> CanvasState | None:
        with self._lock:
            prev = super().undo_to_round(canvas_id, round_id)
            if prev is not None:
                # 与 undo/redo 一致：回退结果必须写回磁盘，
                # 否则刷新/重启会重新读到回退前的旧文件
                materialize_state_images(prev)
                normalize_state_image_sizes(prev, self._image_size_cache)
                self._canvases[canvas_id] = _restore(_snapshot(prev))
                self._write_canvas(prev)
                prev = self._checkout(prev)
            return prev

    def redo(self, canvas_id: str) -> CanvasState | None:
        with self._lock:
            nxt = super().redo(canvas_id)
            if nxt is not None:
                materialize_state_images(nxt)
                normalize_state_image_sizes(nxt, self._image_size_cache)
                self._canvases[canvas_id] = _restore(_snapshot(nxt))
                self._write_canvas(nxt)
                nxt = self._checkout(nxt)
            return nxt

    def list_canvases(self) -> list[dict]:
        """内存 + 磁盘合并列出所有画布摘要（磁盘文件为全集，内存数据更新）"""
        with self._lock:
            seen: dict[str, dict] = {}
            # 磁盘全集（重启后内存只含已访问过的画布，以磁盘为准）
            for path in self._data_dir.glob("*.json"):
                cid = path.stem
                try:
                    with path.open("r", encoding="utf-8") as f:
                        data = json.load(f)
                    state = self._canvases.get(cid)
                    if state is not None:
                        # 内存中的版本更新（含未落盘的 updated_at）
                        seen[cid] = {
                            "canvas_id": cid,
                            "name": state.name or f"画布 {cid[:6]}",
                            "node_count": len(state.nodes),
                            "updated_at": state.updated_at,
                        }
                    else:
                        seen[cid] = {
                            "canvas_id": cid,
                            "name": data.get("name") or f"画布 {cid[:6]}",
                            "node_count": len(data.get("nodes", {})),
                            "updated_at": data.get("updated_at", 0),
                        }
                except (json.JSONDecodeError, OSError) as e:
                    # 读失败/半截文件：回退内存版本（若有），绝不静默缺项——
                    # 列表里少一个画布比显示旧数据更让用户困惑
                    logger.warning("画布列表读取失败（回退内存版本）: %s: %s", path.name, e)
                    state = self._canvases.get(cid)
                    if state is not None:
                        seen[cid] = {
                            "canvas_id": cid,
                            "name": state.name or f"画布 {cid[:6]}",
                            "node_count": len(state.nodes),
                            "updated_at": state.updated_at,
                        }
                    continue
            # 内存中存在但磁盘没有的（理论上不会出现，防御性保留）
            for cid, state in self._canvases.items():
                if cid not in seen:
                    seen[cid] = {
                        "canvas_id": cid,
                        "name": state.name or f"画布 {cid[:6]}",
                        "node_count": len(state.nodes),
                        "updated_at": state.updated_at,
                    }
            summaries = list(seen.values())
            summaries.sort(key=lambda x: x["updated_at"], reverse=True)
            return summaries

    def delete_canvas(self, canvas_id: str) -> None:
        with self._lock:
            path = self._canvas_path(canvas_id)
            exists = path.exists()
            if not exists and canvas_id not in self._canvases:
                raise ValueError(f"画布不存在: {canvas_id}")
            # 删除前收集该画布引用的本地图片（旧平铺格式），用于级联清理
            state = self._canvases.get(canvas_id) or self._load_from_disk(canvas_id)
            referenced = [
                n.image_url for n in (state.nodes.values() if state else [])
                if n.image_url and is_local_image_url(n.image_url)
            ]
            # 清内存与撤销/重做历史
            self._canvases.pop(canvas_id, None)
            self._history.pop(canvas_id, None)
            self._redo.pop(canvas_id, None)
            self._round_markers.pop(canvas_id, None)
            # 删磁盘文件
            if exists:
                try:
                    path.unlink()
                except OSError as e:
                    logger.warning("画布文件删除失败: %s: %s", path.name, e)
            # 级联删除图片：整删画布子目录（新归类格式），再删旧平铺格式的引用文件
            self._delete_canvas_images(canvas_id, referenced)

    def _delete_canvas_images(self, canvas_id: str, referenced_urls: list[str]) -> None:
        """画布删除后清理其图片文件；失败不阻断删除流程"""
        import shutil

        # 新格式：images/{canvas_id}/ 整目录
        canvas_dir = IMAGES_DIR / canvas_id
        if canvas_dir.is_dir():
            try:
                shutil.rmtree(canvas_dir)
            except OSError as e:
                logger.warning("画布图片目录删除失败: %s: %s", canvas_dir, e)
        # 旧格式：平铺在根目录的引用文件（别的画布未引用才安全删——
        # 平铺时代图片不区分归属，仅当文件不在任何其他画布 JSON 中时删除）
        if not referenced_urls:
            return
        other_refs: set[str] = set()
        for p in self._data_dir.glob("*.json"):
            if p.stem == canvas_id:
                continue
            try:
                with p.open("r", encoding="utf-8") as f:
                    d = json.load(f)
                for n in d.get("nodes", {}).values():
                    u = n.get("image_url") or ""
                    if u and is_local_image_url(u):
                        try:
                            other_refs.add(_rel_from_url(u))
                        except ValueError as e:
                            # 非本地图片 URL / 畸形 URL：跳过该节点，不影响其它引用统计
                            logger.debug("级联清理跳过无法解析的图片 URL: %s: %s", p.name, e)
            except (json.JSONDecodeError, OSError) as e:
                logger.warning("级联清理时其他画布读取失败（跳过该文件）: %s: %s", p.name, e)
                continue
        for url in referenced_urls:
            try:
                rel = _rel_from_url(url)
            except ValueError:
                continue
            if rel in other_refs:
                continue  # 仍被其他画布引用，保留
            try:
                (IMAGES_DIR / rel).unlink()
            except OSError as e:
                logger.warning("旧格式图片删除失败: %s: %s", rel, e)
