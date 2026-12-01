"""Optional embeddings for the L1 graph, keyed by model and node content."""

from collections import OrderedDict
from concurrent.futures import Future, TimeoutError
from hashlib import sha256
import json
import logging
import math
from pathlib import Path
from queue import Full, Queue
from tempfile import NamedTemporaryFile
from threading import Lock, Thread
from time import monotonic
from urllib.request import Request, urlopen

logger = logging.getLogger("dafeiyu.memory")
MODELS = {"zhipu": "embedding-3/512", "local": "BAAI/bge-small-zh-v1.5"}
BATCH_SIZE = 16
QUERY_TIMEOUT = 0.4
RETRY_SECONDS = 60


def _fingerprint(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


def _normalize(values) -> tuple[float, ...]:
    vector = tuple(float(value) for value in values)
    norm = math.sqrt(sum(value * value for value in vector))
    if not norm or not math.isfinite(norm):
        raise ValueError("无效的记忆向量")
    return tuple(round(value / norm, 7) for value in vector)


class MemoryVectors:
    def __init__(self, path: Path, backend: str, api_key: str):
        self.path = path
        self.backend = backend
        self.model = MODELS.get(backend)
        self.enabled = bool(self.model) and (backend != "zhipu" or bool(api_key))
        self.api_key = api_key
        self._local = None
        self._mtimes: tuple[int, int] | None = None
        self._persisted: dict = {}
        self._recent: OrderedDict = OrderedDict()
        self._queries: OrderedDict = OrderedDict()
        self._retry_at = 0.0
        self._pending: dict[tuple[str | None, str], Future] = {}
        self._lock = Lock()
        self._jobs: Queue = Queue(maxsize=4)
        self._worker: Thread | None = None

    def _read(self, *, force: bool = False) -> None:
        try:
            stat = self.path.stat()
        except OSError:
            self._persisted = {}
            self._mtimes = None
            return
        stamp = stat.st_mtime_ns, stat.st_size
        if not force and stamp == self._mtimes:
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            if payload.get("model") == self.model:
                self._persisted = {
                    node_id: (item["hash"], _normalize(item["vector"]))
                    for node_id, item in payload["nodes"].items()
                }
            else:
                self._persisted = {}
        except (AttributeError, OSError, KeyError, TypeError, ValueError):
            logger.warning("读取 L1 向量缓存失败，回退到字面召回")
            self._persisted = {}
        self._mtimes = stamp

    def _embed(self, texts: list[str], *, query: bool = False) -> list[tuple[float, ...]]:
        if self.backend == "local":
            if self._local is None:
                from fastembed import TextEmbedding

                self._local = TextEmbedding(model_name=self.model)
            if query:
                raw = self._local.query_embed(texts)
            else:
                raw = self._local.passage_embed(texts)
            return [_normalize(row) for row in raw]

        body = json.dumps(
            {"model": "embedding-3", "input": texts, "dimensions": 512},
            ensure_ascii=False,
        ).encode("utf-8")
        request = Request(
            "https://open.bigmodel.cn/api/paas/v4/embeddings",
            data=body,
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
        )
        with urlopen(request, timeout=2) as response:
            rows = sorted(json.load(response)["data"], key=lambda row: row["index"])
        if [row["index"] for row in rows] != list(range(len(texts))):
            raise ValueError("向量响应索引不完整")
        return [_normalize(row["embedding"]) for row in rows]

    def _entry(self, node_id: str, text_hash: str):
        for entry in (self._recent.get(node_id), self._persisted.get(node_id)):
            if entry and entry[0] == text_hash:
                return entry[1]
        return None

    def refresh(self, nodes: dict[str, str]) -> int:
        """Backfill and prune the persistent index in the nightly process."""
        if not self.enabled:
            return 0
        self._read(force=True)
        entries = {}
        missing = []
        for node_id, text in nodes.items():
            text_hash = _fingerprint(text)
            vector = self._entry(node_id, text_hash)
            if vector:
                entries[node_id] = {"hash": text_hash, "vector": vector}
            else:
                missing.append((node_id, text, text_hash))
        added = 0
        for start in range(0, len(missing), BATCH_SIZE):
            batch = missing[start:start + BATCH_SIZE]
            try:
                vectors = self._embed([text for _, text, _ in batch])
                for (node_id, _, text_hash), vector in zip(batch, vectors, strict=True):
                    entries[node_id] = {"hash": text_hash, "vector": vector}
                    added += 1
            except Exception as exc:
                logger.warning("补齐 L1 向量中断（%s），下一次夜间任务继续", type(exc).__name__)
                break
        if not added and set(entries) == self._persisted.keys():
            return 0
        path = None
        try:
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.path.parent, delete=False
            ) as f:
                path = Path(f.name)
                json.dump({"model": self.model, "nodes": entries}, f, separators=(",", ":"))
            path.replace(self.path)
        except OSError:
            logger.warning("保存 L1 向量缓存失败，下次夜间任务重试")
            return 0
        finally:
            if path is not None:
                path.unlink(missing_ok=True)
        return added

    def _score(self, query: str, nodes: dict[str, str]) -> dict[str, float]:
        self._read()
        fingerprints = {node_id: _fingerprint(text) for node_id, text in nodes.items()}
        vectors = {}
        missing = []
        for node_id, fingerprint in fingerprints.items():
            vector = self._entry(node_id, fingerprint)
            if vector is not None:
                vectors[node_id] = vector
            elif len(missing) < BATCH_SIZE:
                missing.append(node_id)
        if missing:
            built = self._embed([nodes[node_id] for node_id in missing])
            for node_id, vector in zip(missing, built, strict=True):
                self._recent[node_id] = (fingerprints[node_id], vector)
                self._recent.move_to_end(node_id)
                vectors[node_id] = vector
            while len(self._recent) > 128:
                self._recent.popitem(last=False)
        query_vector = self._queries.get(query)
        if query_vector is None:
            query_vector = self._embed([query], query=True)[0]
            self._queries[query] = query_vector
        self._queries.move_to_end(query)
        if len(self._queries) > 128:
            self._queries.popitem(last=False)
        return {
            node_id: max(0.0, min(1.0, sum(x * y for x, y in zip(query_vector, vector))))
            for node_id, vector in vectors.items()
            if len(vector) == len(query_vector)
        }

    def _run(self) -> None:
        while True:
            query, nodes, key, result = self._jobs.get()
            try:
                result.set_result({} if monotonic() < self._retry_at else self._score(query, nodes))
            except Exception as exc:
                self._retry_at = monotonic() + RETRY_SECONDS
                logger.warning("语义召回暂不可用（%s），回退到字面召回", type(exc).__name__)
                result.set_result({})
            finally:
                with self._lock:
                    self._pending.pop(key, None)

    def similarities(self, query: str, nodes: dict[str, str], *, scope: str | None) -> dict[str, float]:
        """Limit foreground latency even when the model is cold or unavailable."""
        if not self.enabled or not nodes or monotonic() < self._retry_at:
            return {}
        query = query.strip()[:300]
        if not query:
            return {}
        key = (scope, query)
        with self._lock:
            result = self._pending.get(key)
            if result is None:
                result = Future()
                try:
                    self._jobs.put_nowait((query, nodes, key, result))
                except Full:
                    return {}
                self._pending[key] = result
                if self._worker is None:
                    self._worker = Thread(target=self._run, name="memory-vectors", daemon=True)
                    self._worker.start()
        try:
            return result.result(timeout=QUERY_TIMEOUT)
        except TimeoutError:
            return {}
