import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

_data = tempfile.TemporaryDirectory()
unittest.addModuleCleanup(_data.cleanup)
os.environ.setdefault("DATA_DIR", _data.name)
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app import ingest


def _video(path: str, *inputs: str) -> str:
    """Concatenate lavfi sources into a small mp4."""
    args = [a for src in inputs for a in ("-f", "lavfi", "-i", src)]
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args, "-filter_complex", f"concat=n={len(inputs)}", path],
                   check=True)
    return path


class VideoFrameTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = directory.name

    def test_static_cards_collapse_to_one_frame_each(self):
        cards = [f"color={c}:s=320x568:d=3:r=10" for c in ("red", "white", "blue")]
        video = _video(os.path.join(self.dir, "v.mp4"), *cards)
        self.assertEqual(len(ingest._sample_frames(video, self.dir)), 3)

    def test_moving_video_is_capped_and_covers_the_whole_clip(self):
        video = _video(os.path.join(self.dir, "v.mp4"), "testsrc=s=320x240:d=60:r=10")
        with patch.object(ingest, "_MAX_FRAMES", 10):
            frames = ingest._sample_frames(video, self.dir)
        numbers = [int(os.path.basename(f)[:4]) for f in frames]
        self.assertEqual(len(numbers), 10)
        self.assertGreater(numbers[-1], 45)

    def test_unreadable_or_long_video_yields_no_frames(self):
        broken = os.path.join(self.dir, "broken.mp4")
        with open(broken, "w") as fh:
            fh.write("not a video")
        self.assertEqual(ingest._sample_frames(broken, self.dir), [])
        video = _video(os.path.join(self.dir, "v.mp4"), "color=red:s=64x64:d=3:r=5")
        with patch.object(ingest, "_MAX_FRAMES_DURATION", 2):
            self.assertEqual(ingest._sample_frames(video, self.dir), [])

    def test_blocked_reel_sends_frames_to_vision(self):
        blocked = {"captions": "", "audio_paths": [], "image_paths": [], "had_media": False,
                   "entry_count": 0, "duration": 0}
        cards = [f"color={c}:s=320x568:d=1:r=10" for c in
                 ("red", "white", "blue", "black", "green", "yellow", "gray", "purple")]
        video = _video(os.path.join(self.dir, "reel.mp4"), *cards)
        with patch.object(ingest, "_download_with_ytdlp", return_value=blocked), \
                patch.object(ingest, "_scrape_video_page", return_value={"caption": "10 films", "video_path": video}), \
                patch.object(ingest, "_transcribe", return_value=""):
            result = ingest.ingest("https://example.com/reel/x", self.dir, "social_video")
        self.assertEqual(len(result["image_paths"]), 8)


if __name__ == "__main__":
    unittest.main()
