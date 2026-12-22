import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

_data = tempfile.TemporaryDirectory()
unittest.addModuleCleanup(_data.cleanup)
os.environ.setdefault("DATA_DIR", _data.name)
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app import config, kometa_status, main, models
from app.models import Job, Publish, get_session


def _line(level, msg, ts="2026-12-22 10:48:16,253"):
    return f"[{ts}] [kometa.py:643]             [{level}]     | {msg:<98} |"


FINISHED = "\n".join([
    _line("DEBUG", 'Run Command: kometa.py --run --run-collections "Cannes|Berlinale"'),
    _line("INFO", "Starting Run"),
    _line("ERROR", "MDBList Error: 404 - List Not found"),
    _line("ERROR", "MDBList Error: 404 - List Not found"),
    _line("INFO", "=" * 40 + " Films Summary " + "=" * 40),
    _line("INFO", "          Title           |   +   |   =   |   -   | Run Time | Status"),
    _line("INFO", "=" * 26 + "|=======|=======|=======|==========|" + "=" * 20),
    _line("INFO", "Cannes                    |     2 |    65 |     1 |  0:00:03 | Updated"),
    _line("INFO", "Berlinale                 |     0 |    88 |     0 |  0:00:02 | Unchanged"),
    _line("INFO", "=" * 40 + " Warning Summary " + "=" * 40),
    _line("INFO", "Count | Message"),
    _line("INFO", "    3 | Config Warning: radarr sub-attribute search not found"),
    _line("INFO", "Finished Run"),
    _line("INFO", "Start Time: 10:48:16 2026-12-22     Finished: 10:48:31 2026-12-22     Run Time: 0:00:14"),
])


class LogParsingTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        logs = Path(self.dir.name, "logs")
        logs.mkdir()
        (logs / "meta-1.log").write_text(FINISHED)
        (logs / "meta.log").write_text(_line("DEBUG", "Run Command: kometa.py tail -f /dev/null"))
        self.addCleanup(patch.stopall)
        patch.object(config, "KOMETA_CONFIG_DIR", self.dir.name).start()

    def test_history_details_and_running_state(self):
        latest, older = kometa_status.runs()
        self.assertEqual((latest["id"], latest["kind"], latest["state"]), ("meta", "scheduled", "running"))
        self.assertEqual(older["label"], "Collections: Cannes, Berlinale")
        self.assertEqual((older["state"], older["run_time"], older["errors"], older["warnings"]), ("finished", "0:00:14", 1, 3))
        self.assertEqual((older["collections"], older["changes"]), (2, 3))
        details = kometa_status.run_details("meta-1")
        self.assertEqual([c["title"] for c in details["collection_summary"]], ["Cannes", "Berlinale"])
        old = time.time() - 3600
        os.utime(Path(self.dir.name, "logs", "meta.log"), (old, old))
        self.assertEqual(kometa_status.runs()[0]["state"], "interrupted")

    def test_log_filtering_and_path_safety(self):
        problems = kometa_status.log_tail("meta-1", level="problems")["lines"]
        self.assertEqual([l["level"] for l in problems], ["ERROR", "ERROR"])
        for bad in ("../config", "meta-1/../../x", "foo"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                kometa_status.log_tail(bad)


class RunAPITests(unittest.TestCase):
    def setUp(self):
        models.Base.metadata.drop_all(models.engine)
        models.init_db()
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        Path(self.dir.name, "collecta-my-list.yml").write_text("collections: {}\n")
        with get_session() as session:
            session.add(Job(id="j1", source_url="u", list_name="My List"))
            session.add(Publish(job_id="j1", target="kometa", status="ok"))
            session.add(Job(id="j2", source_url="v", list_name="Unpublished"))
        self.client = main.app.test_client()
        self.addCleanup(patch.stopall)
        patch.object(config, "KOMETA_CONFIG_DIR", self.dir.name).start()
        patch.object(kometa_status, "runs", return_value=[]).start()
        patch.object(kometa_status, "plex_collections", return_value=[{"title": "Toronto"}]).start()
        self.start = patch.object(kometa_status, "start_run", return_value="--run").start()

    def test_collecta_runs_only_published_files_and_unknown_collections_are_rejected(self):
        self.assertEqual(self.client.post("/api/kometa/run", json={"mode": "collecta"}).status_code, 200)
        self.start.assert_called_with("files", "collecta-my-list")
        self.client.post("/api/kometa/run", json={"mode": "collection", "value": "Toronto"})
        self.start.assert_called_with("collection", "Toronto")
        for body in ({"mode": "collection", "value": "Nope"}, {"mode": "shell", "value": "x"}):
            with self.subTest(body=body):
                self.assertEqual(self.client.post("/api/kometa/run", json=body).status_code, 400)

    def test_refuses_while_a_run_is_in_progress(self):
        with patch.object(kometa_status, "runs", return_value=[{"state": "running"}]):
            self.assertEqual(self.client.post("/api/kometa/run", json={"mode": "library"}).status_code, 409)
        self.start.assert_not_called()


if __name__ == "__main__":
    unittest.main()
