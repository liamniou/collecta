import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

_data = tempfile.TemporaryDirectory()
unittest.addModuleCleanup(_data.cleanup)
os.environ.setdefault("DATA_DIR", _data.name)
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app import config, extract, main, models
from app.models import AWAITING_APPROVAL, Candidate, Job, Match, get_session


def _reset_db():
    models.Base.metadata.drop_all(models.engine)
    models.init_db()


class ImageNumberTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.paths = [os.path.join(directory.name, f"{i}.jpg") for i in range(8)]
        for path in self.paths:
            Image.new("RGB", (20, 20)).save(path)

    def _extract(self, *replies):
        responses = [SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
            content=json.dumps({"movies": movies})))]) for movies in replies]
        with patch.object(extract._llm().chat.completions, "create", side_effect=responses):
            return {m["title"]: m["image_path"] for m in extract.extract_titles("caption", self.paths)}

    def test_numbers_are_resolved_within_each_batch(self):
        got = self._extract([{"title": "Her", "image": 3}, {"title": "Heat", "image": None}],
                            [{"title": "Alien", "image": "2"}, {"title": "Heat", "image": 1}])
        self.assertEqual(got, {"Her": self.paths[2], "Alien": self.paths[7], "Heat": self.paths[6]})

    def test_bogus_numbers_are_ignored(self):
        got = self._extract([{"title": "A", "image": 7}, {"title": "B", "image": -1}, {"title": "C", "image": "x"}], [])
        self.assertEqual(set(got.values()), {""})


class SavedFrameTests(unittest.TestCase):
    def setUp(self):
        _reset_db()
        self.addCleanup(_reset_db)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(patch.stopall)
        patch.object(config, "FRAMES_DIR", os.path.join(directory.name, "frames")).start()
        frame = os.path.join(directory.name, "0001.jpg")
        Image.new("RGB", (40, 60), "red").save(frame)
        patch.object(main.ingest, "ingest", return_value={"source_text": "x", "image_paths": [frame]}).start()
        patch.object(main.extract, "extract_titles", return_value=[
            {"title": t, "year": None, "confidence": 0.9, "image_path": frame} for t in ("Her", "Heat")]).start()
        patch.object(main.tmdb, "match", side_effect=lambda c: {"best": {
            "tmdb_id": len(c["title"]), "title": c["title"], "year": 2000, "poster_path": "", "overview": ""},
            "alternates": []}).start()
        self.client = main.app.test_client()
        with get_session() as session:
            session.add(Job(id="j1", source_url="u", list_name="L", status=AWAITING_APPROVAL))
            # Found before frames were kept.
            session.add(Candidate(job_id="j1", raw_title="Her"))
            session.add(Match(job_id="j1", tmdb_id=3, title="Her", raw_title="Her", state=models.REJECTED))
            session.add(Job(id="j2", source_url="v", list_name="Other", status=AWAITING_APPROVAL))

    def test_rescan_fills_missing_frames_and_files_live_as_long_as_a_list_uses_them(self):
        main._process_job("j1")
        matches = {m["title"]: m for m in self.client.get("/api/jobs/j1").json["matches"]}
        self.assertEqual({t: m["state"] for t, m in matches.items()}, {"Her": "rejected", "Heat": "approved"})
        url = matches["Heat"]["image_url"]
        self.assertTrue(url)
        self.assertEqual(matches["Her"]["image_url"], url)

        def status():
            response = self.client.get(url)
            response.close()
            return response.status_code

        self.assertEqual(status(), 200)
        self.client.post("/api/jobs/j1/add-to", json={"target_id": "j2", "remove": True})
        self.assertEqual(self.client.get("/api/jobs/j2").json["matches"][0]["image_url"], url)
        self.assertEqual(status(), 200)
        self.client.delete("/api/jobs/j2")
        self.assertEqual(status(), 404)


if __name__ == "__main__":
    unittest.main()
