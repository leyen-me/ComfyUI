"""MCP 服务端纯逻辑测试（不联网、不跑模型）。"""

from __future__ import annotations

import base64
import unittest

from base import DbTestCase  # noqa: F401  (确保 src 进入 sys.path)
from filmline import generation
from filmline.errors import InvalidArgument
from filmline.mcp import config, jobs, refs
from filmline.mcp.runner import _validate_seed, _validate_size, _validate_tier


class LoaderSwitchTest(unittest.TestCase):
    def test_input_loader_uses_native_node(self) -> None:
        wf = generation.image_workflow(
            prompt="换成雨夜",
            size="1:1",
            count=1,
            refs=["mcp_ref_ab.png"],
            ref_loader="input",
        )
        self.assertEqual(wf.prompt["11"]["class_type"], "LoadImage")
        self.assertEqual(wf.prompt["11"]["inputs"]["image"], "mcp_ref_ab.png")
        # 参考图仍然按时序接入文本编码器，且图像被裁到目标画布
        self.assertEqual(wf.prompt["31"]["class_type"], "ImageScale")
        self.assertEqual(wf.prompt["31"]["inputs"]["width"], 1024)
        self.assertEqual(wf.prompt["5"]["inputs"]["images.image_1"], ["31", 0])
        self.assertEqual(wf.prompt["5"]["inputs"]["resolution"], 0)

    def test_asset_loader_is_default(self) -> None:
        wf = generation.image_workflow(
            prompt="x", size="1:1", count=1, refs=["a/b.png"]
        )
        self.assertEqual(wf.prompt["11"]["class_type"], "FilmlineLoadImage")
        self.assertEqual(wf.prompt["11"]["inputs"]["path"], "a/b.png")

    def test_rejects_unknown_loader(self) -> None:
        with self.assertRaises(InvalidArgument):
            generation.image_workflow(
                prompt="x", size="1:1", count=1, refs=["a.png"], ref_loader="url"
            )


class ParameterValidationTest(unittest.TestCase):
    def test_size_and_tier(self) -> None:
        self.assertEqual(_validate_size("16:9"), "16:9")
        self.assertEqual(_validate_tier("2k"), "2k")
        with self.assertRaises(InvalidArgument):
            _validate_size("21:9")
        with self.assertRaises(InvalidArgument):
            _validate_tier("4k")

    def test_seed(self) -> None:
        self.assertEqual(_validate_seed(0), 0)
        self.assertEqual(_validate_seed(2**31 - 1), 2**31 - 1)
        with self.assertRaises(InvalidArgument):
            _validate_seed(-1)
        with self.assertRaises(InvalidArgument):
            _validate_seed(2**31)
        self.assertGreaterEqual(_validate_seed(None), 0)


class ReferenceFormatTest(unittest.TestCase):
    def test_sniff(self) -> None:
        self.assertEqual(refs._sniff_extension(b"\x89PNG\r\n\x1a\n" + b"0" * 16), ".png")
        self.assertEqual(refs._sniff_extension(b"\xff\xd8\xff\xe0"), ".jpg")
        self.assertEqual(refs._sniff_extension(b"RIFF" + b"\x00" * 4 + b"WEBPVP8 "), ".webp")
        self.assertIsNone(refs._sniff_extension(b"not an image"))

    def test_decode_data_uri(self) -> None:
        raw = b"\x89PNG\r\n\x1a\npayload"
        encoded = base64.b64encode(raw).decode()
        self.assertEqual(refs._decode_inline(f"data:image/png;base64,{encoded}"), raw)
        self.assertEqual(refs._decode_inline(encoded), raw)
        with self.assertRaises(InvalidArgument):
            refs._decode_inline("不是 base64")


class JobStoreTest(unittest.TestCase):
    def _job(self, *, status: str = jobs.STATUS_QUEUED) -> jobs.Job:
        job = jobs.Job(
            id=jobs.new_task_id(),
            kind="generate",
            prompt="x",
            size="1:1",
            tier="1k",
            count=1,
            seed=1,
            width=1024,
            height=1024,
        )
        job.status = status
        return job

    def test_queue_position_counts_running_jobs(self) -> None:
        store = jobs.JobStore(keep=10)
        running = self._job(status=jobs.STATUS_RUNNING)
        first = self._job()
        second = self._job()
        for job in (running, first, second):
            store.add(job)

        self.assertIsNone(store.queue_position(running))
        self.assertEqual(store.queue_position(first), 1)
        self.assertEqual(store.queue_position(second), 2)
        self.assertEqual(store.pending_count(), 3)

    def test_prune_keeps_running_and_drops_oldest_finished(self) -> None:
        store = jobs.JobStore(keep=3)
        done = [self._job(status=jobs.STATUS_SUCCEEDED) for _ in range(3)]
        running = self._job(status=jobs.STATUS_RUNNING)
        for job in [*done, running]:
            store.add(job)

        remaining = {job.id for job in store.list(limit=10)}
        self.assertIn(done[-1].id, remaining)
        self.assertIn(running.id, remaining)
        self.assertNotIn(done[0].id, remaining)

    def test_to_dict_exposes_urls_and_eta(self) -> None:
        job = self._job()
        job.images = [jobs.ImageRecord("a.png", "0001_a.png", 100, 1024, 1024)]
        payload = job.to_dict(base_url="http://host:8900", queue_position=2)
        self.assertEqual(
            payload["images"][0]["url"], f"http://host:8900/files/{job.id}/0001_a.png"
        )
        self.assertEqual(payload["eta_seconds"], 120)
        self.assertEqual(payload["width"], 1024)


class PngSizeTest(unittest.TestCase):
    def test_reads_ihdr(self) -> None:
        header = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + (1024).to_bytes(4, "big") + (
            768
        ).to_bytes(4, "big")
        self.assertEqual(jobs.png_size(header), (1024, 768))
        self.assertIsNone(jobs.png_size(b"not a png"))


class ConfigTest(unittest.TestCase):
    def test_lan_ip_is_not_loopback(self) -> None:
        address = config.lan_ip()
        self.assertFalse(address.startswith("127."))
        self.assertNotIn(address, ("0.0.0.0", "::"))

    def test_public_base_url_override(self) -> None:
        import os

        previous = os.environ.get("MCP_PUBLIC_BASE_URL")
        os.environ["MCP_PUBLIC_BASE_URL"] = "http://example.lan:8900/"
        try:
            self.assertEqual(config.public_base_url(), "http://example.lan:8900")
        finally:
            if previous is None:
                os.environ.pop("MCP_PUBLIC_BASE_URL", None)
            else:
                os.environ["MCP_PUBLIC_BASE_URL"] = previous


if __name__ == "__main__":
    unittest.main()
