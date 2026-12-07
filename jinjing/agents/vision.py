"""Optional vision backends for the video analyst.

The default is deliberately ``NullVision``: no frames leave this machine unless
the operator both supplies an OpenAI-compatible endpoint and explicitly opts in
with ``JINJING_VLM_ALLOW_UPLOAD=1``. Only the already-redacted preview frames are
preferred when a path is available, and every frame is downscaled to <=768 px
and JPEG-encoded before upload.
"""

from __future__ import annotations

import base64
import json
import os
import urllib.request
from typing import Any, Protocol, runtime_checkable

import cv2

DEFAULT_MODEL = "gpt-4o-mini"
MAX_FRAMES = 4
MAX_DIMENSION = 768
SYSTEM_PROMPT = (
    "你是视频画面审阅助手。只能根据用户提供的画面回答，不要使用画面之外的知识，"
    "不要编造画面里没有的内容。回答必须两行：第一行写“结论：是/否/不确定”，"
    "第二行用一句话给出画面依据；看不清、被遮挡或无法判断时结论写“不确定”。"
)


@runtime_checkable
class VisionBackend(Protocol):
    """Minimal contract used by ``VideoAnalyst``."""

    name: str

    @property
    def available(self) -> bool:
        ...

    def describe(self, frames: list[dict], question: str) -> dict:
        ...


def _unavailable(limitation: str) -> dict:
    return {"status": "UNAVAILABLE", "answer": None, "limitations": [limitation]}


class NullVision:
    """Default backend: never sends anything, never invents visual facts."""

    name = "null"

    @property
    def available(self) -> bool:
        return False

    def describe(self, frames: list[dict], question: str) -> dict:
        return _unavailable("视觉语义未配置，仅使用本地 OCR/ASR 线索")


def _resize(frame, max_dimension: int = MAX_DIMENSION):
    height, width = frame.shape[:2]
    longest = max(height, width)
    if longest <= max_dimension:
        return frame
    scale = max_dimension / float(longest)
    return cv2.resize(frame, (max(1, int(width * scale)), max(1, int(height * scale))),
                      interpolation=cv2.INTER_AREA)


def _encode_frame(path: str | os.PathLike) -> str | None:
    frame = cv2.imread(str(path))
    if frame is None:
        return None
    frame = _resize(frame)
    ok, buffer = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
    if not ok:
        return None
    return base64.b64encode(buffer.tobytes()).decode("ascii")


class OpenAiVision:
    """OpenAI-compatible chat-completions vision client.

    Network access is gated: ``available`` is false unless an API key, an
    explicit base URL and ``JINJING_VLM_ALLOW_UPLOAD=1`` are all present.
    Tests inject ``client`` with a ``chat(payload) -> str`` method so no real
    request is made.
    """

    name = "openai_vlm"

    def __init__(self, api_key: str | None = None, base_url: str | None = None,
                 model: str | None = None, allow_upload: bool | None = None,
                 timeout: float = 30.0, client: Any | None = None) -> None:
        self.api_key = api_key if api_key is not None else os.getenv("JINJING_VLM_API_KEY", "")
        raw_base = base_url if base_url is not None else os.getenv("JINJING_VLM_BASE_URL", "")
        self.base_url = raw_base.rstrip("/")
        self.model = model if model is not None else os.getenv("JINJING_VLM_MODEL", DEFAULT_MODEL)
        if allow_upload is None:
            self.allow_upload = os.getenv("JINJING_VLM_ALLOW_UPLOAD", "0") == "1"
        else:
            self.allow_upload = bool(allow_upload)
        self.timeout = timeout
        self.client = client

    @property
    def available(self) -> bool:
        return bool(self.api_key and self.base_url and self.allow_upload)

    def _post(self, payload: dict) -> str:
        request = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {self.api_key}"},
        )
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
        return data["choices"][0]["message"]["content"]

    def _chat(self, payload: dict) -> str:
        if self.client is not None:
            return self.client.chat(payload)
        return self._post(payload)

    def describe(self, frames: list[dict], question: str) -> dict:
        if not self.allow_upload:
            return _unavailable("视觉上传未开启（需显式设置 JINJING_VLM_ALLOW_UPLOAD=1）")
        if not self.api_key or not self.base_url:
            return _unavailable("视觉语义未配置，仅使用本地 OCR/ASR 线索")

        images = []
        skipped = 0
        for item in frames[:MAX_FRAMES]:
            path = item.get("path")
            if not path:
                skipped += 1
                continue
            encoded = _encode_frame(path)
            if encoded is None:
                skipped += 1
                continue
            images.append(encoded)
        if not images:
            return _unavailable("没有可发送的视频帧")

        content: list[dict] = [{"type": "text", "text": f"问题：{question}"}]
        content.extend({"type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{encoded}"}}
                       for encoded in images)
        payload = {
            "model": self.model,
            "temperature": 0,
            "max_tokens": 300,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": content},
            ],
        }
        limitations = (["部分视频帧无法读取，已跳过"] if skipped else [])
        try:
            answer = str(self._chat(payload)).strip()
        except Exception as exc:  # noqa: BLE001 - network/format failures are limitations, not crashes
            return _unavailable(f"视觉后端调用失败：{type(exc).__name__}")
        if not answer:
            return _unavailable("视觉后端返回空答案")
        return {"status": "HIT", "answer": answer, "limitations": limitations}


def get_vision_backend() -> VisionBackend:
    """Return the configured VLM, or NullVision when no endpoint is set."""

    backend = OpenAiVision()
    if backend.api_key and backend.base_url:
        return backend
    return NullVision()
