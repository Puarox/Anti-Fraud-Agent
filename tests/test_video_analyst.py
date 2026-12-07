"""Offline tests for deterministic video QA and adaptive frame sampling."""

import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np

from jinjing.agents.video_analyst import VideoAnalyst, VideoIndex
from jinjing.agents.vision import NullVision, OpenAiVision
from jinjing.intake.media import video_frames
from jinjing.tools.tool_registry import default_tool_registry

VISUAL_LIMITATION = "视觉语义未配置，仅使用本地 OCR/ASR 线索"


def fake_manifest():
    return {
        "case_id": "fake-video-case",
        "media_type": "video",
        "observations": [
            {"type": "asr", "start_ms": 0, "end_ms": 2500,
             "text": "你好 我是客服中心", "evidence_id": "ev_001"},
            {"type": "asr", "start_ms": 3000, "end_ms": 5500,
             "text": "请把资金转到安全账户", "evidence_id": "ev_002"},
            {"type": "ocr", "at_ms": 500, "text": "客服中心", "evidence_id": "ev_003"},
        ],
        "frame_samples": [
            {"file": "frame_000.jpg", "at_ms": 0},
            {"file": "frame_001.jpg", "at_ms": 500},
            {"file": "frame_002.jpg", "at_ms": 3000},
        ],
        "tool_status": {"asr": "DONE", "ocr_qr": "DONE"},
    }


class FakeVisionClient:
    """Implements the tiny ``chat(payload) -> str`` surface used by OpenAiVision."""

    def __init__(self, answer="画面里有一辆红色汽车"):
        self.answer = answer
        self.payloads = []

    def chat(self, payload):
        self.payloads.append(payload)
        return self.answer


class VideoAnalystTest(unittest.TestCase):
    def setUp(self):
        self.index = VideoIndex.from_manifest(fake_manifest())
        self.analyst = VideoAnalyst(vision=NullVision())

    def test_summary_with_asr_returns_chronological_timeline(self):
        result = self.analyst.ask_index(self.index, "这个视频讲了什么？")
        self.assertEqual(result["intent"], "SUMMARY")
        self.assertEqual(result["status"], "HIT")
        self.assertIn("00:00", result["answer"])
        self.assertIn("请把资金转到安全账户", result["answer"])
        self.assertEqual([segment["start_ms"] for segment in result["segments"]],
                         sorted(segment["start_ms"] for segment in result["segments"]))
        self.assertTrue(result["segments"])

    def test_exists_with_keyword_hit_returns_time_range_and_evidence(self):
        result = self.analyst.ask_index(self.index, "视频里有没有安全账户？")
        self.assertEqual(result["intent"], "EXISTS")
        self.assertEqual(result["status"], "HIT")
        self.assertIn("00:03", result["answer"])
        self.assertIn("ev_002", result["answer"])
        self.assertEqual(result["segments"][0]["evidence_ids"], ["ev_002"])

    def test_exists_without_hit_and_null_vision_is_unknown(self):
        result = self.analyst.ask_index(self.index, "画面里有没有红色汽车？")
        self.assertEqual(result["intent"], "EXISTS")
        self.assertEqual(result["status"], "UNKNOWN")
        self.assertEqual(result["segments"], [])
        self.assertIn(VISUAL_LIMITATION, result["limitations"])
        self.assertNotIn("红色汽车", result["answer"])

    def test_summary_without_any_text_stays_unknown(self):
        index = VideoIndex.from_manifest({
            "case_id": "silent-video", "media_type": "video",
            "observations": [{"type": "user_text", "text": "是否涉及诈骗？",
                              "evidence_id": "ev_001"}],
            "frame_samples": [{"file": "frame_000.jpg", "at_ms": 0}],
            "tool_status": {"asr": "ERROR", "ocr_qr": "DONE"},
        })
        result = VideoAnalyst(vision=NullVision()).ask_index(index, "视频讲了什么？")
        self.assertEqual(result["status"], "UNKNOWN")
        self.assertIn("该视频无语音/文字线索", result["limitations"])

    def test_openai_vision_uses_fake_client_without_network(self):
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "frame.jpg"
            cv2.imwrite(str(image), np.zeros((1200, 1600, 3), dtype=np.uint8))
            client = FakeVisionClient()
            backend = OpenAiVision(api_key="test-key", base_url="https://vlm.example/v1",
                                   model="fake-model", allow_upload=True, client=client)
            with patch("jinjing.agents.vision.urllib.request.urlopen",
                       side_effect=AssertionError("must not use the network")):
                result = backend.describe([{"path": str(image), "at_ms": 0,
                                            "frame": "frame.jpg"}],
                                          "有没有红色汽车？")
        self.assertEqual(result["status"], "HIT")
        self.assertEqual(result["answer"], "画面里有一辆红色汽车")
        self.assertEqual(len(client.payloads), 1)
        content = client.payloads[0]["messages"][1]["content"]
        image_url = next(item["image_url"]["url"] for item in content
                         if item["type"] == "image_url")
        encoded = image_url.split(",", 1)[1]
        decoded = cv2.imdecode(np.frombuffer(base64.b64decode(encoded), np.uint8),
                               cv2.IMREAD_COLOR)
        self.assertLessEqual(max(decoded.shape[:2]), 768)

    def test_vision_requires_explicit_upload_flag(self):
        client = FakeVisionClient()
        backend = OpenAiVision(api_key="test-key", base_url="https://vlm.example/v1",
                               allow_upload=False, client=client)
        result = backend.describe([], "有没有红色汽车？")
        self.assertEqual(result["status"], "UNAVAILABLE")
        self.assertIn("JINJING_VLM_ALLOW_UPLOAD", result["limitations"][0])
        self.assertEqual(client.payloads, [])

    def test_analyst_uses_available_vision_backend_for_missed_text(self):
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "frame.jpg"
            cv2.imwrite(str(image), np.zeros((64, 64, 3), dtype=np.uint8))
            index = VideoIndex.from_manifest(
                fake_manifest(), case_dir=None)
            index.frames[0]["path"] = image
            client = FakeVisionClient("画面里有一辆红色汽车")
            backend = OpenAiVision(api_key="test-key", base_url="https://vlm.example/v1",
                                   model="fake-model", allow_upload=True, client=client)
            result = VideoAnalyst(vision=backend).ask_index(index, "画面里有没有红色汽车？")
        self.assertEqual(result["status"], "HIT")
        self.assertIn("红色汽车", result["answer"])
        self.assertEqual(len(client.payloads), 1)


class AdaptiveFrameSamplingTest(unittest.TestCase):
    def test_short_video_gets_more_than_one_frame(self):
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "clip.mp4"
            writer = cv2.VideoWriter(str(video), cv2.VideoWriter_fourcc(*"mp4v"),
                                     10, (64, 64))
            if not writer.isOpened():
                writer.release()
                self.skipTest("OpenCV video writer is unavailable in this environment")
            for index in range(20):  # 2 seconds at 10 fps
                writer.write(np.full((64, 64, 3), (index * 10) % 255, dtype=np.uint8))
            writer.release()

            frames = video_frames(video, Path(directory) / "frames")
            self.assertGreaterEqual(len(frames), 4)
            self.assertTrue(all(path.is_file() for path, _ in frames))
            self.assertEqual([at_ms for _, at_ms in frames],
                             sorted(at_ms for _, at_ms in frames))


class UnderstandVideoToolTest(unittest.TestCase):
    def test_registration_and_receipt_contract(self):
        tool = default_tool_registry()["UNDERSTAND_VIDEO"]
        self.assertTrue(tool.available({"media_type": "video"}))
        self.assertFalse(tool.available({"media_type": "text"}))
        self.assertEqual(tool.side_effect, "local_compute")

        receipt = {
            "answer": "命中视频线索", "intent": "EXISTS", "status": "HIT",
            "segments": [{"start_ms": 0, "end_ms": 3000, "text": "安全账户",
                          "evidence_ids": ["ev_001"]}],
            "limitations": [VISUAL_LIMITATION],
        }
        with patch("jinjing.agents.video_analyst.VideoAnalyst.ask", return_value=receipt):
            observation = tool.execute({"case_id": "case-video"}, {"query": "有没有安全账户？"})
        self.assertEqual(observation["status"], "HIT")
        self.assertEqual(observation["source"], "local_video_analyst")
        self.assertEqual(observation["evidence_ids"], ["ev_001"])
        self.assertEqual(observation["limitations"], [VISUAL_LIMITATION])
        summary, items = tool.summarize(observation)
        self.assertIn("视频问答：HIT", summary)
        self.assertIn("00:00", summary)
        self.assertEqual(items, ["安全账户"])


if __name__ == "__main__":
    unittest.main()
