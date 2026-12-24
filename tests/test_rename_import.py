import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

_data = tempfile.TemporaryDirectory()
unittest.addModuleCleanup(_data.cleanup)
os.environ.setdefault("DATA_DIR", _data.name)
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app import config, main, models
from app.models import (
    APPROVED, AWAITING_APPROVAL, REJECTED, REVIEW, Candidate, Job, JobSource, Match, Publish, Schedule, get_session,
)
from app.publishers import kometa, radarr, tmdb_list


def _reset_db():
    models.Base.metadata.drop_all(models.engine)
    models.init_db()


class RenameTests(unittest.TestCase):
    def setUp(self):
        _reset_db()
        self.client = main.app.test_client()
        with get_session() as session:
            session.add(Job(id="j1", source_url="https://example.com/a", list_name="Old Name",
                            status=AWAITING_APPROVAL, tmdb_list_id="100"))
            session.add(Match(job_id="j1", tmdb_id=1, title="A", state=APPROVED))
            session.add(Schedule(source_url="https://example.com/a", job_id="j1", name="Old Name"))
            for target in ("tmdb", "radarr", "kometa"):
                session.add(Publish(job_id="j1", target=target, status="ok", detail=""))
        self.addCleanup(patch.stopall)
        self.create = patch.object(tmdb_list, "create_or_update_list",
                                   return_value={"id": "200", "url": "u", "added": 1}).start()
        self.delete = patch.object(tmdb_list, "delete_list").start()
        self.radarr = patch.object(radarr, "rename_import_list", return_value="renamed").start()
        self.kometa = patch.object(kometa, "rename_collection", return_value="moved").start()
        patch.object(kometa, "trigger_run", return_value="run").start()

    def test_renames_everywhere_and_moves_to_new_tmdb_list(self):
        response = self.client.post("/api/jobs/j1/rename", json={"name": "  New   Name "})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["list_name"], "New Name")
        self.create.assert_called_once()
        self.assertIsNone(self.create.call_args.args[2])  # a new list, not a re-sync of 100
        self.radarr.assert_called_once_with("Old Name", "New Name", "100", "200")
        self.assertEqual(self.kometa.call_args.args[:2], ("Old Name", "New Name"))
        self.assertEqual(self.kometa.call_args.args[4], "200")
        self.delete.assert_called_once_with("100")
        with get_session() as session:
            job = session.get(Job, "j1")
            self.assertEqual((job.list_name, job.tmdb_list_id), ("New Name", "200"))
            self.assertEqual(session.query(Schedule).one().name, "New Name")

    def test_old_tmdb_list_kept_when_a_target_could_not_be_moved(self):
        self.radarr.side_effect = RuntimeError("radarr down")
        result = self.client.post("/api/jobs/j1/rename", json={"name": "New Name"}).json
        self.delete.assert_not_called()
        self.assertIn(("radarr", "error"), [(r["target"], r["status"]) for r in result["results"]])

    def test_unpublished_list_only_renames_locally(self):
        with get_session() as session:
            session.query(Publish).delete()
            session.get(Job, "j1").tmdb_list_id = ""
        self.client.post("/api/jobs/j1/rename", json={"name": "New Name"})
        for mock in (self.create, self.radarr, self.kometa, self.delete):
            mock.assert_not_called()

    def test_rejects_name_colliding_with_another_list(self):
        with get_session() as session:
            session.add(Job(id="j2", source_url="https://example.com/b", list_name="Taken: Name"))
        response = self.client.post("/api/jobs/j1/rename", json={"name": "taken name"})
        self.assertEqual(response.status_code, 409)
        with get_session() as session:
            self.assertEqual(session.get(Job, "j1").list_name, "Old Name")


class KometaRenameTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        (self.root / "config.yml").write_text(
            "libraries:\n  Films:\n    collection_files:\n    - file: config/collecta-old-name.yml\n")
        (self.root / "collecta-old-name.yml").write_text("collections: {}\n")
        self.addCleanup(patch.stopall)
        patch.object(config, "KOMETA_CONFIG_DIR", self.directory.name).start()
        patch.object(config, "KOMETA_LIBRARY", "Films").start()

    def test_moves_file_and_registration_even_if_plex_rename_fails(self):
        with patch.object(kometa, "rename_plex_collection", side_effect=RuntimeError("no plex")):
            detail = kometa.rename_collection("Old Name", "New Name", [{"tmdb_id": 1}])
        self.assertFalse((self.root / "collecta-old-name.yml").exists())
        self.assertTrue((self.root / "collecta-new-name.yml").exists())
        cfg = (self.root / "config.yml").read_text()
        self.assertNotIn("collecta-old-name.yml", cfg)
        self.assertIn("- file: config/collecta-new-name.yml", cfg)
        self.assertIn("remove the old one manually", detail)

    def test_finds_published_file_when_stored_name_drifted(self):
        (self.root / "config.yml").write_text(
            "libraries:\n  Films:\n    collection_files:\n    - file: config/collecta-top-3-of-2026.yml\n")
        (self.root / "collecta-top-3-of-2026.yml").write_text(
            "# Source: https://example.com/a\ncollections:\n  \"Top 3 of 2026\":\n    tmdb_list: 100\n")
        with patch.object(kometa, "rename_plex_collection", return_value="ok") as plex:
            detail = kometa.rename_collection("Top 2026", "Best of 2026", [{"tmdb_id": 1}],
                                              "https://example.com/a", "200", old_tmdb_list_id="100")
        plex.assert_called_once_with("Top 3 of 2026", "Best of 2026")
        self.assertFalse((self.root / "collecta-top-3-of-2026.yml").exists())
        cfg = (self.root / "config.yml").read_text()
        self.assertNotIn("collecta-top-3-of-2026.yml", cfg)
        self.assertIn("- file: config/collecta-best-of-2026.yml", cfg)
        self.assertIn("Removed config/collecta-top-3-of-2026.yml", detail)

    def test_warns_when_old_file_cannot_be_found(self):
        (self.root / "collecta-old-name.yml").unlink()
        with patch.object(kometa, "rename_plex_collection", return_value="ok"):
            detail = kometa.rename_collection("Old Name", "New Name", [{"tmdb_id": 1}])
        self.assertIn("Could not find the old Kometa file", detail)


class ImportTests(unittest.TestCase):
    def setUp(self):
        _reset_db()
        self.client = main.app.test_client()
        with get_session() as session:
            session.add(Job(id="j1", source_url="https://example.com/a", list_name="List",
                            status=AWAITING_APPROVAL, source_text="original"))
            session.add(Candidate(job_id="j1", raw_title="Known"))
            # Pre-existing row from before matches had timestamps.
            session.add(Match(job_id="j1", tmdb_id=1, title="Known", state=APPROVED))
            session.flush()
            session.query(Match).update({Match.created_at: None})
        self.addCleanup(patch.stopall)
        self.queue = patch.object(main, "_job_queue").start()
        patch.object(main.ingest, "ingest", return_value={"source_text": "imported", "image_paths": []}).start()
        patch.object(main.extract, "extract_titles", return_value=[
            {"title": "Known", "year": 2000, "confidence": 0.9},
            {"title": "Fresh", "year": 2001, "confidence": 0.9},
        ]).start()
        patch.object(main.tmdb, "match", side_effect=lambda c: {"best": {
            "tmdb_id": 2, "title": c["title"], "year": c["year"], "poster_path": "", "overview": ""},
            "alternates": []}).start()

    def test_import_merges_only_new_titles_into_the_list(self):
        response = self.client.post("/api/jobs/j1/import", json={"url": "https://example.com/b"})
        self.assertEqual(response.status_code, 200)
        source_id = response.json["import_id"]
        self.queue.put.assert_called_once_with(("import", source_id))
        main._run_import(source_id)
        with get_session() as session:
            job = session.get(Job, "j1")
            self.assertEqual(sorted(m.title for m in job.matches), ["Fresh", "Known"])
            self.assertEqual(job.status, AWAITING_APPROVAL)
            self.assertEqual(job.source_text, "original")
            src = session.get(JobSource, source_id)
            self.assertEqual((src.status, src.added, src.extracted), ("ok", 1, 2))

    def test_rejects_own_source_and_busy_list(self):
        self.assertEqual(self.client.post("/api/jobs/j1/import", json={"url": "https://example.com/a"}).status_code, 400)
        with get_session() as session:
            session.get(Job, "j1").status = models.INGESTING
        self.assertEqual(self.client.post("/api/jobs/j1/import", json={"url": "https://example.com/b"}).status_code, 409)

    def test_unsynced_counts_titles_added_after_last_sync(self):
        synced = datetime.utcnow() - timedelta(hours=1)
        with get_session() as session:
            session.add(Publish(job_id="j1", target="tmdb", status="ok", created_at=synced))
            session.add(Match(job_id="j1", tmdb_id=3, title="New", state=APPROVED))
        self.assertEqual(self.client.get("/api/jobs/j1").json["unsynced"], {"tmdb": 1})


class AddToListTests(unittest.TestCase):
    def setUp(self):
        _reset_db()
        self.client = main.app.test_client()
        with get_session() as session:
            session.add(Job(id="old", source_url="https://example.com/a", list_name="Old", status=AWAITING_APPROVAL))
            session.add(Match(job_id="old", tmdb_id=1, title="Shared", state=REJECTED))
            session.add(Match(job_id="old", tmdb_id=None, title="Mystery", raw_title="Mystery", state=REVIEW))
            session.add(Job(id="new", source_url="https://example.com/b", list_name="New",
                            content_type="social_video", status=AWAITING_APPROVAL, source_text="caption"))
            session.add(JobSource(id=50, job_id="new", url="https://example.com/c", content_type="text", status="ok"))
            for tmdb_id, title, state, source_id in (
                    (1, "Shared", APPROVED, None), (None, "Mystery", REVIEW, None), (2, "Dropped", REJECTED, None),
                    (3, "Swapped", APPROVED, None), (4, "Unsure", REVIEW, 50)):
                session.add(Match(job_id="new", tmdb_id=tmdb_id, title=title, state=state, source_id=source_id,
                                  raw_title="Original" if title == "Swapped" else title))

    def _add(self, **body):
        return self.client.post("/api/jobs/new/add-to", json={"target_id": "old", **body})

    def test_copies_reviewed_titles_with_state_and_origin(self):
        response = self._add()
        self.assertEqual((response.status_code, response.json), (200, {"id": "old", "added": 2, "skipped": 2}))
        with get_session() as session:
            target = session.get(Job, "old")
            got = {m.title: m for m in target.matches}
            self.assertEqual({t: m.state for t, m in got.items()},
                             {"Shared": REJECTED, "Mystery": REVIEW, "Swapped": APPROVED, "Unsure": REVIEW})
            urls = {src.id: (src.url, src.added) for src in target.sources}
            self.assertEqual(urls[got["Swapped"].source_id], ("https://example.com/b", 1))
            self.assertEqual(urls[got["Unsure"].source_id], ("https://example.com/c", 1))
            self.assertIn("Original", [c.raw_title for c in target.candidates])
            self.assertEqual(len(session.get(Job, "new").matches), 5)

    def test_remove_deletes_only_the_analyzed_list(self):
        self.assertEqual(self._add(remove=True).status_code, 200)
        with get_session() as session:
            self.assertIsNone(session.get(Job, "new"))
            self.assertEqual(len(session.get(Job, "old").matches), 4)

    def test_rejects_invalid_or_busy_targets_without_removing(self):
        self.assertEqual(self._add(target_id="new", remove=True).status_code, 400)
        self.assertEqual(self._add(target_id="missing", remove=True).status_code, 404)
        with get_session() as session:
            session.get(Job, "old").status = models.INGESTING
        self.assertEqual(self._add(remove=True).status_code, 409)
        with get_session() as session:
            self.assertIsNotNone(session.get(Job, "new"))


if __name__ == "__main__":
    unittest.main()
