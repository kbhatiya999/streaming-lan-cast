"""Unit tests for CastPipeline and pipeline stages."""

import unittest
from unittest import mock
from helper.streaming_lan_cast.control.pipeline import (
    CastContext,
    CastPipeline,
    NormalizeRequestStage,
    DeviceResolutionStage,
    CandidateSelectionStage,
    SourceResolutionStage,
    TuningResolutionStage,
    WorkerSpawnStage,
    PipelineError,
)


class TestCastPipeline(unittest.TestCase):
    def test_normalize_request_stage_invalid_url(self):
        ctx = CastContext(request={"url": [""]})
        stage = NormalizeRequestStage()
        with self.assertRaises(PipelineError) as cm:
            stage.process(ctx)
        self.assertEqual(cm.exception.reason, "invalid-url")

    def test_normalize_request_stage_valid_url(self):
        ctx = CastContext(request={"url": ["https://example.com/video"], "quality": ["720p"]})
        stage = NormalizeRequestStage()
        stage.process(ctx)
        self.assertEqual(ctx.url, "https://example.com/video")
        self.assertEqual(ctx.quality, "720p")

    def test_device_resolution_unresponsive(self):
        ctx = CastContext(request={"url": ["https://example.com/video"], "device": ["192.168.1.100"]})
        NormalizeRequestStage().process(ctx)
        with mock.patch("helper.streaming_lan_cast.control.pipeline.peek_device_by_host") as mock_peek:
            mock_peek.return_value = {"unresponsive": True, "name": "Bravia"}
            stage = DeviceResolutionStage()
            with self.assertRaises(PipelineError) as cm:
                stage.process(ctx)
            self.assertEqual(cm.exception.reason, "unresponsive")

    def test_other_devices_setting_reaches_the_cast_process(self):
        for asked, expected in ((["1"], True), ([""], False)):
            last_src = {}
            spawned = self._run_pipeline({"others": asked}, last_src=last_src)
            self.assertEqual("--others" in spawned, expected)
            self.assertEqual(last_src["others"], expected)

    def test_pipeline_execution_flow(self):
        self._run_pipeline({})

    def _run_pipeline(self, extra_request, **ctx_kw):
        ctx = CastContext(
            request={"url": ["https://example.com/video.m3u8"], "media": ["https://example.com/video.m3u8"], "quality": ["best"],
                     **extra_request},
            state_mgr=mock.MagicMock(),
            **ctx_kw,
        )
        with mock.patch("helper.streaming_lan_cast.control.pipeline.spawn_proxy") as mock_spawn, \
             mock.patch("helper.streaming_lan_cast.control.pipeline.create_player", return_value=mock.MagicMock()), \
             mock.patch("helper.streaming_lan_cast.control.pipeline.peek_device_by_host", return_value=None), \
             mock.patch("helper.streaming_lan_cast.control.pipeline._dlna_control_for", return_value=""), \
             mock.patch("helper.streaming_lan_cast.control.pipeline.probe_source") as mock_probe:
            mock_src = mock.MagicMock()
            mock_src.url = "https://example.com/video.m3u8"
            mock_src.castable = True
            mock_src.to_dict.return_value = {"url": "https://example.com/video.m3u8"}
            mock_probe.return_value = mock_src

            pipeline = CastPipeline.default()
            pipeline.execute(ctx)
            self.assertTrue(mock_spawn.called)
            self.assertEqual(ctx.media, "https://example.com/video.m3u8")
            return mock_spawn.call_args.args[0]


if __name__ == "__main__":
    unittest.main()
