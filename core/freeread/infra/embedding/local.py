"""内置本地嵌入模型：onnxruntime（CPU）+ tokenizers，mean pooling 后 L2 归一化。

模型文件在 <data_dir>/models/<model_id>/，由 download() 从 Hugging Face（或镜像）获取。
推理是同步的 CPU 计算，调用方用 asyncio.to_thread；线程数取一半核，避免卡住解析和界面。
"""

import hashlib
import json
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Literal

import httpx

from freeread.infra.embedding.downloader import DownloadItem, Progress, download_all, is_complete
from freeread.infra.embedding.registry import LocalModelSpec
from freeread.infra.parsers.installer import EngineInstaller, Report
from freeread.infra.parsers.subprocess_engine import engine_env, scripts_dir, venv_python

PACKAGES = ("onnxruntime==1.32.0", "numpy==2.5.5", "tokenizers==0.23.3")
RUNTIME = "embedding-" + hashlib.sha256(" ".join(PACKAGES).encode()).hexdigest()[:12]
RUNTIME_BYTES = 100 << 20
BATCH = 32
DEFAULT_MIRROR = "https://huggingface.co"
Kind = Literal["passage", "query"]


class ModelNotDownloaded(RuntimeError):
    pass


class LocalEmbedder:
    def __init__(self, spec: LocalModelSpec, models_dir: Path) -> None:
        self.spec = spec
        self.dir = models_dir / spec.id
        self._lock = threading.Lock()
        self._root = models_dir.parent / "engines"
        self._python = venv_python(self._root / RUNTIME)
        self._worker: subprocess.Popen | None = None
        self._io = ThreadPoolExecutor(max_workers=1, thread_name_prefix="embedding-io")

    def runtime_ready(self) -> bool:
        return self._python.is_file()

    async def install_runtime(self, report: Report, index_url: str = "") -> None:
        if not self.runtime_ready():
            await EngineInstaller(root=self._root).install_environment(
                RUNTIME, PACKAGES, "import numpy, onnxruntime, tokenizers", report, index_url
            )

    # ---------------------------------------------------------------- 下载

    def items(self, mirror: str = DEFAULT_MIRROR) -> list[DownloadItem]:
        base = f"{mirror.rstrip('/')}/{self.spec.repo}/resolve/{self.spec.revision}"
        return [
            DownloadItem(f"{base}/{f.path}", self.dir / f.path, f.sha256, f.size)
            for f in self.spec.files
        ]

    def is_downloaded(self) -> bool:
        return all(is_complete(i) for i in self.items())

    def downloaded_bytes(self) -> int:
        total = 0
        for i in self.items():
            for p in (i.dest, i.dest.with_name(i.dest.name + ".part")):
                if p.is_file():
                    total += p.stat().st_size
        return total

    async def download(
        self, client: httpx.AsyncClient, mirror: str, progress: Progress | None = None
    ) -> None:
        await download_all(self.items(mirror), client, progress)

    # ---------------------------------------------------------------- 推理

    def _request(self, request: dict):
        with self._lock:
            if self._worker is None or self._worker.poll() is not None:
                self._stop()
                if not self.is_downloaded():
                    raise ModelNotDownloaded(f"嵌入模型 {self.spec.id} 尚未下载")
                self._worker = subprocess.Popen(
                    [
                        str(self._python),
                        "-I",
                        str(scripts_dir() / "embedding_worker.py"),
                        str(self.dir / self.spec.onnx),
                        str(self.dir / self.spec.tokenizer),
                        str(self.spec.max_tokens),
                    ],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    env=engine_env(),
                    encoding="utf-8",
                )
            try:
                return self._io.submit(self._exchange, self._worker, request).result(timeout=120)
            except (ValueError, OSError):
                self._stop()
                raise RuntimeError("本地推理进程异常退出，请重试") from None

    @staticmethod
    def _exchange(worker: subprocess.Popen, request: dict):
        assert worker.stdin and worker.stdout
        worker.stdin.write(json.dumps(request) + "\n")
        worker.stdin.flush()
        return json.loads(worker.stdout.readline())

    def token_len(self, text: str) -> int:
        return self._request({"length": text})

    def embed(self, texts: list[str], kind: Kind = "passage") -> list[list[float]]:
        if not texts:
            return []
        prefix = self.spec.query_prefix if kind == "query" else self.spec.passage_prefix
        # 按长度排序再分批，减少 padding
        order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
        out: list[list[float] | None] = [None] * len(texts)
        for start in range(0, len(order), BATCH):
            idx = order[start : start + BATCH]
            vectors = self._request({"texts": [prefix + texts[index] for index in idx]})
            for index, vector in zip(idx, vectors, strict=True):
                out[index] = vector
        return out  # type: ignore[return-value]

    def unload(self) -> None:
        with self._lock:
            self._stop()

    def close(self) -> None:
        self.unload()
        self._io.shutdown()

    def _stop(self) -> None:
        if self._worker:
            with self._worker as worker:
                worker.kill()
            self._worker = None
